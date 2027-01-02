#!/usr/bin/env python3
"""Regression test suite for pcb-design scripts. Run after every skill edit: python3 -B scripts/run_tests.py
Expected values come from hand calculations or primary standards, never copied from script output.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import locale
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

S = Path(__file__).resolve().parent


def run(script: str, *a: str, cwd: str | None = None):
    enc = (
        os.environ.get("PYTHONIOENCODING", "").split(":", 1)[0]
        or ("utf-8" if os.environ.get("PYTHONUTF8") == "1" else locale.getpreferredencoding(False))
    )
    r = subprocess.run([sys.executable, "-B", str(S / script), *a], capture_output=True, text=True, encoding=enc, errors="replace", cwd=cwd)
    return r.returncode, r.stdout, r.stderr


# (name, args, expected_rc, must_contain, must_not_contain)
CALC_TESTS = [
    ("via: 0.3 mm / 18 um / 40 C = 1.36 A", "via --drill 0.3 --plating-um 18 --dt 40 --current 26", 0, ["1.36 A", "20 vias"], []),
    ("via: drilled 0.3 mm / 18 um / 40 C = 1.24 A", "via --drill 0.3 --hole-type drilled --plating-um 18 --dt 40 --current 26", 0, ["1.24 A"], []),
    ("emc: cable > lambda/4 warns", "emc --standard cispr32-b --freq-mhz 100 --loop-cm2 1.0 --current-ma 50 --cable-m 1.0 --icm-ua 5 --dist-m 3", 0, ["lambda/4", "clamped E_CM"], []),
    ("trace: 1 mm 1 oz 50 mm = 28.66 mOhm", "trace --width-mm 1.0 --oz 1.0 --length-mm 50 --current 3.0", 0, ["28.66 mOhm"], []),
    ("kelvin: 10.8 * 20 / 44 = 4.91 A", "kelvin --shunt-mohm 20 --shared-trace-mohm 24 --limit-a 10.8", 0, ["4.91 A"], []),
    ("divider: 0.6 * (1 + 4.53) = 3.318 V", "divider --r1 45300 --r2 10000 --vref 0.6 --r-tol 0.01 --vref-tol 0.02 --mode buck", 0, ["3.3180 V"], []),
    ("stub: 1.4 mm fails 10 & 25 Gbps (300 mil/Gbps)", "stub --stub-mm 1.4 --dk 4.2", 0, ["26.12 GHz", "0.30 mm): [SHORTEN", "0.76 mm): [SHORTEN"], []),
    ("stub: 0.25 mm passes all", "stub --stub-mm 0.25 --dk 4.2", 0, ["[OK]"], ["SHORTEN"]),
    ("creepage: 250 V PD2 IIIa reinforced = 5.00 mm", "creepage --v-rms 250 --u-imp-kv 2.5 --pd 2 --cti-group IIIa --insulation reinforced --altitude-m 0 --slot-mm 1.0", 0, ["= 5.00 mm"], []),
    ("creepage: 230 V, 4000 m B3 = 12.50 mm", "creepage --v-rms 230 --pd 2 --altitude-m 4000", 0, ["12.50"], []),
    ("creepage: >1000 V RMS rejected", "creepage --v-rms 1500 --pd 2", 2, ["1000 V RMS"], []),
    ("creepage: PD1 slot threshold 0.25 mm", "creepage --v-rms 50 --pd 1 --slot-mm 0.20", 0, ["0.20 mm < 0.25 mm"], []),
    ("pdn: 1 V, 3%, 15 A = 2 mOhm", "pdn --vdd 1.0 --ripple-pct 3.0 --i-trans 15 --f-max-mhz 100", 0, ["2.000 mOhm"], []),
    ("crystal: CL=12 Cs=3 -> 18 pF", "crystal --cl-pf 12 --cstray-pf 3 --esr-ohm 60 --gm-ma-v 10 --freq-mhz 16 --c0-pf 3", 0, ["18.00 pF"], []),
    ("crystal: CL<=Cs rejected before printing", "crystal --cl-pf 2 --cstray-pf 3 --esr-ohm 60 --gm-ma-v 10 --freq-mhz 16 --c0-pf 3", 2, ["non-physical"], ["PASS"]),
    ("reliability: 5000 h, 30 C delta = 40000 h", "reliability --l0-hours 5000 --t0-c 105 --t-op-c 75", 0, ["40000"], []),
    ("reliability: unphysical temp rejected", "reliability --l0-hours 1000 --t0-c 105 --t-op-c -300", 2, ["physical range"], []),
    ("emc: 5 uA, 1 m, 100 MHz = 46.4 dBuV/m exceeded", "emc --freq-mhz 100 --loop-cm2 1.0 --current-ma 50 --cable-m 1.0 --icm-ua 5 --dist-m 3", 0, ["46.4", "margin -2.9 dB [EXCEEDED]"], []),
    ("crystal: C_tip=13 pF -> 115.3 uW exceeded", "crystal --freq-mhz 24 --cl-pf 6 --cstray-pf 4 --c0-pf 3 --esr-ohm 60 --gm-ma-v 20 --cprobe-pf 1 --vpp 2.0 --dl-max-uw 100", 0, ["115.3 uW", "EXCEEDED"], []),
    ("crystal: LSE 3.65x fails (AN2867 >=5)", "crystal --type lse --freq-mhz 0.032768 --cl-pf 12.5 --cstray-pf 2.5 --c0-pf 1.5 --esr-ohm 70000 --gm-ma-v 0.0085", 0, ["3.65x", "[FAIL]"], []),
    ("creepage: 50 V group II = 0.85 mm not rounded down", "creepage --v-rms 50 --pd 2 --cti-group II", 0, ["0.85 mm x 1 = 0.85 mm"], []),
    ("creepage: v_peak < v_rms rejected", "creepage --v-rms 400 --v-peak 100 --pd 2", 2, ["cannot be lower"], []),
    ("creepage: u_imp < working peak rejected", "creepage --v-rms 600 --u-imp-kv 0.5 --pd 2", 2, ["working peak"], []),
    ("buck: input capacitor RMS 2.54 A", "buck --vin 12 --vout 10.8 --iout 5 --fsw-khz 500 --ripple-ratio 1.5", 0, ["2.54 A_rms"], []),
    ("filter: Q=1 peak +1.25 dB recommends damper on risk", "filter --mode lc --l-uh 10 --c-uf 10 --r-ohm 1.0 --vin 12 --pin-w 120", 0, ["+1.25 dB", "OSCILLATION RISK", "parallel damper recommendation"], ["no extra"]),
    ("emc: CISPR 32 10 m limit = 30.0", "emc --standard cispr32-b --freq-mhz 100 --loop-cm2 1.17 --current-ma 10 --dist-m 10", 0, ["limit 30.0"], []),
    ("trace: outer layer without plane warns", "trace --width-mm 2.54 --oz 1 --length-mm 50 --current 3.1", 0, ["optimistic", "No-plane"], []),
    ("therm: Rth=0 reports unlimited safely", "therm --power-w 1 --ta-c 25 --rth-jc 0 --rth-sa 0 --tj-max-c 150", 0, ["unlimited"], ["inf"]),
    ("invalid input: width 0 rejected", "trace --width-mm 0 --oz 1 --length-mm 50 --current 3", 2, ["--width-mm"], []),
]

NETLIST = """<export><nets>
<net name="+3V3"><node ref="U1" pin="1" pinfunction="VDD"/><node ref="C1" pin="1"/></net>
<net name="GND"><node ref="U1" pin="2"/><node ref="C1" pin="2"/></net>
<net name="unconnected-(U1-Pad3)"><node ref="U1" pin="3"/></net>
<net name="SHORT"><node ref="U2" pin="1"/><node ref="U2" pin="2"/></net>
<net name="TPS"><node ref="U2" pin="3"/><node ref="TPS1" pin="1"/></net>
<net name="TEST"><node ref="U2" pin="4"/><node ref="TP7" pin="1"/></net>
<net name="NCSHORT"><node ref="U3" pin="1" pinfunction="NC"/><node ref="U3" pin="2" pinfunction="NC"/></net></nets></export>"""


def test_intent(d: Path) -> list[tuple[str, bool]]:
    (d / "n.xml").write_text(NETLIST, encoding="utf-8")

    def k(n, rc: int, text: str, net: str = "n.xml") -> bool:
        with tempfile.NamedTemporaryFile("w", suffix=".json", dir=d, delete=False, encoding="utf-8") as f:
            json.dump(n, f)
        c, o, e = run("intent_check.py", f.name, str(d / net))
        return c == rc and text in o and "Traceback" not in e

    good = {"must_connect": [{"a": "U1.VDD", "b": "C1.1"}], "must_not_connect": [{"a": "+3V3", "b": "GND"}], "must_be_open": [{"pin": "U1.3"}]}
    (d / "unnamed.xml").write_text('<export><net name=""><node ref="U1" pin="1"/></net><net name=""><node ref="C1" pin="1"/></net></export>', encoding="utf-8")
    open_pin = lambda p: {"must_be_open": [{"pin": p}]}
    return [
        ("intent: valid schematic passes", k(good, 0, "3 assertions | 0 violations")),
        ("intent: disconnected net caught", k({"must_connect": [{"a": "U1.1", "b": "C1.2"}]}, 1, "DISCONNECTED")),
        ("intent: merged net caught", k({"must_not_connect": [{"a": "U1.1", "b": "C1.1"}]}, 1, "MERGED")),
        ("intent: non-open pin caught", k(open_pin("U1.1"), 1, "SHOULD BE OPEN")),
        ("intent: same-part pin-to-pin short caught", k(open_pin("U2.1"), 1, "U2.2")),
        ("intent: two shorted NC pins caught", k(open_pin("U3.NC"), 1, "U3.2")),
        ("intent: TPS1 is not a test point; TP7 is", k(open_pin("U2.3"), 1, "TPS1.1") and k(open_pin("U2.4"), 0, "0 violations")),
        ("intent: unknown pin fails uncheckable", k({"must_connect": [{"a": "U9.1", "b": "C1.1"}]}, 2, "U9.1")),
        ("intent: empty list rejected", k({"must_connect": []}, 2, "empty")),
        ("intent: misspelled key rejected", k({**good, "must_not_connet": [{"a": "U1.1", "b": "C1.1"}]}, 2, "must_not_connet")),
        ("intent: unnamed net rejected", k({"must_connect": [{"a": "U1.1", "b": "C1.1"}]}, 2, "unnamed", "unnamed.xml")),
        ("intent: flat map passes good and catches split",
         k({"U1.1": "a:3V3", "C1.1": "a:3V3", "U1.2": "G"}, 0, "0 violations") and k({"U1.1": "a:3V3", "C1.1": "G", "U1.2": "G"}, 1, "DISCONNECTED")),
        ("intent: DNP part in must_connect emits REVIEW",
         (lambda: ((d / "dnp_i.xml").write_text('<export><components><comp ref="U1"><value>IC</value></comp><comp ref="R1"><value>10k</value><property name="dnp"/></comp></components><nets><net name="+3V3"><node ref="U1" pin="1"/><node ref="R1" pin="1"/></net></nets></export>', encoding="utf-8") and k({"must_connect": [{"a": "U1.1", "b": "R1.1"}]}, 0, "REVIEW  DNP_PART", "dnp_i.xml")))()),
    ]


def test_gates(d: Path) -> list[tuple[str, bool]]:
    p = str(d / "board")
    k = Path(p)
    (k / "release").mkdir(parents=True)
    (k / "evidence.md").write_text("verified evidence", encoding="utf-8")
    (k / "empty.txt").write_text("", encoding="utf-8")
    files = [k / "release" / a for a in ("gerbers.zip", "bom.csv", "cpl.csv")]
    for f in files:
        f.write_text(f.name, encoding="utf-8")

    def g(*a) -> bool:
        c, o, e = run("gate_state.py", *a)
        return c == 0 and "Traceback" not in e

    def deny(needle: str, *a) -> bool:
        c, o, e = run("gate_state.py", *a)
        return c != 0 and needle in o + e and "Traceback" not in e

    def pas(proj: str, gid: str, reviewer: str = "reviewer") -> list[str]:
        return ["record", proj, gid, "--status", "PASS", "--evidence", "evidence.md", "--designer", "designer", "--reviewer", reviewer]

    from gate_state import GATE_IDS as G
    man = ["manifest", p, "--rev", "0.1", "--strict", "--files", *map(str, files)]
    ver = ["verify-manifest", p]
    o = [
        ("gate: init", g("init", p, "--name", "test", "--rev", "0.1")),
        ("gate: cannot skip sequence", deny("prior gates", *pas(p, G[2]))),
        ("gate: PASS without evidence rejected", deny("--evidence", "record", p, G[0], "--status", "PASS", "--reviewer", "reviewer")),
        ("gate: core phase cannot be skipped with NA", deny("cannot be skipped", "record", p, G[0], "--status", "NA", "--reviewer", "reviewer", "--note", "x")),
        ("gate: phases 0-7 pass with evidence", all(g(*pas(p, i)) for i in G[:8])),
        ("gate: phase 8 blocks self-review",
         deny("independent reviewer", *pas(p, G[8], "designer"))
         and deny("cannot match", *[x if x != "designer" else "Alice" for x in pas(p, G[8], "alice")])),
        ("gate: strict manifest blocked while phase 8 pending", deny("phase8_adversarial_review(PENDING)", *man)),
        ("gate: phase 8 passes with independent reviewer", g(*pas(p, G[8]))),
        ("gate: strict manifest & verify-manifest clean", g(*man) and g(*ver)),
        ("gate: closing phases 9-10 preserves manifest validity", g(*pas(p, G[9])) and g(*pas(p, G[10])) and g(*ver)),
        ("gate: draft manifest does not overwrite approved manifest", g(*[x for x in man if x != "--strict"]) and g(*ver)),
    ]
    # Empty 0-byte evidence rejected (test on phase10 while phase9 is still PASS)
    o.append(("gate: 0-byte evidence rejected",
              deny("0 bytes", "record", p, G[10], "--status", "NA", "--reviewer", "reviewer", "--note", "skip", "--evidence", "empty.txt")))
    # Artifact spoofing check: generic .xml + purpose.txt must fail strict
    spoof_xml = k / "release" / "netlist.xml"
    spoof_pos = k / "release" / "purpose.txt"
    spoof_xml.write_text("<netlist/>", encoding="utf-8")
    spoof_pos.write_text("notes", encoding="utf-8")
    o.append(("gate: generic .xml + purpose.txt rejected by strict",
              deny("Missing artifact classes", "manifest", p, "--rev", "0.1", "--strict", "--files", str(files[1]), str(spoof_xml), str(spoof_pos))))
    # Single file cannot satisfy both BOM and CPL
    both = k / "release" / "bom_cpl.csv"
    both.write_text("x", encoding="utf-8")
    o.append(("gate: single bom_cpl.csv cannot fill two classes",
              deny("distinct file", "manifest", p, "--rev", "0.1", "--strict", "--files", str(files[0]), str(both))))
    # Browser placement flag must survive PASS on phase9/10
    o.append(("gate: browser_placement invalidates & blocks strict until --cpl-synced",
              g("invalidate", p, "--change", "browser_placement", "--reason", "manual tweak")
              and deny("manual_browser_edit", *man)
              and g("manifest", p, "--rev", "0.1", "--strict", "--cpl-synced", "--files", *map(str, files))))
    # Non-strict rev mismatch requires --new-rev
    o.append(("gate: non-strict rev mismatch rejected without --new-rev",
              deny("Revision mismatch", "manifest", p, "--rev", "9.9", "--files", *map(str, files))))
    # Modified gerber caught
    files[0].write_text("one extra byte", encoding="utf-8")
    o.append(("gate: modified gerber caught", deny("MODIFIED: release/gerbers.zip", *ver)))
    o.append(("gate: part change blocks downstream gates",
              g("invalidate", p, "--change", "part", "--reason", "test") and deny("phase1_parts(BLOCKED)", *man)))
    # Bare PCB partial package guard
    b = str(d / "bare")
    Path(b).mkdir()
    (Path(b) / "evidence.md").write_text("ev", encoding="utf-8")
    (Path(b) / "gerbers.zip").write_text("g", encoding="utf-8")
    ready = g("init", b, "--name", "bare", "--rev", "1") and all(g(*pas(b, i)) for i in G[:9])
    ready = ready and g("manifest", b, "--rev", "1", "--strict", "--allow-partial", "--files", "gerbers.zip")
    o.append(("gate: partial bare-PCB requires --allow-partial to verify",
              ready and deny("PARTIAL PACKAGE", "verify-manifest", b) and g("verify-manifest", b, "--allow-partial")))
    o.append(("gate: bom invalidation clears last_manifest",
              g("invalidate", b, "--change", "bom", "--reason", "test") and deny("NO VALID MANIFEST", "verify-manifest", b, "--allow-partial")))
    return o


def test_drc_audit(d: Path) -> list[tuple[str, bool]]:
    def jw(name: str, obj) -> str:
        p = d / name
        p.write_text(json.dumps(obj), encoding="utf-8")
        return str(p)

    def chk(rc_exp: int, needle: str, *args: str) -> bool:
        c, o, e = run("drc_audit.py", *args)
        return c == rc_exp and needle in o + e and "Traceback" not in e

    base = {"violations": [], "unconnected_items": [], "schematic_parity": []}
    j_ok = jw("drc_ok.json", base)
    j_err = jw("drc_err.json", {**base, "violations": [{"type": "shorting_items", "severity": "error", "description": "short", "items": [{"description": "a", "pos": {"x": 1, "y": 2}}]}]})
    j_unc = jw("drc_unc.json", {**base, "unconnected_items": [{"items": [{"description": "R1.1", "pos": {"x": 1, "y": 2}}, {"description": "R2.1", "pos": {"x": 3, "y": 4}}]}]})
    j_par = jw("drc_par.json", {**base, "schematic_parity": [{"type": "footprint_symbol_mismatch", "description": "mismatch", "items": []}]})
    j_silk = jw("drc_silk.json", {**base, "violations": [{"type": "silk_over_silk", "severity": "warning", "description": "s", "items": []}]})
    j_sliv = jw("drc_sliv.json", {**base, "violations": [{"type": "copper_sliver", "severity": "warning", "description": "sliver", "items": [{"description": "pad", "pos": {"x": 5, "y": 6}}]}]})
    j_bad = d / "drc_bad.json"
    j_bad.write_text("{broken", encoding="utf-8")

    bom = d / "bom.csv"
    bom.write_text('Comment,Designator,Footprint,LCSC Part #\n10k,"R1,R2",R_0603,C25804\n5W,R99,R_Axial,C1\n', encoding="utf-8")
    cpl_ok = d / "cpl_ok.csv"
    cpl_ok.write_text("Designator,Mid X,Mid Y,Layer,Rotation\nR1,1,1,Top,0\nR2,2,2,Top,0\n", encoding="utf-8")
    cpl_miss = d / "cpl_miss.csv"
    cpl_miss.write_text("Designator,Mid X,Mid Y,Layer,Rotation\nR1,1,1,Top,0\n", encoding="utf-8")
    hand = d / "hand.csv"
    hand.write_text("Value;Designator;Footprint;LCSC;Note\n5W;R99;R_Axial;;hand solder\n", encoding="utf-8-sig")

    bom_dnp = d / "bom_dnp.csv"
    bom_dnp.write_text("Designator,DNP\nR1,No\nR2,No\nC9,Yes\n", encoding="utf-8")
    bom_pop = d / "bom_pop.csv"
    bom_pop.write_text("Designator,Populate\nR1,Yes\nR2,Yes\nC9,No\n", encoding="utf-8")
    bom_dnp_long = d / "bom_dnp_long.csv"
    bom_dnp_long.write_text("Designator,Do Not Populate\nR1,No\nR2,No\nC9,Yes\n", encoding="utf-8")

    return [
        ("drc_audit: clean DRC", chk(0, "CLEAN", "drc", j_ok)),
        ("drc_audit: --strict-parity rejects unverified standalone JSON", chk(2, "cannot prove --schematic-parity", "drc", j_ok, "--strict-parity")),
        ("drc_audit: --strict-parity + --parity-verified passes", chk(0, "CLEAN", "drc", j_ok, "--strict-parity", "--parity-verified")),
        ("drc_audit: error caught", chk(1, "[ERROR]", "drc", j_err)),
        ("drc_audit: unconnected caught", chk(1, "[UNCONNECTED]", "drc", j_unc)),
        ("drc_audit: schematic_parity caught", chk(1, "[PARITY]", "drc", j_par)),
        ("drc_audit: cosmetic silk passes", chk(0, "1 cosmetic", "drc", j_silk)),
        ("drc_audit: copper_sliver critical warning caught", chk(1, "[CRITICAL WARNING] copper_sliver", "drc", j_sliv)),
        ("drc_audit: --waive excuses copper_sliver", chk(0, "[WAIVED] copper_sliver", "drc", j_sliv, "--waive", "copper_sliver")),
        ("drc_audit: malformed JSON rc=2", chk(2, "ERROR:", "drc", str(j_bad))),
        ("drc_audit: bom-cpl-match catches missing CPL", chk(1, "MISMATCH", "bom-cpl-match", str(bom), str(cpl_miss), "--hand-solder", str(hand))),
        ("drc_audit: bom-cpl-match --hand-solder 1:1 clean", chk(0, "1:1 CLEAN", "bom-cpl-match", str(bom), str(cpl_ok), "--hand-solder", str(hand))),
        ("drc_audit: DNP=Yes skipped & DNP=No kept", chk(0, "1:1 CLEAN", "bom-cpl-match", str(bom_dnp), str(cpl_ok))),
        ("drc_audit: DNP=No missing from CPL caught", chk(1, "MISMATCH", "bom-cpl-match", str(bom_dnp), str(cpl_miss))),
        ("drc_audit: Do Not Populate=No kept & =Yes skipped", chk(0, "1:1 CLEAN", "bom-cpl-match", str(bom_dnp_long), str(cpl_ok))),
        ("drc_audit: Populate=No skipped & Populate=Yes kept", chk(0, "1:1 CLEAN", "bom-cpl-match", str(bom_pop), str(cpl_ok))),
        ("drc_audit: ERC downgraded critical warning fails rc=1", chk(1, "[CRITICAL WARNING] / power_pin_not_driven", "erc", jw("erc_down.json", {"sheets": [{"path": "/", "violations": [{"type": "power_pin_not_driven", "severity": "warning", "description": "undriven", "items": []}]}]}))),
        ("drc_audit: ERC --waive excuses downgraded critical warning", chk(0, "[WAIVED] power_pin_not_driven", "erc", jw("erc_down2.json", {"sheets": [{"path": "/", "violations": [{"type": "power_pin_not_driven", "severity": "warning", "description": "undriven", "items": []}]}]}), "--waive", "power_pin_not_driven")),
        ("drc_audit: ERC review warning does not fail", chk(0, "[REVIEW] / similar_labels", "erc", jw("erc_rev.json", {"sheets": [{"path": "/", "violations": [{"type": "similar_labels", "severity": "warning", "description": "sim", "items": []}]}]}))),
        ("drc_audit: DRC reports ignored rules from .kicad_pro and JSON exclusions",
         (lambda pro: chk(0, "pth_inside_courtyard", "drc", jw("drc_ign.json", {**base, "exclusions": ["ex1"]}), "--project", str(pro))
          and "ex1" in run("drc_audit.py", "drc", str(d / "drc_ign.json"), "--project", str(pro))[1])(
             (d / "ign.kicad_pro").write_text(json.dumps({"board": {"design_settings": {"rule_severities": {"pth_inside_courtyard": "ignore"}, "drc_exclusions": ["drc_ex1"]}}}), encoding="utf-8") and (d / "ign.kicad_pro"))),
        ("drc_audit: dead thermal_relief removed from CRITICAL_WARNINGS",
         chk(0, "1 other", "drc", jw("drc_tr.json", {**base, "violations": [{"type": "thermal_relief", "severity": "warning", "description": "old", "items": []}]}))
         and chk(1, "[CRITICAL WARNING] starved_thermal", "drc", jw("drc_st.json", {**base, "violations": [{"type": "starved_thermal", "severity": "warning", "description": "st", "items": []}]}))),
    ]


SYNTH_PCB_HEADER = """(kicad_pcb (version 20241229) (generator "pcbnew")
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
  (net 0 "") (net 1 "+3V3") (net 2 "GND") (net 3 "SIG")
  (gr_line (start 0 0) (end 40 0) (layer "Edge.Cuts"))
  (gr_line (start 40 0) (end 40 30) (layer "Edge.Cuts"))
  (gr_line (start 40 30) (end 0 30) (layer "Edge.Cuts"))
  (gr_line (start 0 30) (end 0 0) (layer "Edge.Cuts"))
"""


def test_pcb_audit(d: Path) -> list[tuple[str, bool]]:
    def chk(rc_exp: int, needle: str, *args: str) -> bool:
        c, o, e = run("pcb_audit.py", *args)
        return c == rc_exp and needle in o + e and "Traceback" not in e

    def jw(name: str, obj) -> str:
        p = d / name
        p.write_text(json.dumps(obj), encoding="utf-8")
        return str(p)

    # U1.1: F.Cu at (20,15) deg 90, local (-1,-2) -> world (18.0, 16.0)
    # J1.2: B.Cu at (30,10) deg -90, local (2.54,0) -> world (30.0, 12.54)
    # dist(U1.1, J1.2) = hypot(12, -3.46) = 12.4888 mm
    # L1.2 at (8,16) -> U1.1 at (18,16): L=10 mm, W=0.5 mm, 1 oz, 60 C -> R = 11.47 mOhm
    pcb_main = d / "main.kicad_pcb"
    pcb_main.write_text(
        SYNTH_PCB_HEADER + """
  (footprint "MountingHole:MountingHole_4.3mm_M4" (layer "F.Cu") (at 5 5)
    (property "Reference" "H1" (at 0 0))
    (pad "" np_thru_hole circle (at 0 0) (size 4.3 4.3) (layers "*.Cu" "*.Mask")))
  (footprint "Test:L_0805" (layer "F.Cu") (at 8 16)
    (property "Reference" "L1" (at 0 0))
    (pad "2" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "+3V3")))
  (footprint "Package_TO_SOT_SMD:SOT-23" (layer "F.Cu") (at 20 15 90)
    (property "Reference" "U1" (at 0 0))
    (pad "1" smd rect (at -1 -2 90) (size 0.6 1.0) (layers "F.Cu") (net 1 "+3V3"))
    (pad "2" smd rect (at 1 0 90) (size 0.6 1.0) (layers "F.Cu") (net 2 "GND")))
  (footprint "Connector:PinHeader_1x02" (layer "B.Cu") (at 30 10 -90)
    (property "Reference" "J1" (at 0 0))
    (pad "1" thru_hole rect (at 0 0 270) (size 1.7 1.7) (layers "*.Cu") (net 1 "+3V3"))
    (pad "2" thru_hole circle (at 2.54 0 270) (size 1.7 1.7) (layers "*.Cu") (net 2 "GND")))
  (segment (start 8 16) (end 18 16) (width 0.5) (layer "F.Cu") (net 1))
)
""",
        encoding="utf-8",
    )

    pcb_child_ok = d / "child_ok.kicad_pcb"
    pcb_child_ok.write_text(
        SYNTH_PCB_HEADER + """
  (footprint "Connector:PinHeader_1x02" (layer "B.Cu") (at 20 5 -90)
    (property "Reference" "J2" (at 0 0))
    (pad "1" thru_hole rect (at 0 0 270) (size 1.7 1.7) (layers "*.Cu") (net 1 "+3V3"))
    (pad "2" thru_hole circle (at 2.54 0 270) (size 1.7 1.7) (layers "*.Cu") (net 2 "GND")))
)
""",
        encoding="utf-8",
    )
    pcb_child_bad = d / "child_bad.kicad_pcb"
    pcb_child_bad.write_text(
        SYNTH_PCB_HEADER + """
  (footprint "Connector:PinHeader_1x02" (layer "B.Cu") (at 20 5 90)
    (property "Reference" "J2" (at 0 0))
    (pad "1" thru_hole rect (at 0 0 90) (size 1.7 1.7) (layers "*.Cu") (net 1 "+3V3"))
    (pad "2" thru_hole circle (at 2.54 0 90) (size 1.7 1.7) (layers "*.Cu") (net 2 "GND")))
)
""",
        encoding="utf-8",
    )

    pcb_hole_f = d / "hole_f.kicad_pcb"
    pcb_hole_f.write_text(
        SYNTH_PCB_HEADER + """
  (footprint "MountingHole:MountingHole_4.3mm_M4" (layer "F.Cu") (at 5 5)
    (property "Reference" "H1" (at 0 0))
    (pad "" np_thru_hole circle (at 0 0) (size 4.3 4.3) (layers "*.Cu")))
  (segment (start 9.4 0) (end 9.4 10) (width 0.4) (layer "F.Cu") (net 3))
)
""",
        encoding="utf-8",
    )
    pcb_hole_b = d / "hole_b.kicad_pcb"
    pcb_hole_b.write_text(
        SYNTH_PCB_HEADER + """
  (footprint "MountingHole:MountingHole_4.3mm_M4" (layer "F.Cu") (at 5 5)
    (property "Reference" "H1" (at 0 0))
    (pad "" np_thru_hole circle (at 0 0) (size 4.3 4.3) (layers "*.Cu")))
  (footprint "Resistor:R_0603" (layer "B.Cu") (at 8 5)
    (property "Reference" "R1" (at 0 0))
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "B.Cu") (net 2 "GND")))
)
""",
        encoding="utf-8",
    )
    pcb_hole_same = d / "hole_same.kicad_pcb"
    pcb_hole_same.write_text(
        SYNTH_PCB_HEADER + """
  (footprint "MountingHole:MountingHole_4.3mm_M4" (layer "F.Cu") (at 5 5)
    (property "Reference" "H1" (at 0 0))
    (pad "1" thru_hole circle (at 0 0) (size 6 6) (layers "*.Cu") (net 2 "GND")))
  (segment (start 5 5) (end 10 5) (width 1.0) (layer "F.Cu") (net 2))
)
""",
        encoding="utf-8",
    )
    pcb_out = d / "out.kicad_pcb"
    pcb_out.write_text(
        SYNTH_PCB_HEADER + """
  (footprint "Resistor:R_0603" (layer "F.Cu") (at 50 15)
    (property "Reference" "R9" (at 0 0))
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "+3V3")))
)
""",
        encoding="utf-8",
    )
    pcb_arc = d / "arc.kicad_pcb"
    pcb_arc.write_text(
        SYNTH_PCB_HEADER + """
  (gr_arc (start 15 10) (mid 5 10) (end 10 15) (layer "Edge.Cuts"))
)
""",
        encoding="utf-8",
    )

    y_ok = jw("y_ok.json", {"rules": [{"a": "U1.1", "b": "J1.2", "max_mm": 12.6, "reason": "B.Cu -90 test"}]})
    y_bad = jw("y_bad.json", {"rules": [{"a": "U1.1", "b": "J1.2", "max_mm": 12.3, "reason": "tight"}]})
    y_miss = jw("y_miss.json", [{"a": "U99.1", "b": "J1.2", "max_mm": 5.0}])
    r_ok = jw("r_ok.json", [{"net": "+3V3", "a": "L1.2", "b": "U1.1", "current_a": 1.0, "max_drop_mv": 15.0, "min_width_mm": 0.4}])
    r_bad = jw("r_bad.json", [{"net": "+3V3", "a": "L1.2", "b": "U1.1", "current_a": 1.0, "max_drop_mv": 10.0, "min_width_mm": 0.4}])
    r_disc = jw("r_disc.json", [{"net": "+3V3", "a": "L1.2", "b": "J1.1", "current_a": 1.0, "max_drop_mv": 50.0}])

    pcb_k10 = d / "k10.kicad_pcb"
    pcb_k10.write_text(
        """(kicad_pcb (version 20260206) (generator "pcbnew")
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
  (footprint "MountingHole:MountingHole_4.3mm_M4" (layer "F.Cu") (at 5 5)
    (property "Reference" "H1" (at 0 0))
    (pad "" np_thru_hole circle (at 0 0) (size 4.3 4.3) (layers "*.Cu")))
  (segment (start 7.5 0) (end 7.5 10) (width 0.4) (layer "F.Cu") (net "VBUS"))
)
""",
        encoding="utf-8",
    )
    pcb_zone = d / "zone_under.kicad_pcb"
    pcb_zone.write_text(
        SYNTH_PCB_HEADER + """
  (footprint "MountingHole:MountingHole_4.3mm_M4" (layer "F.Cu") (at 5 5)
    (property "Reference" "H1" (at 0 0))
    (pad "" np_thru_hole circle (at 0 0) (size 4.3 4.3) (layers "*.Cu")))
  (zone (net 3) (net_name "SIG") (layer "F.Cu")
    (filled_polygon (layer "F.Cu") (pts (xy 0 0) (xy 10 0) (xy 10 10) (xy 0 10))))
)
""",
        encoding="utf-8",
    )
    pcb_zone_unfilled = d / "zone_unfilled.kicad_pcb"
    pcb_zone_unfilled.write_text(
        SYNTH_PCB_HEADER + """
  (footprint "MountingHole:MountingHole_4.3mm_M4" (layer "F.Cu") (at 5 5)
    (property "Reference" "H1" (at 0 0))
    (pad "" np_thru_hole circle (at 0 0) (size 4.3 4.3) (layers "*.Cu")))
  (zone (net 3) (net_name "SIG") (layer "F.Cu"))
)
""",
        encoding="utf-8",
    )
    pcb_arc_trace = d / "arc_trace.kicad_pcb"
    pcb_arc_trace.write_text(
        SYNTH_PCB_HEADER + """
  (footprint "MountingHole:MountingHole_4.3mm_M4" (layer "F.Cu") (at 5 5)
    (property "Reference" "H1" (at 0 0))
    (pad "" np_thru_hole circle (at 0 0) (size 4.3 4.3) (layers "*.Cu")))
  (arc (start 8 0) (mid 7.5 5) (end 8 10) (width 0.4) (layer "F.Cu") (net 3))
)
""",
        encoding="utf-8",
    )
    pcb_pinfunc = d / "pinfunc.kicad_pcb"
    pcb_pinfunc.write_text(
        """(kicad_pcb (version 20241229) (generator "pcbnew")
  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
  (net 0 "") (net 1 "+3V3")
  (footprint "IC:U" (layer "F.Cu") (at 0 0)
    (property "Reference" "U1" (at 0 0))
    (pad "3" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "In1.Cu") (net 1 "+3V3") (pinfunction "VDD")))
  (footprint "Cap:C" (layer "F.Cu") (at 1.5 0)
    (property "Reference" "C1" (at 0 0))
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "In1.Cu") (net 1 "+3V3")))
  (segment (start 0 0) (end 10 0) (width 0.5) (layer "In1.Cu") (net 1))
  (footprint "IC:L" (layer "F.Cu") (at 10 0)
    (property "Reference" "L1" (at 0 0))
    (pad "2" smd rect (at 0 0) (size 1 1) (layers "In1.Cu") (net 1 "+3V3")))
)
""",
        encoding="utf-8",
    )
    def screw(lib: str) -> tuple[int, bool]:
        text = pcb_hole_f.read_text(encoding="utf-8")
        f = d / f"screw_{lib}.kicad_pcb"
        f.write_text(re.sub(r'\(footprint "[^"]*"', f'(footprint "X:{lib}"', text), encoding="utf-8")
        c, o, _ = run("pcb_audit.py", "mounting-holes", str(f))
        return c, "SIG 4.20 mm" in o

    y_pf = jw("y_pf.json", {"rules": [{"a": "C1.1", "b": "U1.VDD", "max_mm": 2.0}]})
    r_in = jw("r_in.json", [{"net": "+3V3", "a": "U1.3", "b": "L1.2", "current_a": 1.0, "max_drop_mv": 50.0}])

    return [
        ("pcb_audit: proximity F90+B-90 passes (12.49<=12.6)", chk(0, "0 violations", "proximity", str(pcb_main), y_ok)),
        ("pcb_audit: proximity matches KiCad pinfunction (U1.VDD)", chk(0, "0 violations", "proximity", str(pcb_pinfunc), y_pf)),
        ("pcb_audit: proximity distance violation (12.49>12.3)", chk(1, "12.49 mm > 12.30 mm", "proximity", str(pcb_main), y_bad)),
        ("pcb_audit: proximity unknown pin rc=2", chk(2, "U99.1", "proximity", str(pcb_main), y_miss)),
        ("pcb_audit: mounting-holes clean board", chk(0, "copper violations: 0", "mounting-holes", str(pcb_main), "--radius-mm", "5.0")),
        ("pcb_audit: mounting-holes F.Cu 4.2 mm foreign trace", chk(1, "UNDER-WASHER H1 top SIG 4.20 mm", "mounting-holes", str(pcb_hole_f), "--radius-mm", "5.0")),
        ("pcb_audit: mounting-holes KiCad 10 string net caught", chk(1, "UNDER-WASHER H1 top VBUS", "mounting-holes", str(pcb_k10), "--radius-mm", "5.0")),
        ("pcb_audit: mounting-holes filled zone pour under washer caught", chk(1, "UNDER-WASHER H1 top SIG 0.00 mm", "mounting-holes", str(pcb_zone), "--radius-mm", "5.0")),
        ("pcb_audit: mounting-holes unfilled outer zone rc=2", chk(2, "Unfilled outer-layer zone", "mounting-holes", str(pcb_zone_unfilled), "--radius-mm", "5.0")),
        ("pcb_audit: mounting-holes arc track under washer caught", chk(1, "UNDER-WASHER H1 top SIG", "mounting-holes", str(pcb_arc_trace), "--radius-mm", "5.0")),
        ("pcb_audit: mounting-holes B.Cu foreign pad", chk(1, "UNDER-WASHER H1 bottom GND", "mounting-holes", str(pcb_hole_b), "--radius-mm", "5.0")),
        ("pcb_audit: mounting-holes takes the washer of the screw: a track 4.2 mm from the centre is under none of M3 (3.5 + 0.5), beside M4 (4.5 + 0.5), under M6 (6 + 0.5)",
         [screw(x) for x in ("MountingHole_3.2mm_M3", "MountingHole_4.3mm_M4", "MountingHole_6.4mm_M6", "MountingHole_3.2mm", "MyHole")] == [(0, False), (1, True), (1, True), (0, False), (1, True)]),
        ("pcb_audit: mounting-holes same net allowed", chk(0, "copper violations: 0", "mounting-holes", str(pcb_hole_same), "--radius-mm", "5.0")),
        ("pcb_audit: density clean board", chk(0, "out-of-board: 0", "density", str(pcb_main))),
        ("pcb_audit: density ignores unfilled outer zone", chk(0, "out-of-board: 0", "density", str(pcb_zone_unfilled))),
        ("pcb_audit: density catches out-of-board part", chk(1, "OUT-OF-BOARD: R9", "density", str(pcb_out))),
        ("pcb_audit: density catches 270 deg inverted arc WITHOUT --strict", chk(1, "INVERTED ARC WARNING", "density", str(pcb_arc))),
        ("pcb_audit: trace-drop 11.47 mOhm hand calculation", chk(0, "R=11.47 mOhm", "trace-drop", str(pcb_main), r_ok, "--oz", "1.0", "--temp-c", "60")),
        ("pcb_audit: trace-drop --inner-oz 0.5 doubles inner R (22.93 mOhm)", chk(0, "R=22.93 mOhm", "trace-drop", str(pcb_pinfunc), r_in, "--oz", "1.0", "--inner-oz", "0.5", "--temp-c", "60")),
        ("pcb_audit: trace-drop exceeds voltage drop limit", chk(1, "VIOLATION +3V3", "trace-drop", str(pcb_main), r_bad, "--oz", "1.0", "--temp-c", "60")),
        ("pcb_audit: trace-drop disconnected net rc=2", chk(2, "OPEN/MISSING", "trace-drop", str(pcb_main), r_disc)),
        ("pcb_audit: board-mate aligned & flipped 180",
         chk(0, "0 mismatch", "board-mate", str(pcb_main), str(pcb_child_ok), "--dx", "10", "--dy", "5", "--pairs", "J1:J2")
         and chk(1, "VIOLATION J1.2", "board-mate", str(pcb_main), str(pcb_child_bad), "--dx", "10", "--dy", "5", "--pairs", "J1:J2")),
        ("pcb_audit: omitted pad angle is 0 deg (not footprint angle), quoted net '3', F&B.Cu, {slash}, edges, drill, attrs, stackup",
         (lambda: _test_pcb_parser_fixes(d))()),
    ]


def _test_pcb_parser_fixes(d: Path) -> bool:
    import copper_solver as cs
    import pcb_audit as pa
    p = d / "parser_fixes.kicad_pcb"
    p.write_text(
        """(kicad_pcb (version 20241229) (generator "pcbnew")
  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
  (setup
    (stackup
      (layer "F.Cu" (type "copper") (thickness 0.07))
      (layer "In1.Cu" (type "copper") (thickness 0.035))
      (layer "B.Cu" (type "copper") (thickness 0.07))
    )
  )
  (net 0 "") (net 1 "/Main/AIN{slash}GND") (net 2 "/Main/GND") (net 3 "WRONG_NUM_3") (net 4 "Net-(U1-EN{slash}UV)")
  (gr_circle (center 20 15) (end 40 15) (layer "Edge.Cuts"))
  (gr_curve (pts (xy 0 0) (xy 5 -4) (xy 15 -4) (xy 20 0)) (layer "Edge.Cuts"))
  (gr_arc (start 10 0) (mid 0 10) (end 10 20) (layer "Edge.Cuts"))
  (gr_poly (pts (xy 0 0) (xy 2 0) (xy 2 2)) (layer "F.Cu"))
  (footprint "Test:Rot" (layer "F.Cu") (at 10 10 90)
    (property "Reference" "U101" (at 0 0))
    (attr smd)
    (pad "1" smd rect (at 0 0) (size 2.0 0.5) (layers "F.Cu") (net 1 "/Main/AIN{slash}GND") (pintype "power_in"))
    (pad "2" thru_hole rect (at 3 0) (size 2.0 2.0) (drill 0.8) (layers "F&B.Cu") (net 2 "/Main/GND"))
    (pad "3" thru_hole oval (at 6 0) (size 2.0 3.0) (drill oval 0.6 1.7) (layers "*.Cu") (net "3"))
    (fp_line (start -15 0) (end -15 5) (layer "Edge.Cuts"))
  )
  (footprint "Test:Dup" (layer "F.Cu") (at 20 10)
    (property "Reference" "TP1" (at 0 0))
    (pad "1" smd circle (at 0 0) (size 1 1) (layers "F.Cu") (net 4 "Net-(U1-EN{slash}UV)"))
  )
  (footprint "Test:Dup" (layer "F.Cu") (at 25 10)
    (property "Reference" "TP1" (at 0 0))
    (pad "1" smd circle (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "/Main/GND"))
  )
  (footprint "Test:DnpCap" (layer "F.Cu") (at 10.5 10)
    (property "Reference" "C1" (at 0 0))
    (attr smd dnp)
    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu") (net 1 "/Main/AIN{slash}GND"))
    (pad "2" smd rect (at 1 0) (size 0.6 0.6) (layers "F.Cu") (net 2 "/Main/GND"))
  )
  (zone (net 2) (net_name "/Main/GND") (layers "F&B.Cu")
    (filled_polygon (layer "F.Cu") (pts (xy 0 0) (xy 5 0) (xy 5 5) (xy 0 5))))
)
""",
        encoding="utf-8",
    )
    b = pa.load_board(p, all_zone_layers=True)
    # Pad 1 omitted angle inside 90-deg footprint must stay 0.0 (KiCad absolute angle)
    ok_ang = b.footprints["U101"].pads[0].angle_deg == 0.0
    # Quoted net "3" must resolve to "3", NOT nets[3] == "WRONG_NUM_3"
    ok_q = b.footprints["U101"].pads[2].net == "3"
    # {slash} decoded once, and /Main/AIN{slash}GND must NOT be treated as ground
    ok_sl = b.footprints["U101"].pads[0].net == "/Main/AIN/GND" and b.footprints["TP1"].pads[0].net in ("/Main/GND", "Net-(U1-EN/UV)")
    ok_gnd = (not pa._is_ground("/Main/AIN/GND", b)) and pa._is_ground("/Main/GND", b) and pa._short("Net-(U1-EN/UV)", b) == "Net-(U1-EN/UV)"
    # F&B.Cu expands strictly to F.Cu and B.Cu (never In1.Cu)
    ok_fb = b.footprints["U101"].pads[1].layers == {"F.Cu", "B.Cu"} and b.zones[0].layers == {"F.Cu", "B.Cu"}
    # Edge.Cuts circle (r=20 around (20,15) -> y reaches 35, x reaches 40), curve (y reaches -3), footprint edge (at 10,10 rot90 -> (-15,0) -> (10,25))
    ys = [y for _, y in b.edge_points]
    ok_edge = max(ys) >= 34.9 and min(ys) <= -2.9 and any(abs(y - 25.0) < 0.01 for y in ys)
    # Graphic copper count, duplicate refs, stackup, attrs, drill
    ok_meta = (
        b.graphic_copper_count == 1
        and b.duplicate_refs == ["TP1"]
        and b.stackup.get("F.Cu") == 0.07
        and b.stackup.get("In1.Cu") == 0.035
        and "dnp" in b.footprints["C1"].attrs
        and abs(b.footprints["U101"].pads[1].drill - 0.8) < 1e-6
        and abs(b.footprints["U101"].pads[2].drill - 0.6) < 1e-6
        and abs(b.footprints["U101"].pads[2].drill_y - 1.7) < 1e-6
    )
    # copper_solver uses real drill (and oval equivalent diameter w + 2*(L-w)/pi)
    net_g = cs.Net(b, "/Main/GND", ["U101.2"], ["U101.2"], 0.9)
    net_3 = cs.Net(b, "3", ["U101.3"], ["U101.3"], 0.9)
    d_oval_eq = 0.6 + 2.0 * (1.7 - 0.6) / math.pi
    ok_cs = any(abs(v[2] - 0.8) < 1e-6 for v in net_g.vias) and any(abs(v[2] - d_oval_eq) < 1e-4 for v in net_3.vias)
    # decoupling must NOT credit DNP capacitor C1 (so U101 on /Main/AIN/GND has NO cap -> rc=1)
    c_dc, o_dc, _ = run("pcb_audit.py", "decoupling", str(p))
    ok_dc = c_dc == 1 and "no capacitor to ground" in o_dc
    return ok_ang and ok_q and ok_sl and ok_gnd and ok_fb and ok_edge and ok_meta and ok_cs and ok_dc


def test_assembly_prep(d: Path) -> list[tuple[str, bool]]:
    def chk(rc_exp: int, needle: str, *args: str) -> bool:
        c, o, e = run("assembly_prep.py", *args)
        return c == rc_exp and needle in o + e and "Traceback" not in e

    pcb = d / "asm.kicad_pcb"
    pcb.write_text(
        SYNTH_PCB_HEADER + """
  (footprint "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm" (layer "F.Cu") (at 10 10 0)
    (property "Reference" "U2" (at 0 0))
    (pad "1" smd rect (at 0 0) (size 1 0.6) (layers "F.Cu") (net 1 "+3V3"))
    (pad "2" smd rect (at 4 0) (size 1 0.6) (layers "F.Cu") (net 2 "GND")))
  (footprint "Package_TO_SOT_SMD:SOT-23" (layer "F.Cu") (at 30 20 90)
    (property "Reference" "Q1" (at 0 0))
    (pad "1" smd rect (at -1 -1 90) (size 0.6 0.6) (layers "F.Cu") (net 1 "+3V3"))
    (pad "2" smd rect (at 1 1 90) (size 0.6 0.6) (layers "F.Cu") (net 2 "GND")))
  (footprint "Resistor_SMD:R_0603_1608Metric" (layer "F.Cu") (at 20 15 0)
    (property "Reference" "R1" (at 0 0))
    (pad "1" smd rect (at -0.8 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "+3V3")))
)
""",
        encoding="utf-8",
    )
    pos = d / "pos.csv"
    pos.write_text(
        "Ref,Val,Package,PosX,PosY,Rot,Side\n"
        "U2,IC,SOIC-8_3.9x4.9mm_P1.27mm,10.0,-10.0,0,top\n"
        "Q1,FET,SOT-23,30.0,-20.0,90,top\n"
        "R1,10k,R_0603_1608Metric,20.0,-15.0,0,top\n",
        encoding="utf-8",
    )
    pos_inch = d / "pos_in.csv"
    pos_inch.write_text(
        "Ref,Val,Package,PosX,PosY,Rot,Side\n"
        "U2,IC,SOIC-8,0.3937,-0.3937,0,top\n"
        "Q1,FET,SOT-23,1.1811,-0.7874,90,top\n",
        encoding="utf-8",
    )
    cpl_out = d / "cpl_fixed.csv"
    orient_out = d / "orient.csv"
    c_ok = chk(0, "orientation checks: 2", "cpl-fix", str(pos), "--out", str(cpl_out), "--pcb", str(pcb), "--orientation-out", str(orient_out))
    cpl_txt = cpl_out.read_text(encoding="utf-8") if cpl_out.is_file() else ""
    orient_txt = orient_out.read_text(encoding="utf-8") if orient_out.is_file() else ""

    mock = d / "mock.json"
    mock.write_text(
        json.dumps({
            "C10001": {"componentModelEn": "RC0603FR-0710KL", "componentSpecificationEn": "0603", "describe": "10kΩ ±1%", "stockCount": 5000, "componentLibraryType": "base", "componentPrices": [{"startNumber": 1, "productPrice": 0.01}, {"startNumber": 100, "productPrice": 0.005}]},
            "C10002": {"componentModelEn": "LM5164DDAR(TOKMAS)", "componentSpecificationEn": "SOIC-8", "describe": "100V buck", "stockCount": 50, "componentLibraryType": "extended", "componentPrices": [{"startNumber": 1, "productPrice": 0.8}]},
            "C10003": {"componentModelEn": "CC0805", "componentSpecificationEn": "0805", "describe": "10uF 25V", "stockCount": 5000, "componentLibraryType": "base", "componentPrices": [{"startNumber": 1, "productPrice": 0.05}]},
            "C10004": {"componentModelEn": "RC0603", "componentSpecificationEn": "0603", "describe": "4.7kΩ ±1%", "stockCount": 5000, "componentLibraryType": "base", "componentPrices": [{"startNumber": 1, "productPrice": 0.01}]},
        }),
        encoding="utf-8",
    )
    bom_ok = d / "bom_ok.csv"
    bom_ok.write_text('Comment,Designator,Footprint,LCSC Part #\n10k,"R1,R2",R_0603_1608Metric,C10001\n', encoding="utf-8")
    bom_tok = d / "bom_tok.csv"
    bom_tok.write_text("Comment,Designator,Footprint,LCSC Part #\nLM5164DDAR,U1,SOIC-8,C10002\n", encoding="utf-8")
    bom_pkg = d / "bom_pkg.csv"
    bom_pkg.write_text("Comment,Designator,Footprint,LCSC Part #\n10uF,C1,C_0603_1608Metric,C10003\n", encoding="utf-8")
    bom_val = d / "bom_val.csv"
    bom_val.write_text("Comment,Designator,Footprint,LCSC Part #\n10k,R1,R_0603_1608Metric,C10004\n", encoding="utf-8")

    pos_bot = d / "pos_bot.csv"
    pos_bot.write_text(
        "Ref,Val,Package,PosX,PosY,Rot,Side\n"
        "U3,IC,SOIC-8_3.9x4.9mm_P1.27mm,10.0,-10.0,0,bottom\n",
        encoding="utf-8",
    )
    cpl_bot_out = d / "cpl_bot.csv"
    c_bot = chk(0, "orientation checks: 1", "cpl-fix", str(pos_bot), "--out", str(cpl_bot_out))
    bot_txt = cpl_bot_out.read_text(encoding="utf-8") if cpl_bot_out.is_file() else ""

    bom_iec = d / "bom_iec.csv"
    bom_iec.write_text("Comment,Designator,Footprint,LCSC Part #\n4k7,R1,R_0603_1608Metric,C10004\n", encoding="utf-8")
    bom_iec_extra = d / "bom_iec_extra.csv"
    bom_iec_extra.write_text(
        "Comment,Designator,Footprint,LCSC Part #\n"
        "1k 5%,R1,R_0603_1608Metric,C10006\n"
        "10k 0603,R2,R_0603_1608Metric,C10001\n"
        "4u7F,C1,C_0603_1608Metric,C10007\n",
        encoding="utf-8",
    )
    bom_zero = d / "bom_zero.csv"
    bom_zero.write_text("Comment,Designator,Footprint,LCSC Part #\n10k,R1,R_0603_1608Metric,C10005\n", encoding="utf-8")
    mock_ext = json.loads(mock.read_text(encoding="utf-8"))
    mock_ext["C10005"] = {"componentModelEn": "RC0603FR-0710KL", "componentSpecificationEn": "0603", "describe": "10kΩ", "stockCount": 0, "componentLibraryType": "base", "componentPrices": [{"startNumber": 1, "productPrice": 0.01}]}
    mock_ext["C10006"] = {"componentModelEn": "RC0603FR-071KL", "componentSpecificationEn": "0603", "describe": "1kΩ ±5%", "stockCount": 5000, "componentLibraryType": "base", "componentPrices": [{"startNumber": 1, "productPrice": 0.01}]}
    mock_ext["C10007"] = {"componentModelEn": "CC06034U7", "componentSpecificationEn": "0603", "describe": "4.7uF 16V", "stockCount": 5000, "componentLibraryType": "base", "componentPrices": [{"startNumber": 1, "productPrice": 0.02}]}
    mock.write_text(json.dumps(mock_ext), encoding="utf-8")

    return [
        ("assembly_prep: cpl-fix SOIC-8 +270, centroid +2 mm, R_0603 skipped",
         c_ok and "U2,12.0000,-10.0000,Top,270" in cpl_txt and "Q1,30.0000,-20.0000,Top,270" in cpl_txt and "pin 1: left" in orient_txt and "R1" not in orient_txt),
        ("assembly_prep: cpl-fix bottom SOIC-8 0 deg -> 90 (JLCKicadTools)", c_bot and "U3,10.0000,-10.0000,Bottom,90" in bot_txt),
        ("assembly_prep: cpl-fix rejects inch-scale pos rc=2", chk(2, "UNIT ERROR", "cpl-fix", str(pos_inch), "--out", str(d / "bad.csv"), "--pcb", str(pcb))),
        ("assembly_prep: lcsc-check clean BOM & price (2x0.005=0.01)", chk(0, "unit BOM: $0.01", "lcsc-check", str(bom_ok), "--qty", "100", "--mock-json", str(mock))),
        ("assembly_prep: lcsc-check IEC 60062 4k7 matches 4.7kΩ", chk(0, "0 critical errors", "lcsc-check", str(bom_iec), "--qty", "100", "--mock-json", str(mock))),
        ("assembly_prep: lcsc-check handles '1k 5%', '10k 0603', '4u7F'", chk(0, "0 critical errors", "lcsc-check", str(bom_iec_extra), "--qty", "100", "--mock-json", str(mock))),
        ("assembly_prep: lcsc-check zero stock returns rc=1", chk(1, "[STOCK] C10005", "lcsc-check", str(bom_zero), "--qty", "100", "--mock-json", str(mock))),
        ("assembly_prep: lcsc-check catches TOKMAS clone", chk(1, "suspected clone", "lcsc-check", str(bom_tok), "--qty", "100", "--mock-json", str(mock))),
        ("assembly_prep: lcsc-check low stock warning", chk(1, "[STOCK] C10002", "lcsc-check", str(bom_tok), "--qty", "100", "--mock-json", str(mock))),
        ("assembly_prep: lcsc-check 0603 vs 0805 mismatch", chk(1, "package mismatch", "lcsc-check", str(bom_pkg), "--qty", "100", "--mock-json", str(mock))),
        ("assembly_prep: lcsc-check resistor value mismatch", chk(1, "value mismatch", "lcsc-check", str(bom_val), "--qty", "100", "--mock-json", str(mock))),
    ]


def test_datasheet_lookup(d: Path) -> list[tuple[str, bool]]:
    c_st, o_st, e_st = run("datasheet_lookup.py", "urls", "STM32G473VET6", "--json")
    ok_st = False
    if c_st == 0 and "Traceback" not in e_st:
        j = json.loads(o_st)
        ok_st = (
            j["vendor_id"] == "st"
            and all(k in j["distributor_urls"] for k in ("aggregators", "north_america", "europe", "asia", "turkey_mena"))
            and "trustedparts_ecia" in j["distributor_urls"]["aggregators"]
            and "ozdisan" in j["distributor_urls"]["turkey_mena"]
        )

    c_ti, o_ti, _ = run("datasheet_lookup.py", "urls", "TPS562201DDCR", "--json")
    ok_ti = c_ti == 0 and "ti.com/lit/ds/symlink/tps562201.pdf" in o_ti and "datasheet_family_candidate_unverified" in o_ti

    c_inf, o_inf, _ = run("datasheet_lookup.py", "urls", "IPT015N10N5")
    ok_inf = c_inf == 0 and "[infineon]" in o_inf and "chip1stop_jp" in o_inf

    c_esp, o_esp, _ = run("datasheet_lookup.py", "urls", "ESP32-C6-WROOM-1-N8", "--json")
    ok_esp = c_esp == 0 and json.loads(o_esp)["vendor_id"] == "espressif"

    c_vi, o_vi, _ = run("datasheet_lookup.py", "urls", "VSMB2943GX01", "--json")
    ok_vi = c_vi == 0 and json.loads(o_vi)["vendor_id"] == "vishay"

    c_gen, o_gen, _ = run("datasheet_lookup.py", "urls", "MYSTERYPART99", "--json")
    ok_gen = c_gen == 0 and json.loads(o_gen)["vendor_id"] == "generic"

    c_ovr, o_ovr, _ = run("datasheet_lookup.py", "urls", "CUSTOM123", "--vendor", "ti", "--json")
    ok_ovr = c_ovr == 0 and json.loads(o_ovr)["vendor_id"] == "ti"

    bom = d / "lookup_bom.csv"
    bom.write_text(
        "Designator,MPN,Manufacturer,LCSC\n"
        '"U1",STM32G473VET6,ST,C12345\n'
        '"U2",LM5164DDAR(TOKMAS),TOKMAS,C99999\n'
        '"R1,R2,R3",CRCW060310K0FKEA,Vishay,C1000\n',
        encoding="utf-8",
    )
    out_md = d / "plan.md"
    out_json = d / "plan.json"
    c_bm, o_bm, e_bm = run("datasheet_lookup.py", "bom-plan", str(bom), "--top", "10", "--out", str(out_md))
    c_bj, _, _ = run("datasheet_lookup.py", "bom-plan", str(bom), "--top", "2", "--out", str(out_json))
    ok_bm = (
        c_bm == 0 and "Traceback" not in e_bm
        and "1 clone-suffix warnings" in o_bm
        and out_md.is_file() and "WARN (TOKMAS)" in out_md.read_text(encoding="utf-8")
        and c_bj == 0 and out_json.is_file() and json.loads(out_json.read_text(encoding="utf-8"))["included_parts"] == 2
    )

    c_br, o_br, e_br = run(
        "datasheet_lookup.py", "urls", "STM32G473VET6",
        "--country", "Brazil",
        "--extra-site", "localdist=https://example.com/search?q={mpn}",
        "--json",
    )
    ok_br = False
    if c_br == 0 and "Traceback" not in e_br:
        jb = json.loads(o_br)
        ok_br = (
            jb.get("target_country") == "Brazil"
            and "Brazil" in jb["search_queries"].get("local_distributors", "")
            and jb["distributor_urls"].get("custom", {}).get("localdist") == "https://example.com/search?q=STM32G473VET6"
        )

    c_bi, o_bi, e_bi = run("datasheet_lookup.py", "bom-plan", str(bom), "--country", "India", "--top", "5")
    ok_bi = c_bi == 0 and "country=India" in o_bi and "Traceback" not in e_bi

    bom_sc = d / "lookup_sc.csv"
    bom_sc.write_text(
        "Designator;MPN;Manufacturer\n"
        "R1,R2,R3,R4;CRCW060310K0FKEA;Vishay\n"
        "U1;PCA9685PW;NXP\n"
        "D1;PESD5V0S1BL;Nexperia\n",
        encoding="utf-8",
    )
    out_de = d / "plan_de.md"
    c_de, o_de, e_de = run(
        "datasheet_lookup.py", "bom-plan", str(bom_sc),
        "--top", "2", "--country", "Germany",
        "--extra-site", "conrad=https://www.conrad.de/search?q={mpn}",
        "--out", str(out_de),
    )
    de_txt = out_de.read_text(encoding="utf-8") if out_de.is_file() else ""
    ok_de = (
        c_de == 0 and "Traceback" not in e_de
        and "1 omitted" in o_de
        and "PCA9685PW" in o_de and "(nxp)" in o_de
        and "PESD5V0S1BL" in o_de and "(nexperia)" in o_de
        and "Local Discovery Queries (Germany)" in de_txt
        and "conrad.de/search?q=PCA9685PW" in de_txt
        and "Ozdisan" not in de_txt
    )

    out_tr = d / "plan_tr.md"
    c_tr, _, e_tr = run("datasheet_lookup.py", "bom-plan", str(bom_sc), "--top", "2", "--country", "T\u00fcrkiye", "--out", str(out_tr))
    ok_tr = c_tr == 0 and "Traceback" not in e_tr and out_tr.is_file() and "Ozdisan" in out_tr.read_text(encoding="utf-8")

    c_bad1, _, e_b1 = run("datasheet_lookup.py", "urls", "   ")
    c_bad2, _, e_b2 = run("datasheet_lookup.py", "urls", "STM32", "--vendor", "unknowncorp")
    c_bad3, _, e_b3 = run("datasheet_lookup.py", "bom-plan", str(d / "no_such.csv"))
    c_bad4, _, e_b4 = run("datasheet_lookup.py", "bom-plan", str(bom), "--top", "-1")
    c_bad5, _, e_b5 = run("datasheet_lookup.py", "urls", "STM32", "--country", "   ")
    c_bad6, _, e_b6 = run("datasheet_lookup.py", "urls", "STM32", "--extra-site", "noequals")
    c_bad7, _, e_b7 = run("datasheet_lookup.py", "urls", "STM32", "--extra-site", "bad=https://example.com/no-placeholder")
    c_bad8, _, e_b8 = run("datasheet_lookup.py", "urls", "STM32", "--extra-site", "bad=ftp://example.com/{mpn}")
    ok_bad = (
        all(x == 2 for x in (c_bad1, c_bad2, c_bad3, c_bad4, c_bad5, c_bad6, c_bad7, c_bad8))
        and all("Traceback" not in s for s in (e_b1, e_b2, e_b3, e_b4, e_b5, e_b6, e_b7, e_b8))
    )

    return [
        ("datasheet_lookup: ST auto-detect & 4-region URLs JSON", ok_st),
        ("datasheet_lookup: TI symlink datasheet PDF URL", ok_ti),
        ("datasheet_lookup: Infineon & JP distributor link", ok_inf),
        ("datasheet_lookup: Espressif, Vishay, generic fallback & override", ok_esp and ok_vi and ok_gen and ok_ovr),
        ("datasheet_lookup: --country & --extra-site dynamic discovery", ok_br and ok_bi),
        ("datasheet_lookup: semicolon CSV, IC-first --top, PCA/PESD & German MD", ok_de),
        ("datasheet_lookup: --country Turkiye (with umlaut) adds Ozdisan column", ok_tr),
        ("datasheet_lookup: bom-plan clone flag, --top, MD/JSON output", ok_bm),
        ("datasheet_lookup: invalid inputs rc=2 (no traceback)", ok_bad),
    ]


def test_validator(d: Path) -> list[tuple[str, bool]]:
    sk = d / "sample-skill"
    (sk / "references").mkdir(parents=True)
    (sk / "SKILL.md").write_text(
        "---\nname: sample-skill\ndescription: Short valid test skill.\n---\n"
        "[ok](references/a(1).md)\n[code](#use-foo)\n## Use `foo`\n",
        encoding="utf-8",
    )
    (sk / "references" / "a(1).md").write_text("# Ref\n", encoding="utf-8")
    c_ok, o_ok, _ = run("validate_skill.py", str(sk))

    sk_bad = d / "bad-skill"
    (sk_bad / "references").mkdir(parents=True)
    (sk_bad / "SKILL.md").write_text(
        "---\nname: bad-skill\ndescription: Bad links.\n---\n"
        "[x](file:///etc/passwd)\n[y](<> \"t\")\n[z](#missing-heading)\n",
        encoding="utf-8",
    )
    c_bad, _, e_bad = run("validate_skill.py", str(sk_bad))

    c_pkg, o_pkg, _ = run("validate_skill.py", str(S.parent))
    return [
        ("validator: balanced parens link a(1).md passes", c_ok == 0 and "ALL CHECKS PASSED" in o_ok),
        ("validator: file://, empty <> and broken #anchor rejected", c_bad == 1 and "file://" in e_bad and "Empty link" in e_bad and "Broken anchor" in e_bad),
        ("package: validate_skill (0 errors, 0 warnings)", c_pkg == 0 and "WARNING:" not in o_pkg and "ALL CHECKS PASSED" in o_pkg),
    ]


GBR = "%TF.FileFunction,{ff}*%\n%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\n%ADD10R,0.900000X0.950000*%\n%ADD11C,0.100000*%\n%TO.P,{ref},1*%\nD10*\nX5000000Y-5000000D03*\n%TD*%\nM02*\n"
DRL = "M48\n; #@! TF.FileFunction,Plated,1,2,PTH\nFMAT,2\nMETRIC\nT1C0.300\n%\nG90\nG05\nT1\nX{x}Y-5.0\nM30\n"


def test_gerber_audit(d: Path) -> list[tuple[str, bool]]:
    def pack(name: str, x: str = "5.0", **over: str | None) -> str:
        p = d / name
        p.mkdir()
        files = {
            "b-F_Mask.gts": GBR.format(ff="Soldermask,Top", ref="R1"), "b-F_Paste.gtp": GBR.format(ff="Paste,Top", ref="R1"),
            "b-F_Cu.gtl": GBR.format(ff="Copper,L1,Top", ref="R1"), "b-PTH.drl": DRL.format(x=x),
        }
        files.update({k.replace("_dot_", "."): v for k, v in over.items()})
        for k, v in files.items():
            if v is not None:
                (p / k).write_text(v, encoding="utf-8")
        return str(p)

    def chk(rc_exp: int, needle: str, *a: str) -> bool:
        c, o, e = run("gerber_audit.py", "open-vias", *a)
        return c == rc_exp and needle in o + e and "Traceback" not in e

    # hole pi*0.15^2*1.6 = 0.11310 mm3; solder 0.9*0.95*0.12*0.5 = 0.05130 mm3; ratio 2.20
    opened = pack("g_open")
    z = d / "g.zip"
    with zipfile.ZipFile(z, "w") as zf:
        for f in Path(opened).iterdir():
            zf.write(f, f.name)
    mask = "b-F_Mask.gts"
    lpc = pack("g_lpc", **{mask: GBR.format(ff="Soldermask,Top", ref="R1").replace("%LPD*%", "%LPC*%")})
    nopaste = pack("g_nopaste", **{"b-F_Paste.gtp": None})
    inch = pack("g_inch", **{"b-PTH.drl": DRL.format(x="5.0").replace("METRIC", "INCH").replace("T1C0.300", "T1C0.0118").replace("X5.0Y-5.0", "X0.19685Y-0.19685")})
    nodot = pack("g_nodot", **{"b-PTH.drl": DRL.format(x="5.0").replace("X5.0Y-5.0", "X5000Y-5000")})
    # Two regions leave a 0.55 mm mask web over the via: covered
    web = "".join(f"G36*\nX{a}Y-5475000D02*\nX{b}Y-5475000D01*\nX{b}Y-4525000D01*\nX{a}Y-4525000D01*\nX{a}Y-5475000D01*\nG37*\n" for a, b in ((4550000, 4725000), (5275000, 5450000)))
    dotted = pack("g_dot", **{mask: GBR.format(ff="Soldermask,Top", ref="R1").replace("X5000000Y-5000000D03*\n", web)})
    return [
        ("gerber: open via in 0603 pad, ratio 2.20", chk(1, "VIOLATION R1.1 (top): 1 open + 0 edge-touching via(s) | hole/solder volume 2.20", opened)),
        ("gerber: zip gives the same verdict", chk(1, "volume 2.20", str(z))),
        ("gerber: via outside the pad is clean", chk(0, "violations: 0", pack("g_out", x="7.0"))),
        ("gerber: via grazing the pad edge is only a review", chk(0, "REVIEW 1 pad(s)", pack("g_edge", x="5.55"))),
        ("gerber: masked web over the via is clean", chk(0, "0 open + 0 edge", dotted)),
        ("gerber: Type VII order accepted with a warning", chk(0, "IPC-4761 Type VII", opened, "--filled-capped")),
        ("gerber: inch drill file handled", chk(1, "R1.1", inch)),
        ("gerber: clear polarity on mask is uncheckable", chk(2, "LPC", lpc)),
        ("gerber: missing paste layer is uncheckable", chk(2, "paste", nopaste)),
        ("gerber: drill without decimal point is uncheckable", chk(2, "decimal", nodot)),
    ]


def _fp(ref: str, x: float, y: float, pads: str, lib: str = "Test:X") -> str:
    return f'  (footprint "{lib}" (layer "F.Cu") (at {x} {y})\n    (property "Reference" "{ref}" (at 0 0))\n{pads})\n'


def _pad(num: str, net: str, x: float = 0, y: float = 0, w: float = 1, h: float = 1, extra: str = "") -> str:
    return f'    (pad "{num}" smd rect (at {x} {y}) (size {w} {h}) (layers "F.Cu" "F.Mask") (net "{net}"){extra})\n'


def _zone(net: str, layer: str, *polys) -> str:
    fills = "".join('    (filled_polygon (layer "%s") (pts %s))\n' % (layer, " ".join(f"(xy {x} {y})" for x, y in q)) for q in polys)
    return f'  (zone (net_name "{net}") (layer "{layer}")\n    (polygon (pts (xy 0 0)))\n{fills})\n'


def _via(net: str, x: float, y: float) -> str:
    return f'  (via (at {x} {y}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "{net}"))\n'


def _rect(x0: float, y0: float, x1: float, y1: float):
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


BOARD4 = """(kicad_pcb (version 20250114) (generator "test")
  (layers (0 "F.Cu" signal) (4 "In1.Cu" signal "GND") (6 "In2.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
  (gr_rect (start 0 0) (end %s %s) (layer "Edge.Cuts"))
"""


def test_field_checks(d: Path) -> list[tuple[str, bool]]:
    def pcb(name: str, body: str, w: float = 80, h: float = 80) -> str:
        p = d / f"{name}.kicad_pcb"
        p.write_text(BOARD4 % (w, h) + body + ")\n", encoding="utf-8")
        return str(p)

    def jw(name: str, obj) -> str:
        p = d / name
        p.write_text(json.dumps(obj), encoding="utf-8")
        return str(p)

    def chk(script: str, rc_exp: int, needle: str, *a: str) -> bool:
        c, o, e = run(script, *a)
        return c == rc_exp and needle in o + e and "Traceback" not in e

    fid = "".join(_fp(f"FID{i}", x, y, _pad("1", ""), "Fiducial:Fiducial_1mm") for i, (x, y) in enumerate(((10, 10), (70, 10), (10, 70)), 1))
    asm_ok = pcb("asm_ok", fid + _fp("R1", 40, 40, _pad("1", "A")))
    small = pcb("asm_small", _fp("R1", 30, 30, _pad("1", "A")), 60, 68)
    rail = pcb("asm_rail", fid + _fp("R1", 2, 40, _pad("1", "A")) + _fp("J1", 40, 78, _pad("1", "A")))
    one_side = pcb("asm_one", fid + _fp("J1", 40, 78, _pad("1", "A")))
    near_fid = pcb("asm_fid", fid + _fp("FID4", 2, 40, _pad("1", ""), "Fiducial:Fiducial_1mm"))
    seg = lambda net, layer: f'  (segment (start 10 20) (end 50 20) (width 0.2) (layer "{layer}") (net "{net}"))\n'
    many = pcb("vias", seg("/ESTOP", "F.Cu") + "".join(_via("/ESTOP", 10 + i, 20) for i in range(9)) + "".join(_via("/LED", 10 + i, 30) for i in range(9)))
    clamp = lambda n: pcb(f"esd{n}", _fp("D1", 20, 20, _pad("1", "GND") + _pad("2", "SIG", 3)) + "".join(_via("GND", 20.9 + 0.7 * i, 20) for i in range(n)) + _via("GND", 28, 20))
    noisy = pcb("noisy", seg("/SCK", "B.Cu") + seg("/LED", "B.Cu") + _zone("VBUS", "In2.Cu", _rect(0, 0, 40, 40)))
    far = pcb("noisy_far", seg("/SCK", "F.Cu") + _zone("VBUS", "In2.Cu", _rect(0, 0, 40, 40)))
    supply = ' (pinfunction "VDD") (pintype "power_in")'
    ic = _fp("U1", 20, 20, _pad("1", "+3V3", extra=supply) + _pad("2", "GND", 3))
    cap = lambda x: _fp("C1", x, 20, _pad("1", "+3V3") + _pad("2", "GND", 0, 2))

    # 1 oz at 60 C: rho 1.724e-5*(1+0.00393*40) = 1.9950e-5 ohm*mm -> 0.57328 mOhm/sq; 50 x 5 mm strip = 10 sq = 5.733 mOhm
    ends = _fp("J1", 9.5, 12.5, _pad("1", "P", w=1, h=5)) + _fp("J2", 60.5, 12.5, _pad("1", "P", w=1, h=5))
    strip = pcb("strip", ends + _zone("P", "F.Cu", _rect(10, 10, 60, 15)))
    neck = pcb("neck", ends + _zone("P", "F.Cu", _rect(10, 10, 34.75, 15), _rect(34.75, 12.3, 35.25, 12.7), _rect(35.25, 10, 60, 15)))
    cut = pcb("cut", ends + _zone("P", "F.Cu", _rect(10, 10, 34, 15), _rect(36, 10, 60, 15)))
    unfilled = pcb("unfilled", ends + _zone("P", "F.Cu"))
    rule = lambda a, mv, pin="J2.1": jw(f"cu_{a}_{mv}_{pin}.json", {"rules": [{"net": "P", "a": "J1.1", "b": [pin], "current_a": a, "max_drop_mv": mv}]})
    oz = ("--outer-oz", "1", "--inner-oz", "0.5", "--grid-mm", "0.25")

    def strip_value() -> bool:
        c, o, _ = run("copper_solver.py", strip, rule(1, 10), *oz)
        m = re.search(r"R=([\d.]+) mOhm", o)
        return c == 0 and bool(m) and 5.733 <= float(m[1]) <= 5.733 * 1.05  # the worse of two grids is reported on purpose

    td = jw("td_pour.json", {"rules": [{"net": "P", "a": "J1.1", "b": "J2.1", "current_a": 1, "max_drop_mv": 10}]})
    au = "pcb_audit.py"
    good = {"name": "asm", "run": [au, "assembly-limits", asm_ok]}
    fail = {"name": "small", "run": [au, "assembly-limits", small, "--min-board", "70x70"]}
    lost = {"name": "lost", "run": [au, "assembly-limits", str(d / "none.kicad_pcb")]}
    rc = lambda name, *c: jw(name, {"board": "b.kicad_pcb", "checks": list(c)})

    def sarif() -> bool:
        c, o, _ = run("run_checks.py", rc("rc_f.json", good, fail, lost), "--out", str(d / "rep"))
        j = json.loads((d / "rep.sarif").read_text(encoding="utf-8"))
        res = j["runs"][0]["results"]
        return c == 1 and "1 PASS | 1 FAIL | 1 UNCHECKABLE" in o and any(r["level"] == "error" and "BOARD SIZE" in r["message"]["text"] for r in res)

    # Plane split by a 2 mm slot at x = 39-41; the bridge starts `down` mm below the track, so the detour is 2 x down.
    split = lambda name, down, layer="F.Cu", tail="": pcb(name, seg("/SCK", layer) + _zone("GND", "In1.Cu", _rect(0, 0, 39, 80), _rect(41, 0, 80, 80), _rect(39, 20 + down, 41, 80)) + tail)
    ends2 = _fp("U1", 10, 20, _pad("1", "SW")) + _fp("L1", 50, 20, _pad("1", "SW"))
    tr = lambda x1, x2, w, y=20, net="SW": f'  (segment (start {x1} {y}) (end {x2} {y}) (width {w}) (layer "F.Cu") (net "{net}"))\n'
    wide = pcb("ld_old", ends2 + tr(10, 50, 0.5))

    def plan_file(name: str, **what: list[str]) -> str:
        (d / f"{name}.json").write_text(json.dumps({"changes": [{"id": "1", "why": "test", **what}]}), encoding="utf-8")
        return str(d / f"{name}.json")
    thin = pcb("ld_thin", ends2 + tr(10, 29, 0.5) + tr(29, 31, 0.18) + tr(31, 50, 0.5))
    spur = pcb("ld_spur", ends2 + tr(10, 50, 0.5) + tr(30, 31, 0.18))
    open_ = pcb("ld_open", ends2 + tr(10, 29, 0.5) + tr(31, 50, 0.5))
    longer = pcb("ld_long", ends2 + tr(10, 50, 0.5) + "".join(_via("SW", 20 + i, 20) for i in range(3)))
    small_pad = lambda t: t.replace('(size 1 1)', '(size 0.25 1)')
    fine_old, fine_new = pcb("ld_fo", small_pad(ends2) + tr(10, 50, 0.3)), pcb("ld_fn", small_pad(ends2) + tr(10, 12, 0.18) + tr(12, 50, 0.3))
    pour = _zone("SW", "B.Cu", _rect(0, 0, 5, 5))
    return [
        ("return-path: 8 mm down and back = 16 mm detour, gate only for named nets",
         chk(au, 1, "crosses a 2.", "return-path", split("rp8", 8), "--nets", "SCK") and chk(au, 1, "detours 16 mm", "return-path", split("rp8", 8), "--nets", "SCK") and chk(au, 0, "REVIEW SCK F.Cu", "return-path", split("rp8", 8))),
        ("return-path: 2 mm detour passes, but not with a 2 mm limit", chk(au, 0, "violations: 0", "return-path", split("rp1", 1), "--nets", "SCK") and chk(au, 1, "violations: 1", "return-path", split("rp1", 1), "--nets", "SCK", "--max-extra-mm", "1.5")),
        ("return-path: track two layers from the plane is not a pass", chk(au, 2, "without a ground plane", "return-path", split("rpb", 8, "B.Cu", seg("/SCK2", "F.Cu").replace("20)", "70)")), "--nets", "SCK")),
        ("return-path: a pour full of tracks is not a plane", chk(au, 2, "No solid ground plane", "return-path", pcb("rpn", seg("/SCK", "F.Cu") + _zone("GND", "F.Cu", _rect(0, 0, 80, 80))))),
        ("layout-diff: with a plan, copper and parts outside it are a violation, without one the check is not done, and planned copper that did not change is named",
         chk(au, 2, "MISSING no plan", "layout-diff", wide, thin, "--plan", str(d / "none.json")) and chk(au, 1, "unplanned layout change: nets SW", "layout-diff", wide, thin, "--plan", plan_file("p1", nets=["OTHER"]))
         and chk(au, 0, "LAYOUT DIFF", "layout-diff", wide, thin, "--plan", plan_file("p2", layout=["SW"])) and chk(au, 1, "of L1 did not happen", "layout-diff", wide, thin, "--plan", plan_file("p3", layout=["SW", "L1"]))
         and chk(au, 0, "LAYOUT DIFF", "layout-diff", wide, wide, "--plan", str(d / "none.json"))),
        ("layout-diff: identical layouts are clean", chk(au, 0, "violations: 0 | to review: 0", "layout-diff", wide, wide, "--nets", "SW")),
        ("layout-diff: new 0.18 mm neck in a 0.5 mm path", chk(au, 1, "narrowest copper L1.1 to U1.1 went 0.50 -> 0.18", "layout-diff", wide, thin, "--nets", "SW") and chk(au, 0, "REVIEW SW: narrowest", "layout-diff", wide, thin)),
        ("layout-diff: thin side spur is not a neck", chk(au, 0, "violations: 0 | to review: 0", "layout-diff", wide, spur, "--nets", "SW")),
        ("layout-diff: taper into a 0.25 mm pad is only listed", chk(au, 0, "fine-pitch pad", "layout-diff", fine_old, fine_new, "--nets", "SW")),
        ("return-path: slanted 0.14 mm slit is not jumped diagonally",
         chk(au, 1, "detours > 20 mm", "return-path", pcb("rpd", seg("/SCK", "F.Cu") + _zone("GND", "In1.Cu", [(0, 0), (50.1, 0), (0, 50.1)], [(50.3, 0), (80, 0), (80, 80), (0, 80), (0, 50.3)])), "--nets", "SCK")),
        ("return-path: branched track is judged by its worst crossing",
         chk(au, 1, "detours > 20 mm", "return-path", pcb("rpt", "".join(f'  (segment (start {a} {b}) (end {c} {e}) (width 0.2) (layer "F.Cu") (net "/SCK"))\n' for a, b, c, e in ((35, 30, 39.5, 30), (39.5, 30, 39.5, 50), (39.5, 50, 35, 50), (39.5, 40, 45, 40))) + _zone("GND", "In1.Cu", _rect(0, 0, 39, 80), _rect(41, 0, 80, 80))), "--nets", "SCK")),
        ("return-path: thin L-shaped board still has its plane",
         chk(au, 0, "planes In1.Cu", "return-path", pcb("rpl", seg("/SCK", "F.Cu").replace("20)", "5)") + _zone("GND", "In1.Cu", _rect(0, 0, 80, 8), _rect(0, 8, 8, 80))), "--nets", "SCK")),
        ("layout-diff: leaving direct pad-to-pad contact is a note, not a neck",
         chk(au, 0, "direct pad/via contact -> 0.50", "layout-diff", pcb("ld_t0", _fp("U1", 20, 20, _pad("1", "SW", w=2, h=2)) + _fp("C1", 20.5, 20, _pad("1", "SW", w=2, h=2))), pcb("ld_t1", _fp("U1", 20, 20, _pad("1", "SW", w=2, h=2)) + _fp("C1", 24, 20, _pad("1", "SW", w=2, h=2)) + tr(20, 24, 0.5)), "--nets", "SW")),
        ("layout-diff: a long thin track is not a taper", chk(au, 1, "38.0 mm of track that thin", "layout-diff", fine_old, pcb("ld_flong", small_pad(ends2) + tr(10, 48, 0.18) + tr(48, 50, 0.3)), "--nets", "SW")),
        ("layout-diff: tracks that cross without a common end are joined", chk(au, 0, "violations: 0", "layout-diff", wide, pcb("ld_x", ends2 + tr(10, 30, 0.5) + tr(30, 50, 0.5, 21) + '  (segment (start 28 18.6) (end 32 22.6) (width 0.5) (layer "F.Cu") (net "SW"))\n' + '  (segment (start 49 19) (end 49 23) (width 0.5) (layer "F.Cu") (net "SW"))\n' + tr(48, 50, 0.5)), "--nets", "SW")),
        ("return-path: a limit above 20 mm is honoured", chk(au, 0, "violations: 0", "return-path", split("rp12", 12), "--nets", "SCK", "--max-extra-mm", "25") and chk(au, 1, "violations: 1", "return-path", split("rp12", 12), "--nets", "SCK", "--max-extra-mm", "23")),
        ("layout-diff: opened track fails when named; extra vias are listed", chk(au, 1, "joined by tracks before", "layout-diff", wide, open_, "--nets", "SW") and chk(au, 0, "REVIEW SW: L1.1 and U1.1 were joined", "layout-diff", wide, open_) and chk(au, 0, "vias 0 -> 3", "layout-diff", wide, longer)),
        ("layout-diff: a poured named net is not a pass", chk(au, 2, "poured or renamed", "layout-diff", wide, pcb("ld_pour", ends2 + tr(10, 50, 0.5) + pour), "--nets", "SW") and chk(au, 0, "thinnest track went 0.50 -> 0.18", "layout-diff", wide, pcb("ld_pthin", ends2 + tr(10, 50, 0.18) + pour))),
        ("assembly: compliant board passes", chk(au, 0, "violations: 0", "assembly-limits", asm_ok, "--min-board", "70x70")),
        ("assembly: undersized board and missing fiducials", chk(au, 1, "BOARD SIZE 60.0x68.0", "assembly-limits", small, "--min-board", "70x70")),
        ("assembly: size not judged without --min-board", not chk(au, 1, "BOARD SIZE", "assembly-limits", small)),
        ("assembly: both edge pairs blocked needs rails", chk(au, 1, "RAIL no opposite", "assembly-limits", rail)),
        ("assembly: one free edge pair is enough", chk(au, 0, "violations: 0", "assembly-limits", one_side)),
        ("assembly: fiducial too close to edge", chk(au, 1, "FID4 is 2.00 mm", "assembly-limits", near_fid)),
        ("via-budget: 9 vias fail only on the critical net", chk(au, 1, "ESTOP: 9 vias over 40 mm (> 8, critical net)", "via-budget", many, "--critical", "ESTOP") and chk(au, 1, "violations: 1", "via-budget", many, "--critical", "ESTOP")),
        ("via-budget: unmatched critical regex is uncheckable", chk(au, 2, "No net matches", "via-budget", many, "--critical", "BRAKE")),
        ("esd-ground: one near via fails, two pass", chk(au, 1, "D1: 1 ground via(s)", "esd-ground", clamp(1), "--refs", "D1") and chk(au, 0, "violations: 0", "esd-ground", clamp(2), "--refs", "D1")),
        ("via-budget: a pour does not exempt a critical net; rails are not signals",
         chk(au, 1, "violations: 1", "via-budget", pcb("vias_pour", seg("/ESTOP", "F.Cu") + "".join(_via("/ESTOP", 10 + i, 20) for i in range(9)) + "".join(_via("+3V3", 10 + i, 30) for i in range(25)) + _zone("/ESTOP", "F.Cu", _rect(0, 0, 5, 5))), "--critical", "ESTOP")),
        ("esd-ground: vias of another ground net do not count", chk(au, 1, "D1: 0 ground via(s)", "esd-ground", pcb("esd_ag", _fp("D1", 20, 20, _pad("1", "PGND")) + _via("AGND", 20.9, 20) + _via("AGND", 21.2, 20)), "--refs", "D1")),
        ("decoupling: GNDA is a ground name", chk(au, 0, "violations: 0", "decoupling", pcb("dc_gnda", ic.replace("GND", "GNDA") + cap(17).replace("GND", "GNDA")))),
        ("esd-ground: unknown clamp is uncheckable", chk(au, 2, "D9: not found", "esd-ground", clamp(3), "--refs", "D9")),
        ("noisy-plane: 30 mm beside the bus pour", chk(au, 1, "SCK: 30 mm next to VBUS", "noisy-plane", noisy, "--noisy", "VBUS", "--victims", "SCK")),
        ("noisy-plane: two layers away is clean", chk(au, 0, "violations: 0", "noisy-plane", far, "--noisy", "VBUS", "--victims", "SCK")),
        ("noisy-plane: wrong pour name is uncheckable", chk(au, 2, "No filled pour", "noisy-plane", noisy, "--noisy", "VBAT", "--victims", "SCK")),
        ("decoupling: 2 mm passes, 12 mm and none fail", chk(au, 0, "violations: 0", "decoupling", pcb("dc_ok", ic + cap(17))) and chk(au, 1, "nearest is C1", "decoupling", pcb("dc_far", ic + cap(33))) and chk(au, 1, "1 of 2 supply pin(s) too far, worst pin 9", "decoupling", pcb("dc_two", ic.replace(_pad("2", "GND", 3), _pad("2", "GND", 3) + _pad("9", "+3V3", 14, extra=supply)) + cap(17))) and chk(au, 1, "no capacitor", "decoupling", pcb("dc_none", ic))),
        ("trace-drop: pour path is uncheckable, not open", chk(au, 2, "use copper_solver.py", "trace-drop", strip, td)),
        ("copper: 10-square strip = 5.733 mOhm, never optimistic", strip_value()),
        ("copper: short neck caught by density, not by drop", chk("copper_solver.py", 1, "density > 15", neck, rule(10, 100), *oz) and chk("copper_solver.py", 0, "OK P", strip, rule(10, 100), *oz)),
        ("copper: split pour has no path", chk("copper_solver.py", 1, "no copper path", cut, rule(1, 10), *oz)),
        ("copper: unfilled zone and unknown pin are uncheckable", chk("copper_solver.py", 2, "refill zones", unfilled, rule(1, 10), *oz) and chk("copper_solver.py", 2, "J9.1", strip, rule(1, 10, "J9.1"), *oz)),
        ("run-checks: mixed verdict, JSON and SARIF", sarif()),
        ("run-checks: uncheckable is never a pass unless allowed", chk("run_checks.py", 2, "1 UNCHECKABLE", rc("rc_u.json", good, lost)) and chk("run_checks.py", 0, "1 SKIPPED", rc("rc_s.json", good, {**lost, "allow_uncheckable": True}))),
        ("run-checks: wrong arguments can never be allowed", chk("run_checks.py", 2, "1 ERROR", rc("rc_e.json", good, {"name": "typo", "run": [au, "assembly-limits", asm_ok, "--min-bord", "70x70"], "allow_uncheckable": True}))),
        ("run-checks: foreign command rejected", chk("run_checks.py", 2, "must start with one of", rc("rc_x.json", {"name": "x", "run": ["../evil.py"]}))),
    ]


def test_empty_input(d: Path) -> list[tuple[str, bool]]:
    """No check may call an empty design clean. Commands are read from the scripts, so a new one without a case here fails too."""
    w = lambda name, text: (d / name).write_text(text, encoding="utf-8") and str(d / name)
    pcb = w("e.kicad_pcb", BOARD4 % (80, 80) + ")\n")
    net = w("e.xml", '<export><components><comp ref="X1"><value>x</value></comp></components><nets><net name="A"><node ref="X1" pin="1"/></net></nets></export>')
    rules, zipped = w("rules.json", '{"rules": []}'), str(d / "e.zip")
    zipfile.ZipFile(zipped, "w").close()
    bom, cpl = w("bom.csv", "Designator,Comment\n"), w("cpl.csv", "Designator,Mid X,Mid Y,Layer,Rotation\n")
    project = d / "proj"
    project.mkdir()
    run("gate_state.py", "init", str(project), "--name", "Empty", "--rev", "0.1")
    cases = {
        "pcb_audit.py": {"proximity": [pcb, rules], "mounting-holes": [pcb], "density": [pcb], "trace-drop": [pcb, rules], "assembly-limits": [pcb], "via-budget": [pcb, "--critical", "STOP"], "esd-ground": [pcb, "--refs", ","],
                         "decoupling": [pcb], "noisy-plane": [pcb, "--noisy", "V", "--victims", "S"], "return-path": [pcb], "layout-diff": [pcb, pcb], "progress": [pcb], "parity": [pcb, net], "netlist": [pcb, "--out", str(d / "fromboard.xml")], "board-mate": [pcb, pcb, "--dx", "0", "--dy", "0", "--pairs", "J1:J2"]},
        "drc_audit.py": {"drc": [w("drc.json", "{}")], "erc": [w("erc.json", "{}")], "gerber-match": [pcb, zipped], "bom-cpl-match": [bom, cpl]},
        "gerber_audit.py": {"open-vias": [zipped]},
        "assembly_prep.py": {"cpl-fix": [cpl, "--out", str(d / "o.csv")], "lcsc-check": [bom, "--mock-json", w("mock.json", "{}")]},
        "board_graph.py": {"draft": [w("e0g.xml", "<export/>"), "--out", str(d / "bg.json")], "import-blocks": [w("b0.json", "{}"), net, "--out", str(d / "bgi.json")], "check": [w("bg0.json", '{"schema_version": 1, "ambient_c": 25, "supplies": {}, "blocks": []}'), net]},
        "gate_state.py": {"verify-evidence": [str(project)], "verify-manifest": [str(project)], "manifest": [str(project), "--rev", "0.1", "--files", bom, "--strict"], "init": None, "status": None, "record": None, "invalidate": None},
        "netlist_rules.py": {"": [net]}, "intent_check.py": {"": [w("intent.json", '{"must_connect": [], "must_not_connect": [], "must_be_open": []}'), net]},
        "copper_solver.py": {"": [pcb, rules, "--outer-oz", "1", "--inner-oz", "1"]}, "run_checks.py": {"": [w("checks.json", '{"checks": []}')]},
        "project_scan.py": {"": [str(project)]},
        "ledger.py": {"draft": [w("e0l.xml", "<export/>"), "--out", str(d / "l.json")], "check": [w("l0.json", '{"parts": {}}'), net], "diff": [w("e1l.xml", "<export/>"), net], "text": [w("none.pdf", "%PDF-1.4 nothing")], "accept": [w("l1.json", '{"parts": {}}'), net, "X1.1", "--because", "a long enough reason"]},
    }
    not_checks = {"pcb_calc.py", "datasheet_lookup.py", "validate_skill.py", "run_tests.py", "bg_checks.py", "bg_physics.py", "bg_postlayout.py", "bg_design.py", "bg_buckboost.py"}
    out = [("empty input: every script is either listed here or declared not to be a check", {p.name for p in S.glob("*.py")} == set(cases) | not_checks)]
    for script, commands in cases.items():
        found = set(re.findall(r'add_parser\(\s*"([^"]+)"', (S / script).read_text(encoding="utf-8"))) or {""}
        out.append((f"empty input: every command of {script} has a case", found == set(commands)))
        for name, a in commands.items():
            if a is not None:  # None: the command records state and gives no verdict
                c, o, e = run(script, *([name] if name else []), *a)
                out.append((f"empty input is not clean: {script} {name}".rstrip(), c in (1, 2) and "Traceback" not in e and "usage:" not in e))
    return out


def test_project_scan(d: Path) -> list[tuple[str, bool]]:
    """Whole project folders, written here: reused, missing, looping, and orphaned sheets, two boards, switched-off rules."""
    prop = lambda k, v: f'(property "{k}" "{v}" (at 0 0 0))'

    def sym(ref: str, value: str, uid: str, paths: dict[str, str] | None = None, fp: str = "L:F", dnp: str = "no", sheet: str = "http://x/a.pdf", unit: int = 1) -> str:
        inst = "(instances (project \"p\" " + " ".join(f'(path "{p}" (reference "{n}") (unit {unit}))' for p, n in (paths or {"/r": ref}).items()) + "))"
        return f'(symbol (lib_id "L:{ref[0]}") (at 1 1 0) (unit {unit}) (in_bom yes) (on_board yes) (dnp {dnp}) (uuid "{uid}") {prop("Reference", ref)} {prop("Value", value)} {prop("Footprint", fp)} {prop("Datasheet", sheet)} {inst})'

    sub = lambda name, file, uid: f'(sheet (at 1 1) (size 9 9) (uuid "{uid}") {prop("Sheetname", name)} {prop("Sheetfile", file)})'
    sch = lambda *body, uid="r": f'(kicad_sch (version 20250114) (generator "eeschema") (uuid "{uid}") (paper "A4") ' + " ".join(body) + ")"
    part = lambda ref, value, fp="L:F", attr="": f'(footprint "{fp}" (layer "F.Cu") (at 9 9) {prop("Reference", ref)} {prop("Value", value)} {f"(attr {attr})" if attr else ""} (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")))'
    stack = '(setup (stackup (layer "F.Cu" (type "copper") (thickness 0.07)) (layer "B.Cu" (type "copper") (thickness 0.07))))'
    pcb = lambda *body, setup=stack: '(kicad_pcb (version 20241229) (generator "pcbnew") (general (thickness 1.6)) (layers (0 "F.Cu" signal) (2 "B.Cu" signal)) ' + setup + " " + " ".join(body) + ")"

    def pro(hole: float = 0.25, ignored: tuple = (), exclusions: int = 0) -> str:
        return json.dumps({"board": {"design_settings": {"rules": {"min_hole_clearance": hole, "min_copper_edge_clearance": 0.3}, "rule_severities": {k: "ignore" for k in ignored}, "drc_exclusions": ["x"] * exclusions}},
                           "net_settings": {"classes": [{"name": "Default", "clearance": 0.2}]}, "erc": {"rule_severities": {}, "erc_exclusions": []}})

    def folder(name: str, files: dict[str, str]) -> str:
        for f, text in files.items():
            (d / name / f).parent.mkdir(parents=True, exist_ok=True)
            (d / name / f).write_text(text, encoding="utf-8")
        return str(d / name)

    def scan(name: str, files: dict[str, str], *a: str) -> tuple[int, str]:
        c, o, e = run("project_scan.py", folder(name, files), *a)
        return (c, o) if "Traceback" not in e else (99, e)

    def strict(name: str, project: str) -> tuple | None:
        from run_checks import strict_copy
        src = Path(folder(name, {"m.kicad_pro": project, "m.kicad_pcb": "x"}))
        got = strict_copy(src / "m.kicad_pcb", src / "copy")[0]
        if got is None:
            return None
        ds = json.loads(got.with_suffix(".kicad_pro").read_text(encoding="utf-8"))["board"]["design_settings"]
        return ds["rules"]["min_hole_clearance"], ds["rule_severities"]["shorting_items"], ds["rule_severities"]["silk_overlap"], len(ds["drc_exclusions"]), (src / "m.kicad_pro").read_text(encoding="utf-8") == project

    def soft_rules() -> tuple:
        from run_checks import strict_project
        p = d / "soft.kicad_pro"
        p.write_text(json.dumps({"board": {"design_settings": {"rules": {}, "rule_severities": {"clearance": "warning"}}}, "net_settings": {"classes": [{"name": "Default", "clearance": 0.0}]}, "erc": {"rule_severities": {"pin_to_pin": "ignore"}, "erc_exclusions": ["x"]}}), encoding="utf-8")
        got, drc, erc = strict_project(p)
        return (got["net_settings"]["classes"][0]["clearance"], got["board"]["design_settings"]["rule_severities"]["clearance"], got["erc"]["rule_severities"]["pin_to_pin"], len(got["erc"]["erc_exclusions"])) if drc and erc else ()

    def fresh() -> list[tuple]:
        from run_checks import only_new
        row = lambda uid, sev, kind="clearance": {"type": kind, "severity": sev, "items": [{"uuid": uid}]}
        (d / "nrm.json").write_text(json.dumps({"violations": [row("a", "error"), row("b", "warning")]}), encoding="utf-8")
        (d / "str.json").write_text(json.dumps({"violations": [row("a", "error"), row("b", "error"), row("c", "error", "silk_overlap")]}), encoding="utf-8")
        only_new(d / "str.json", d / "nrm.json")
        return [(v["type"], v["severity"]) for v in json.loads((d / "str.json").read_text(encoding="utf-8"))["violations"]]

    leaf = sch(sym("R1", "10k", "u1", {"/r/s1": "R101", "/r/s2": "R201"}), uid="leaf")
    top = sch(sub("A", "sub/ch.kicad_sch", "s1"), sub("B", "sub/ch.kicad_sch", "s2"), sym("U1", "CHIP", "u9"), '(text "Copper 70um" (at 1 1 0))')
    good = {"m.kicad_sch": top, "sub/ch.kicad_sch": leaf, "m.kicad_pro": pro(), "m.kicad_pcb": pcb(part("R101", "10k"), part("R201", "10k"), part("U1", "CHIP"))}
    clean = scan("clean", good, "--out", str(d / "in.json"), "--md", str(d / "in.md"))
    report = json.loads((d / "in.json").read_text(encoding="utf-8"))
    for e in report["reading_list"]:
        e.update(read=True, notes="seen")
    (d / "in.json").write_text(json.dumps(report), encoding="utf-8")
    all_read = scan("clean", {}, "--out", str(d / "in.json"), "--require-read")
    again = scan("clean", {"sub/ch.kicad_sch": leaf.replace("10k", "12k"), "m.kicad_pcb": good["m.kicad_pcb"].replace("10k", "12k")}, "--out", str(d / "in.json"), "--require-read")
    kept = {e["path"]: e for e in json.loads((d / "in.json").read_text(encoding="utf-8"))["reading_list"]}
    (d / "other.json").write_text('{"mine": 1}', encoding="utf-8")
    swap = lambda **k: {**good, **{{"sch": "m.kicad_sch", "pcb": "m.kicad_pcb", "pro": "m.kicad_pro"}[x]: v for x, v in k.items()}}
    xml = '<export><components><comp ref="R101"><value>10k</value><footprint>L:F</footprint></comp><comp ref="R201"><value>VAL</value><footprint>L:F</footprint></comp><comp ref="U1"><value>CHIP</value><footprint>L:F</footprint></comp></components><nets/></export>'
    two = {**{f"a/{k}": v for k, v in good.items()}, **{f"b/{k}": v for k, v in good.items()}}
    v6 = sch(sub("A", "sub/ch.kicad_sch", "s1"), '(symbol_instances (path "/s1/u1" (reference "R7") (unit 1) (value "10k") (footprint "")))')
    flat = re.sub(r"\(instances .*?\)\)\)\)", "", leaf)
    has = lambda got, rc, *needles: got[0] == rc and all(n in got[1] for n in needles)

    def partly_read() -> bool:
        data = json.loads((d / "pd.json").read_text(encoding="utf-8"))
        for e in data["reading_list"]:
            e["read"] = "pages 3-17 of 37" if e["path"] == "ds/a.pdf" else True
        (d / "pd.json").write_text(json.dumps(data), encoding="utf-8")
        ok = has(scan("pdf", {}, "--out", str(d / "pd.json"), "--require-read"), 0, "PARTLY READ 1: ds/a.pdf (pages 3-17 of 37)")
        data["reading_list"][0]["read"] = "looked at it"  # words without pages, or on a sheet, do not count
        (d / "pd.json").write_text(json.dumps(data), encoding="utf-8")
        return ok and scan("pdf", {}, "--out", str(d / "pd.json"), "--require-read")[0] == 2

    return [
        ("project scan: one sheet used twice gives two parts with their own numbers, and a folder that fits together is clean", has(clean, 0, "2 layers, 3 parts", "/A  sub/ch.kicad_sch  1 parts", "/B  sub/ch.kicad_sch", "0 contradiction(s), 0 gap(s), 0 to review")),
        ("project scan: every sheet, board, and note is on the reading list; read marks survive until the file changes", all_read[0] == 0 and again[0] == 2 and "changed since it was read" in again[1]
         and kept["m.kicad_sch"]["read"] and not kept["sub/ch.kicad_sch"]["read"] and kept["sub/ch.kicad_sch"]["notes"] == "seen" and "- [ ]" in (d / "in.md").read_text(encoding="utf-8")),
        ("project scan: a file that is not its own report is not overwritten", scan("clean", {}, "--out", str(d / "other.json"))[0] == 2 and (d / "other.json").read_text(encoding="utf-8") == '{"mine": 1}'),
        ("project scan: a missing sheet and a sheet inside itself are contradictions, an orphaned one is a question",
         has(scan("gone", {**good, "m.kicad_sch": sch(sub("A", "nope.kicad_sch", "s1")), "m.kicad_pcb": pcb()}), 1, "[sheet-missing]", "[sheet-unused] sub/ch.kicad_sch")
         and has(scan("loop", {**good, "m.kicad_sch": sch(sub("A", "m.kicad_sch", "s1")), "m.kicad_pcb": pcb()}), 1, "[sheet-loop]")),
        ("project scan: a part missing on the board, one too many, another value, another footprint, and another do-not-fit mark",
         has(scan("par1", swap(pcb=pcb(part("R101", "10k"), part("U1", "CHIP"), part("C5", "1u")))), 1, "[parts-missing]", "R201", "[parts-extra]", "C5")
         and has(scan("par2", swap(pcb=pcb(part("R101", "47"), part("R201", "10k", "L:G"), part("U1", "CHIP", attr="smd dnp")))), 1, "R101 (10k / 47)", "R201 (L:F / L:G)", "[dnp-differs]")),
        ("project scan: 47uF and 47u are the same value, 47 and 51 are not", (lambda m: m.same_value("47µF", "47u") and m.same_value("100 nF", "100n") and m.same_value("4k7", "4K7") and not m.same_value("47", "51") and not m.same_value("10p", "10u") and not m.same_value("10m", "10M") and not m.same_value("10uF", "10uH") and m.same_value("10R", "10") and not m.same_value("4k7", "4k99")
         and m.same_value("10mR", "10 mOhm") and m.same_value("100NF", "100nF") and m.same_value("2R2", "2.2") and not m.same_value("10R", "10F") and not m.same_value("1.0R0", "1") and not m.same_value("4.7k5", "4k7")
         and not m.same_value("10mOhm 1%", "10MOhm 1%") and not m.same_value("10m 1%", "10M 1%") and m.same_value("10k 1%", "10K 1%") and m.same_value("R01", "0.01R") and m.same_value("LM358M", "lm358m"))(__import__("project_scan"))),
        ("project scan: copper-to-hole test at 0 or at an odd 0.191 mm, hidden findings, and an ignored short are named, a silk rule is not",
         has(scan("r0", swap(pro=pro(0.0))), 0, "min_hole_clearance) is 0, so DRC does not test it") and has(scan("r1", swap(pro=pro(0.191, ("shorting_items", "silk_overlap"), 2))), 0, "0.191 mm", "lowered until DRC is quiet", "DRC ignores shorting_items", "2 DRC finding(s) are hidden")
         and "silk_overlap" not in scan("r1", {})[1] and "weak-rule" not in clean[1]),
        ("project scan: copper thickness written on the board is compared with the stackup (70 um fits, 35 um does not)",
         "copper-note" not in clean[1] and has(scan("cu", swap(pcb=good["m.kicad_pcb"][:-1] + '(gr_text "inner layers 35um" (at 1 1)))')), 0, "[copper-note]", "says 35 um") and has(scan("ns", swap(pcb=good["m.kicad_pcb"].replace(stack, ""))), 2, "[no-stackup]")),
        ("project scan: two boards must be chosen, a backup is not a board to review", has(scan("two", two), 2, "[which-board]", "2 boards could be meant") and has(scan("two", {}, "--board", "a/m.kicad_pcb"), 0, "REVIEWED a/m.kicad_pcb")
         and has(scan("two", {}, "--all-boards"), 0, "REVIEWED b/m.kicad_pcb") and has(scan("bak", {**good, **{f"old/{k}": v for k, v in good.items()}}), 0, "old/m.kicad_pcb: archive") and scan("two", {}, "--board", "a/x.kicad_pcb")[0] == 2),
        ("project scan: a netlist and a parts list from another day are noticed", has(scan("xml1", {**good, "net.xml": xml.replace("VAL", "22k")}), 1, "[value-differs] net.xml") and "net.xml:" not in scan("xml2", {**good, "net.xml": xml.replace("VAL", "10k")})[1]
         and has(scan("bom", {**good, "bom.csv": "Designator,Comment\nR101,10k\nU1,CHIP\nR9,1k\n"}), 0, "[table-differs] bom.csv", "R201", "R9")),
        ("project scan: unnumbered and doubled parts, a broken file, and a lock", has(scan("q", swap(sch=sch(sym("R?", "1k", "a1"), sym("U1", "A", "a2"), sym("U1", "B", "a3")), pcb=pcb(part("U1", "A")))), 1, "[unannotated]", "[duplicate-reference]")
         and "duplicate-reference" not in scan("units", swap(sch=sch(sym("U1", "A", "a2"), sym("U1", "A", "a3", unit=2)), pcb=pcb(part("U1", "A"))))[1]
         and has(scan("cut", swap(sch=top[: len(top) // 2])), 2, "[unreadable]") and has(scan("lck", {**good, "~m.kicad_pcb.lck": "{}"}), 0, "[open-in-kicad]")),
        ("project scan: a cut-off board file is unreadable, a sheet marked do-not-fit takes its parts with it, and a fully read folder with an unknown board is a gap",
         has(scan("cutb", swap(pcb=good["m.kicad_pcb"][:-9])), 2, "[unreadable] m.kicad_pcb") and has(scan("shd", swap(sch=top.replace('(uuid "s1")', '(dnp yes) (uuid "s1")'))), 0, "3 parts (1 not fitted)", "[dnp-differs]")
         and has(scan("only", {"x.kicad_sch": good["m.kicad_sch"]}), 2, "[no-board]") and "archived" in scan("arch", {f"old/{k}": v for k, v in good.items()})[1] and scan("nofolder/none", {})[0] == 2),
        ("project scan: two files of one name are told apart by content; a parts list of another board is left alone", "identical" in scan("two", {}, "--all-boards")[1] and "different content" in scan("diffn", {**good, "lib/m.kicad_sch": leaf})[1]
         and "table-differs" not in scan("bom2", {**good, "bom.csv": "Designator,Comment\nC1,1u\nC2,1u\nR101,10k\n"})[1] and "table-differs" not in scan("bom3", {**good, "log.csv": "Designator,Comment\nR101,10k\nU1,CHIP\n"})[1]),
        ("project scan: the frozen start of a revision is no stale export; a PDF and its text are one document; a partly read one is neither read nor open",
         "value-differs" not in scan("base1", {**good, "design/baseline.xml": xml.replace("VAL", "22k"), "design/history/old.xml": xml.replace("VAL", "33k")})[1] and "TO READ 4 of 4" in scan("pdf", {**good, "ds/a.pdf": "x", "ds/a.txt": "x"}, "--out", str(d / "pd.json"))[1] and partly_read()),
        ("project scan: 1 oz of copper in a note is 35 um: it contradicts a 70 um stackup, 2 oz does not", "says 1 oz" in scan("oz1", swap(pcb=good["m.kicad_pcb"][:-1] + '(gr_text "copper 1 oz" (at 1 1)))'))[1] and "copper-note" not in scan("oz2", swap(pcb=good["m.kicad_pcb"][:-1] + '(gr_text "copper 2 oz" (at 1 1)))'))[1]),
        ("project scan: a part that must not be fitted and stands in the parts list is a contradiction",
         has(scan("dnpl", {**swap(sch=top.replace('(dnp no) (uuid "u9")', '(dnp yes) (uuid "u9")'), pcb=pcb(part("R101", "10k"), part("R201", "10k"), part("U1", "CHIP", attr="smd dnp"))), "bom.csv": "Designator,Comment\nR101,10k\nR201,10k\nU1,CHIP\n"}), 1, "[dnp-listed] bom.csv", "U1")),
        ("project scan: a thin net class, a short reported as a warning, and a custom rule that lowers a distance are named",
         has(scan("soft", {**swap(pro=pro().replace('"clearance": 0.2', '"clearance": 0.05').replace('"rule_severities": {}', '"rule_severities": {"clearance": "warning"}', 1)), "m.kicad_dru": '(version 1)\n(rule "tight"\n  (constraint clearance (min 0.05mm)))\n(rule "fine"\n  (constraint clearance (min 0.5mm)))'}), 1, "net class Default keeps only 0.05 mm", "[rule-turned-down]", "custom rule 'tight' allows 0.05 mm on the whole board") and "'fine'" not in scan("soft", {})[1]),
        ("project scan: a schematic without a board is scanned with its ERC rules", has(scan("nob2", {"m.kicad_sch": top, "sub/ch.kicad_sch": leaf, "m.kicad_pro": pro().replace('"erc": {"rule_severities": {}', '"erc": {"rule_severities": {"pin_to_pin": "ignore"}')}), 0, "[no-board-yet]", "3 parts, 3 sheet use(s)", "ERC ignores pin_to_pin")),
        ("project scan: two revisions, a copper note on a sheet, and hidden ERC findings are named",
         has(scan("rev", swap(sch=top.replace("70um", "35um").replace('(paper "A4")', '(paper "A4") (title_block (rev "v1.2"))', 1), pcb=good["m.kicad_pcb"][:-1] + '(title_block (rev "1.1")))', pro=pro().replace('"erc_exclusions": []', '"erc_exclusions": ["x"]'))), 0, "[revision-differs]", "[copper-note] m.kicad_sch", "1 ERC finding(s) are hidden")
         and "revision-differs" not in scan("rev2", swap(sch=top.replace('(paper "A4")', '(paper "A4") (title_block (rev "v1.2"))', 1), pcb=good["m.kicad_pcb"][:-1] + '(title_block (rev "Rev 1.2")))'))[1]),
        ("project scan: two boards with connectors of one size may plug together", "main J1 and top J4 (2x10)" in scan("mate", {"main/main.kicad_sch": sch(sym("J1", "2x10", "a")), "main/main.kicad_pro": pro(), "main/main.kicad_pcb": pcb(part("J1", "2x10")), "top/top.kicad_sch": sch(sym("J4", "x", "b", fp="L:Header_2x10")), "top/top.kicad_pro": pro(), "top/top.kicad_pcb": pcb(part("J4", "x", "L:Header_2x10"))}, "--all-boards")[1]),
        ("project scan: numbers of a KiCad 6 project come from its root sheet", "R7" in json.dumps(json.loads((scan("v6", {"m.kicad_sch": v6, "sub/ch.kicad_sch": flat, "m.kicad_pro": pro(), "m.kicad_pcb": pcb(part("R7", "10k"))}, "--out", str(d / "v6.json")), (d / "v6.json").read_text(encoding="utf-8"))[1])["boards"][0]["part_list"])),
        ("one command: the strict copy turns lowered, ignored, and hidden rules back on and leaves the project alone; an untouched project needs none", strict("s1", pro(0.0, ("shorting_items", "silk_overlap"), 2)) == (0.2, "error", "ignore", 0, True) and strict("s2", pro()) is None),
        ("one command: a net class without clearance, a short turned down to a warning, and a silenced ERC rule are checked strictly too",
         soft_rules() == (0.09, "error", "error", 0)),
        ("one command: of the strict run only what the normal run did not report as an error is left, and it is an error",
         fresh() == [("clearance", "error")]),
        ("one command: what could have been checked and was not is never a pass", run("run_checks.py", folder("one", good))[0] in (1, 2) and "NOT DONE" in run("run_checks.py", folder("one", good))[1].splitlines()[-1]),
        ("one command: a folder is checked without a config, and what nobody checked is named", (lambda got: got[0] in (0, 1, 2) and "files" in got[1] and "NOT DONE    voltages, currents" in got[1] and "NOT DONE    pins against" in got[1] and "Traceback" not in got[2])(run("run_checks.py", folder("one", good)))
         and "a/m: files" in run("run_checks.py", str(d / "two"))[1] and "b/m: files" in run("run_checks.py", str(d / "two"))[1]),
        ("one command: a schematic without a board is checked as far as it goes", (lambda got: "NOT CHECKED layout: there is no board yet" in got[1] and "outline" not in got[1] and "Traceback" not in got[2])(run("run_checks.py", folder("nob", {k: v for k, v in good.items() if not k.endswith("_pcb")})))),
    ]


def test_one_command(d: Path) -> list[tuple[str, bool]]:
    """run_checks.py on a folder, with a stand-in for kicad-cli, so that this also runs where KiCad is not installed."""
    from types import SimpleNamespace
    import run_checks as rc

    def project(name: str, board: bool = True, **extra: str) -> Path:
        root = d / name
        (root / "sub").mkdir(parents=True)
        pro = {"board": {"design_settings": {"rules": {"min_hole_clearance": 0.0}, "rule_severities": {}, "drc_exclusions": []}}, "net_settings": {"classes": [{"name": "Default", "clearance": 0.2}]}, "erc": {"rule_severities": {"pin_to_pin": "ignore"}, "erc_exclusions": []}}
        files = {"m.kicad_pro": json.dumps(pro), "m.kicad_dru": "(version 1)", "sub/a.kicad_sch": '(kicad_sch (version 20250114) (uuid "leaf"))',
                 "m.kicad_sch": '(kicad_sch (version 20250114) (uuid "r") (sheet (at 1 1) (size 9 9) (uuid "s1") (property "Sheetname" "A" (at 0 0 0)) (property "Sheetfile" "sub/a.kicad_sch" (at 0 0 0))))',
                 **({"m.kicad_pcb": '(kicad_pcb (version 20241229) (general (thickness 1.6)) (layers (0 "F.Cu" signal) (2 "B.Cu" signal)))'} if board else {}), **extra}
        for f, text in files.items():
            (root / f).parent.mkdir(parents=True, exist_ok=True)
            (root / f).write_text(text, encoding="utf-8")
        return root

    def config(root: Path, silent: tuple = (), cli: str | None = "kicad-cli") -> tuple[dict, list[str]]:
        """auto_config with a kicad-cli that writes an empty report, except for the kinds in `silent`."""
        work = d / f"{root.name}-work{len(list(d.iterdir()))}"
        work.mkdir()
        calls: list[str] = []

        def fake(cmd, **kw):
            if cmd[0] != "kicad-cli":
                return subprocess.run(cmd, **kw)
            if cmd[1] == "version":
                return SimpleNamespace(returncode=0, stdout=b"9.0.0")
            out = Path(cmd[cmd.index("-o") + 1])
            calls.append(out.name)
            copies.update({p.relative_to(work / "strict").as_posix() for p in (work / "strict").rglob("*") if p.is_file()} if (work / "strict").is_dir() else ())
            if out.stem not in silent:
                out.write_text('{"violations": [], "unconnected_items": [], "sheets": []}' if out.suffix == ".json" else '<export><components><comp ref="H1"/></components></export>', encoding="utf-8")
            return SimpleNamespace(returncode=0)

        copies: set[str] = set()
        mine = SimpleNamespace(**{k: v for k, v in vars(rc).items() if not k.startswith("__")})
        scope = {**vars(rc), "find_kicad_cli": lambda: cli, "subprocess": SimpleNamespace(run=fake, TimeoutExpired=subprocess.TimeoutExpired)}
        cfg = type(mine.auto_config)(rc.auto_config.__code__, scope, "auto_config", rc.auto_config.__defaults__)(root, None, work)
        return {**cfg, "names": [c["name"] for c in cfg["checks"]], "copies": copies}, sorted(calls)

    whole, calls = config(project("whole", **{"design/board-graph.json": "{}", "design/ledger.json": "{}", "design/intent.json": "{}", "design/baseline.xml": "<x/>", "design/change-plan.json": "{}", "design/baseline.kicad_pcb": "(kicad_pcb)", "docs/datasheets/a.txt": "x"}))
    command = lambda cfg, name: " ".join(next(c["run"] for c in cfg["checks"] if c["name"] == name))
    bare, _ = config(project("bare"))
    lost, _ = config(d / "bare", ("drc", "strict-erc"))
    none, no_calls = config(d / "bare", cli=None)
    flat, flat_calls = config(project("flat", board=False))

    def hang(*a, **k):
        raise subprocess.TimeoutExpired("kicad-cli", 1)

    def one(text: str, code: int) -> dict:
        """run_one on a script that prints `text` and returns `code`."""
        scope = {**vars(rc), "subprocess": SimpleNamespace(run=lambda *a, **k: SimpleNamespace(returncode=code, stdout=text.encode(), stderr=b""), TimeoutExpired=subprocess.TimeoutExpired)}
        return type(rc.run_one)(rc.run_one.__code__, scope)({"name": "x", "run": ["ledger.py"]}, d, 5)

    return [
        ("one command, KiCad there: DRC, ERC, both strict runs, and every ledger of the project are on the list, and nothing is left undone",
         {"files", "drc", "erc", "drc with the switched-off rules on", "erc with the switched-off rules on", "copper changes", "wiring", "calculation", "pins", "intent", "changes"} <= set(whole["names"]) and whole["undone"] == []
         and calls == ["drc.json", "erc.json", "netlist.xml", "strict-drc.json", "strict-erc.json"]),
        ("one command, KiCad there: the ledger gets the graph and the datasheets, the change check its plan", "--texts" in command(whole, "pins") and "docs" in command(whole, "pins") and "--graph" in command(whole, "pins") and "--plan" in command(whole, "changes")),
        ("one command, KiCad there: the strict copy holds board, rules, and every sheet in its folder", {"m.kicad_pcb", "m.kicad_pro", "m.kicad_dru", "m.kicad_sch", "sub/a.kicad_sch"} <= whole["copies"]),
        ("one command, KiCad there: a missing graph and ledger are undone work", len(bare["undone"]) == 2 and "board-graph.json" in bare["undone"][0] and "ledger.json" in bare["undone"][1] and "calculation" not in bare["names"]),
        ("one command: a DRC or strict ERC without a report is undone work, not silence", any(t.startswith("DRC: kicad-cli wrote no report") for t in lost["undone"]) and any(t.startswith("ERC with the switched-off rules on") for t in lost["undone"]) and "drc" not in lost["names"] and "erc" in lost["names"]),
        ("one command: without kicad-cli ERC, DRC, and wiring are undone work", no_calls == [] and any("kicad-cli is not installed" in t for t in none["undone"]) and any("no netlist" in t for t in none["undone"])),
        ("one command: without a board the schematic gets its ERC and wiring, and DRC is not even tried", flat_calls == ["erc.json", "netlist.xml", "strict-erc.json"] and "erc" in flat["names"] and "wiring" in flat["names"] and "outline" not in flat["names"]),
        ("one command: a kicad-cli that never answers costs its own report and nothing else", "no answer within" in rc.kicad_job(["kicad-cli", "-o", "x/drc.json"], hang)[1] and rc.kicad_job(["kicad-cli", "-o", "x/drc.json"], lambda *a, **k: SimpleNamespace(returncode=3, stdout=b"", stderr=b"Failed to load"))== ("drc", "Failed to load")),
        ("one command: a crash with exit code 0 is an error, a failure without an error line shows its last line",
         one("Traceback (most recent call last):\nboom", 0)["state"] == "ERROR" and one("something\nlast words", 1)["findings"][-1]["text"] == "last words" and one("fine\nlast words", 0)["findings"] == [] and len(one("VIOLATION a\nlast", 1)["findings"]) == 1),
    ]


def test_half_boards(d: Path) -> list[tuple[str, bool]]:
    """Boards in the making, folders with several boards, files of a newer KiCad, and symbols without pin types."""
    import run_checks as rc
    from drc_audit import written_by_newer

    def pad(num: str, net: str, x: float = 0, fn: str = "", typ: str = "passive") -> str:
        return f'(pad "{num}" smd rect (at {x} 0) (size 0.6 0.6) (layers "F.Cu") (net "{net}")' + (f' (pinfunction "{fn}")' if fn else "") + f' (pintype "{typ}"))'

    def fp(ref: str, value: str, x: float, y: float, *pads: str, attr: str = "smd", extra: str = "") -> str:
        return f'(footprint "L:{ref[0]}" (layer "F.Cu") (at {x} {y}) (attr {attr}) (property "Reference" "{ref}" (at 0 0)) (property "Value" "{value}" (at 0 0)) {extra} {" ".join(pads)})'

    edge = '(gr_rect (start 0 0) (end 40 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))'

    def board(name: str, *items: str, outline: str = edge, version: int = 20241229) -> str:
        f = d / f"{name}.kicad_pcb"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f'(kicad_pcb (version {version}) (generator "pcbnew") (generator_version "9.0") (general (thickness 1.6)) (layers (0 "F.Cu" signal) (2 "B.Cu" signal)) ' + outline + "\n" + "\n".join(items) + "\n)", encoding="utf-8")
        return str(f)

    go = lambda script, *a: (lambda r: (r[0], r[1] + r[2]))(run(script, *a))
    wire = lambda net, x=1.0: f'(segment (start {x} 5) (end {x + 9} 5) (width 0.2) (layer "F.Cu") (net "{net}"))'
    chip = fp("U1", "MCU", 10, 10, pad("1", "+3V3", 0, "VDD", "power_in"), pad("2", "GND", 1, "VSS", "power_in"), pad("3", "/Main/SIG", 2, "PA0", "bidirectional"), extra='(property "Description" "a controller" (at 0 0)) (path "/abc") (sheetname "/Main/")')
    cap, res, off = fp("C1", "100n", 11, 11, pad("1", "+3V3"), pad("2", "GND", 1)), fp("R1", "10k", 20, 10, pad("1", "/Main/SIG"), pad("2", "GND", 1)), fp("R2", "1k", 90, 10, pad("1", "/Main/SIG"), pad("2", "+3V3", 1), attr="smd dnp")
    stage = lambda name, *items: go("pcb_audit.py", "progress", board(name, *items))
    bare, half, done = stage("bare", chip, cap, res), stage("half", chip, cap, res, wire("GND")), stage("done", chip, cap, res, wire("GND"), wire("+3V3"), wire("/Main/SIG"))
    parked = stage("parked", chip, off, fp("R3", "1k", 95, 10, pad("1", "GND")), fp("R4", "1k", 97, 10, pad("1", "GND")))

    made = d / "made.xml"
    lifted = go("pcb_audit.py", "netlist", board("lift", chip, cap, res, off), "--out", str(made))
    from netlist_rules import Netlist
    net = Netlist(str(made))

    ring = lambda r: f'(gr_arc (start {20 + r * 0.5:.3f} {15 - r * 0.866:.3f}) (mid {20 - r} 15) (end {20 + r * 0.5:.3f} {15 + r * 0.866:.3f}) (layer "Edge.Cuts"))'
    density = lambda name, outline: go("pcb_audit.py", "density", board(name, chip, cap, outline=outline))

    def decoupled(name: str, *pins: tuple) -> str:
        return go("pcb_audit.py", "decoupling", board(name, fp("U1", "X", 10, 10, *(pad(str(i), n, i, f, t) for i, (n, f, t) in enumerate(pins, 1))), cap, version=20260206 if name == "ten" else 20241229))[1]

    def crystal(mm: float, value: str = "12MHz", through: bool = False, ref: str = "Y1", far: str = "", bias: bool = False) -> str:
        pins = [pad("1", "+3V3", 0, "VDD", "power_in"), pad("2", "GND", 1, "VSS", "power_in"), pad("3", "XI", 2, "OSC_IN"), pad("4", "XO", 3, "OSC_OUT")]
        far = far or ("XOR" if through else "XO")
        items = [fp("U1", "MCU", 10, 10, *pins), cap, fp(ref, value, 13 + mm, 10, pad("1", "XI"), pad("2", far, 1))] + ([fp("R9", "330", 13, 12, pad("1", "XO"), pad("2", "XOR", 1))] if through else [])
        items += [fp("R8", "1M", 15 + mm, 14, pad("1", "XI"), pad("2", "+3V3", 1)), fp("U2", "LDO", 16 + mm, 12, pad("1", "+3V3", 0, "VIN", "power_in"), pad("2", "GND", 1, "GND", "power_in"))] if bias else []
        said = go("pcb_audit.py", "decoupling", board(f"xt{mm}{through}{value}{ref}{far}{bias}", *items))[1]
        return next((ln.split()[0] for ln in said.splitlines() if "the crystal is" in ln), "")

    def drc(name: str, *items: str) -> str:
        rows = [{"type": "clearance", "severity": "error", "description": "Clearance violation", "items": [{"description": a}, {"description": b}]} for a, b in (x.split(" ~ ") for x in items)]
        (d / f"{name}.json").write_text(json.dumps({"violations": rows, "unconnected_items": [], "schematic_parity": []}), encoding="utf-8")
        return go("drc_audit.py", "drc", str(d / f"{name}.json"))[1]

    def xml(name: str, parts: dict[str, str], nets: dict[str, str]) -> str:
        body = "".join(f'<comp ref="{r}"><value>{v}</value></comp>' for r, v in parts.items())
        rows = "".join(f'<net name="{n}">' + "".join('<node ref="{}" pin="{}" pinfunction="{}" pintype="{}"/>'.format(*t.split(".")[0:1], *(t.split(".")[1].split("/") + ["", ""])[:3]) for t in pins.split()) + "</net>" for n, pins in nets.items())
        (d / f"{name}.xml").write_text(f"<export><components>{body}</components><nets>{rows}</nets></export>", encoding="utf-8")
        return str(d / f"{name}.xml")

    rules = lambda *a: go("netlist_rules.py", *a)[1]
    count = iter(range(999))

    def polar(high: str, low: str, body: str = "CP_Elec", value: str = "100u", pins: tuple[str, str] = ("", "")) -> str:
        f = xml(f"pol{next(count)}", {"U1": "X", "C1": value}, {high: f"C1.1/{pins[0]}/passive", low: f"C1.2/{pins[1]}/passive"})
        text = Path(f).read_text(encoding="utf-8").replace(f"<value>{value}</value>", f"<value>{value}</value><footprint>Capacitor_SMD:{body}</footprint>" if ":" not in body else f"<value>{value}</value><footprint>{body}</footprint>")
        Path(f).write_text(text, encoding="utf-8")
        return next((ln.split()[0] for ln in rules(f).splitlines() if "cap-reversed" in ln), "")

    def spi(on_miso: str, on_mosi: str, a: str = "SPI_MISO", b: str = "SPI_MOSI", more: str = "") -> str:
        other = "" if a.startswith("SPI") else "MISO", "" if a.startswith("SPI") else "MOSI"
        said = rules(xml(f"spi{next(count)}", {"U1": "RADIO", "U2": "ADC"}, {a: f"U1.1/{other[0]} U2.1/{on_miso}", b: f"U1.2/{other[1]} U2.2/{on_mosi}", "CS": "U1.3/X U2.3/CS", "CK": "U1.9/Z U2.9/SCLK", "M": f"U1.4/Y {more}"}))
        return next((ln.split()[0] for ln in said.splitlines() if "spi-crossed" in ln), "")

    def polar_rails(high: str, low: str) -> bool:
        (d / "pr.json").write_text(json.dumps({"[+]5V": [4.9, 5.1], "[+]12V": [11, 13], "ZERO": [0, 0], "AC_OUT": [-5, 5], "BELOW": [-5.2, 0], "-5V": [-5.2, -4.8], "VDD_CORE": [0.75, 0.85], "[+]3V3": [0, 3.6]}), encoding="utf-8")
        f = xml(f"pol{next(count)}", {"U1": "X", "C1": "100u electrolytic"}, {high: "C1.1/+/passive", low: "C1.2/-/passive"})
        return "VIOLATION [cap-reversed]" in rules(f, "--rails", str(d / "pr.json"))

    clocked = lambda nets: {**nets, "CK": " ".join(f"{r}.99/SCK" for r in sorted({t.split(".")[0] for row in nets.values() for t in row.split() if re.search(r"/(nS)?CS", t)})) + " U1.98/X"}
    spi_of = lambda parts, nets: rules(xml(f"spo{next(count)}", parts, clocked(nets)))
    spi_ports = lambda chip, miso, mosi: rules(xml(f"spp{next(count)}", {"U1": chip, "J1": "H"}, {"SPI_MISO": f"U1.1/{miso} J1.1", "SPI_MOSI": f"U1.2/{mosi} J1.2"}))
    flash = lambda p0, p1: rules(xml(f"fl{next(count)}", {"U1": "MCU", "U2": "W25Q"}, {**{f"QSPI_IO{p}": f"U1.{k}/Q{k} U2.{k}/{fn}" for k, (p, fn) in enumerate(((p0, "DI(IO0)"), (p1, "DO(IO1)"), ("2", "IO2"), ("3", "IO3")), 1)}, "CS": "U1.9/X U2.9/CS", "CK": "U1.8/Y U2.8/CLK"}))
    boot = lambda name, other: rules(xml(name, {"U1": "DRV", "C1": "1u"}, {"B": "U1.1/BOOT0/passive C1.1", "G": "C1.2 U1.3/GND/power_in", "W": f"U1.2/SW/output U1.4/{other}/passive"}))
    passive = {f"N{k}": f"U1.{k}/P{k}/passive U2.{k}/Q{k}/{'passive' if k > 1 else 'power_in'}" for k in range(1, 9)}
    strap = rules(xml("strap", {"U1": "SENSOR", "U2": "REG"}, {"GND": "U1.1/SDA/bidirectional U1.2/GND/power_in U2.1/GND/power_in", "+3V3": "U1.3/SCL/input U1.4/VDD/power_in U2.2/OUT/power_out"}))
    main_x = xml("mainb", {"J1": "HDR", "U1": "REG"}, {"GND": "J1.1 U1.1/GND/power_in", "+5V": "J1.2 U1.2/OUT/power_out", "A": "J1.3", "B": "J1.4"})
    plug = lambda name, *nets: rules(main_x, "--mate", xml(name, {"J9": "HDR", "U3": "X"}, {n: f"J9.{k}" + (" U3.1/GND/power_in" if n == "GND" else "") for k, n in enumerate(nets, 1)}), "J1:J9")

    def folder(name: str, boards: dict[str, str]) -> str:
        for stem, text in boards.items():
            board(f"{name}/{stem}/{stem}", text)
            (d / name / stem / f"{stem}.kicad_pro").write_text("{}", encoding="utf-8")
        return str(d / name)

    plug_part = lambda ref, *nets: fp(ref, "HDR", 10, 10, *(pad(str(k), n, k) for k, n in enumerate(nets, 1)))
    pair = go("run_checks.py", folder("pair", {"low": plug_part("J1", "GND", "+5V", "M1_PWM", "M1_DIR") + cap, "top": plug_part("J4", "GND", "+5V", "M1_PWM", "M1_DIR") + cap}), "--out", str(d / "pair-report"))
    many = go("run_checks.py", folder("many", {f"b{k}": cap for k in range(9)}))

    def scan_values(board_value: str, variables: dict, own: str = "") -> str:
        root = d / f"vars{len(list(d.iterdir()))}"
        root.mkdir()
        (root / "m.kicad_sch").write_text('(kicad_sch (version 20250114) (uuid "r") (symbol (lib_id "L:R") (unit 1) (dnp no) (uuid "u") (property "Reference" "R1" (at 0 0 0)) (property "Value" "${RA}" (at 0 0 0)) (property "Footprint" "L:R" (at 0 0 0))' + own + "))", encoding="utf-8")
        (root / "m.kicad_pro").write_text(json.dumps({"text_variables": variables}), encoding="utf-8")
        board(f"{root.name}/m", fp("R1", board_value, 10, 10, pad("1", "A")))
        return go("project_scan.py", str(root))[1]

    def scan_units() -> str:
        root = d / "units"
        root.mkdir()
        one = lambda uid, unit, here: f'(symbol (lib_id "L:A") (unit 1) (dnp no) (uuid "{uid}") (property "Reference" "U1" (at 0 0 0)) (property "Value" "A" (at 0 0 0)) (property "Footprint" "L:A" (at 0 0 0)) (instances (project "m" (path "/r" (reference "U1") (unit {here})))))'
        (root / "m.kicad_sch").write_text('(kicad_sch (version 20250114) (uuid "r") ' + one("a", 1, 1) + one("b", 1, 2) + ")", encoding="utf-8")
        (root / "m.kicad_pro").write_text("{}", encoding="utf-8")
        board("units/m", fp("U1", "A", 10, 10, pad("1", "A")))
        return go("project_scan.py", str(root))[1]

    def severities(erc: str) -> tuple[bool, str]:
        root = d / f"sev{len(list(d.iterdir()))}"
        root.mkdir()
        pro = root / "m.kicad_pro"
        pro.write_text(json.dumps({"erc": {"rule_severities": {"pin_to_pin": erc}}}), encoding="utf-8")
        board(f"{root.name}/m", cap)
        return "rule-turned-down" in go("project_scan.py", str(root))[1], rc.strict_project(pro)[0]["erc"]["rule_severities"]["pin_to_pin"]

    from netlist_rules import part_kind, plain_name, plain_names, plain_value
    kind = lambda ref, value, body, n=2, about="", *names: part_kind(ref, value, body, about, list(names) or [""] * n)
    odd_names = {"IC2": ("ATMEGA328P", "TQFP32", 32, "U"), "GL850G1": ("GL850G", "x:SSOP28_GL850G", 28, "U"), "N1": ("AS3956", "AS3956_CSP", 10, "U"), "FET1": ("IRLML6402", "SOT23", 3, "Q"), "T3": ("BSS138", "SC70-3", 3, "Q"), "T9": ("MIX_BALUN", "B0310", 4, ""),
                 "I2C": ("", "JST-4-PTH", 4, "J"), "LAN_CON1": ("RJP-003", "RJP-003TC1", 11, "J"), "RA1": ("15k", "R_0603", 2, "R"), "CX1": ("12p", "0201_C", 2, "C"), "TVS": ("P6SMB16CA", "SMB", 2, "D"), "LED4": ("green", "LED_0603", 2, "D"), "LA3": ("SK6805", "LED_SK6805", 4, ""),
                 "XF1": ("Fuse_Holder", "Keystone", 2, "F"), "RT1": ("10k", "C_Disc_D3.8mm", 2, ""), "TH2": ("NTC", "R_0805", 2, ""), "BUT1": ("tact switch", "IT1185", 2, ""), "U7": ("LED", "LED_0603", 2, "U"), "DCDC1": ("F0505S", "SIP-7", 6, "U")}
    eagle = xml("eagle", {"IC1": "REG", "C1": "1u"}, {"EN": "IC1.1/EN/input C1.1", "GND": "C1.2 IC1.2/GND/power_in"})
    clock = {"U1": "MCU", "U2": "ADC", "J1": "HDR"}, {"CK": "U1.1/SCLK/output U2.1/SCLK/input", "DT": "U1.2/SDATA/output U2.2/SDATA/input"}
    gate = lambda name, far: rules(xml(name, {"U1": "DRV", "C1": "1u"}, {"B": "U1.1/BST_A/power_in C1.1", "MA": "U1.2/SH_A/input" + (" C1.2" if far == "A" else ""), "MB": "U1.3/SH_B/input" + (" C1.2" if far == "B" else "")}))
    protector = xml("prot", {"U1": "LTC", "R1": "1k"}, {"VIN": "U1.1/VIN/power_in R1.1", "GND": "U1.2/GND/power_in"})
    Path(protector).write_text(Path(protector).read_text(encoding="utf-8").replace('<comp ref="U1"><value>LTC</value>', '<comp ref="U1"><value>LTC</value><libsource description="Surge stopper"/>'), encoding="utf-8")
    pads4 = lambda *n: fp("J1", "X", 10, 10, *(pad(str(k), x, k) for k, x in enumerate(n, 1)))
    joined = lambda name, *n: go("pcb_audit.py", "parity", board(name, pads4(*n)), xml(name, {"J1": "X"}, {"A": "J1.1 J1.2", "B": "J1.3", "unconnected-(J1-Pad4)": "J1.4"}))
    (d / "names.json").write_text(json.dumps({"violations": [], "unconnected_items": [], "schematic_parity": [{"type": "net_conflict", "severity": "warning", "description": "Pad net (/A) doesn't match net given by schematic (A).", "items": []}]}), encoding="utf-8")
    named = lambda *a: go("drc_audit.py", "drc", str(d / "names.json"), *a)
    five = d / "five.kicad_pcb"
    five.write_text("""(kicad_pcb (version 20171130) (host pcbnew 5.1) (layers (0 F.Cu signal) (31 B.Cu signal)) (net 0 "") (net 1 GND) (net 2 /VCC)
  (module Package_SO:SOIC-8 (layer F.Cu) (at 20 10) (fp_text reference U1 (at 0 0) (layer F.SilkS)) (fp_text value REG (at 0 0) (layer F.Fab)) (pad 1 smd rect (at 0 0) (size 1 1) (layers F.Cu) (net 2 /VCC)) (pad 2 smd rect (at 2 0) (size 1 1) (layers F.Cu) (net 1 GND)))
  (gr_arc (start 20 10) (end 20 0) (angle 90) (layer Edge.Cuts) (width 0.1)) (gr_line (start 30 10) (end 20 10) (layer Edge.Cuts) (width 0.1)) (gr_line (start 20 10) (end 20 0) (layer Edge.Cuts) (width 0.1)))""", encoding="utf-8")
    from pcb_audit import load_board
    old = load_board(five)
    island = lambda ground: fp("U1", "PD", 10, 10, pad("1", "POE+", 0, "VDD", "power_in"), pad("2", ground, 1, "VSS", "power_in"))
    far_cap = fp("C1", "100n", 11, 11, pad("1", "POE+"), pad("2", "POE-", 1))
    pd = {"U1": "PD", "J1": "RJ45"}
    valves = lambda load: ({"Q1": "AO", "Q2": "AO", "Q3": "AO", "Q4": "AO", "J1": "X", "J2": "X", "J3": "X", "BZ1": "Buzzer", "J4": "X", "R9": "1k"}, {**{f"D{k}": f"Q{k}.3/D J{k}.1" for k in (1, 2, 3)}, "D4": "Q4.3/D " + load, **{f"G{k}": f"Q{k}.1/G" for k in range(1, 5)}, "GND": "Q1.2/S Q2.2/S Q3.2/S Q4.2/S"})
    i2c = lambda name, far, more="", **nets: rules(xml(name, {"U1": "MCU", "U2": "EE", "R1": "R_2k_0402", "R2": "R_0R_0402", "R3": "4.7k", "U3": "GATE"}, {"+3V3": "U1.9/VDD/power_in U3.9/VCC/power_in" + (" R1.1" if far == "+3V3" else ""), "SCL": "U1.1/SCL/bidirectional R2.1", "LINE": "R2.2 U2.1/SCL/input R1.2", "X": "U3.1/Y/output" + (" R1.1" if far == "X" else ""), "Y": "U3.2/A/input" + (" R1.1" if far == "Y" else "")}))
    usb = lambda name, what, far="/D+": rules(xml(name, {"U1": what, "J1": "X"}, {"USB_D-": "U1.1/D+/bidirectional J1.1", "USB_D+": "U1.2/D-/bidirectional J1.2", "MCU_D-": "U1.3/2D+/bidirectional", "MCU_D+": "U1.4/2D-/bidirectional"}))
    duals = lambda name, twist: xml(name, {**{f"Q{k}": "2PNP" for k in range(1, 5)}, **{f"R{k}": "1k" for k in range(1, 5)}, **{f"R{k}": "47k" for k in range(5, 9)}}, {**{f"A{k}": f"Q{k}.{2 if k < 4 or not twist else 5}/{'B1' if k < 4 or not twist else 'B2'} R{k}.1" for k in range(1, 5)}, **{f"B{k}": f"Q{k}.{5 if k < 4 or not twist else 2}/{'B2' if k < 4 or not twist else 'B1'} R{k + 4}.1" for k in range(1, 5)}})
    amp = lambda net, more: rules(xml("amp" + str(len(net)), {"U1": "TL074", "U2": "X"}, {net: "U1.11/V-/power_in " + more, "+12V": "U1.4/V+/power_in"}))
    snub = rules(xml("snub", {"U1": "BUCK", "C1": "1u", "R1": "3R3"}, {"B": "U1.1/BOOT/input C1.1", "M": "C1.2 R1.1", "P": "R1.2 U1.2/PHASE/bidirectional", "S": "U1.3/SW/output U1.4/SW/output"}))
    spread = lambda pins: go("pcb_audit.py", "decoupling", board(f"far{pins}", fp("U1", "X", 2, 10, pad("1", "+3V3", 0, "VDD", "power_in"), *(pad(str(k), f"N{k}", 0, "IO", "input") for k in range(2, pins + 1))), cap))
    other_use = rules(xml("use", {**{f"Q{k}": "AO" for k in range(1, 5)}, **{f"R{k}": "10k" for k in range(1, 4)}, **{f"D{k}": "SS34" for k in range(1, 4)}, "R4": "1k", "R5": "2k", "R6": "5k", "C4": "1u"}, {**{f"N{k}": f"Q{k}.1/G R{k}.1" for k in range(1, 4)}, **{f"M{k}": f"Q{k}.3/D D{k}.2/A" for k in range(1, 4)}, "N4": "Q4.1/G C4.1", "M4": "Q4.3/D R4.1 R5.1", "S4": "Q4.2/S R6.1", "GND": "Q1.2/S Q2.2/S Q3.2/S R1.2 R2.2 R3.2"}))
    fet = lambda name, what, **at: rules(xml(name, {"Q1": what, "J1": "X", "U1": "REG"}, {at["S"]: "Q1.2/S J1.1", at["D"]: "Q1.3/D J1.2", "G": "Q1.1/G U1.1/OUT/output"}))
    shifter = lambda name, low, high: rules(xml(name, {"Q1": "BSS138", "R1": "10k", "R2": "10k", "U1": "A", "U2": "B"}, {"+3V3": "Q1.1/G R1.1 U1.9/VDD/power_in", "+5V": "R2.1 U2.9/VDD/power_in", "LO": f"R1.2 Q1.2/{low} U1.1", "HI": f"R2.2 Q1.3/{high} U2.1"}))
    gate_of = lambda name, more: rules(xml(name, {"Q1": "2N7002", "Q2": "2N7002", "Q3": "2N7002", "D1": "BZT52C18", "R1": "10k", "U1": "MCU", "J1": "X"}, {"G": "Q1.1/G " + more, "GND": "Q1.2/S Q2.2/S R1.2 D1.2/A Q3.2/S", "L": "Q1.3/D J1.9", "IN": "Q2.1/G U1.2/Y/output"}))
    path = lambda name, a, b: rules(xml(name, {"J1": "USB", "U1": "MCU", "R1": "22", "R2": "22"}, {"N1": "J1.1/D+/bidirectional R1.1", "N2": "J1.2/D-/bidirectional R2.1", "N3": f"R1.2 U1.1/{a}/bidirectional", "N4": f"R2.2 U1.2/{b}/bidirectional"}))
    plugged = lambda name, more: rules(xml(name, {"Q1": "AO3407", "J1": "USB", "R1": "100k", "U1": "REG"}, {"VBUS": "J1.1/VBUS/power_in Q1.1/G" + more, "GND": "R1.2 U1.2/GND/power_in", "VBAT": "Q1.3/D J1.3", "SYS": "Q1.2/S U1.1/VIN/power_in"}))
    def sketched() -> dict:
        parts = {"J1": "PWR", "Q1": "AO3401A", "R1": "100k", "U1": "LM62440", "L1": "4u7", "C1": "10u", "U2": "MCU", "Y1": "12MHz Osc60", "J2": "X", "C2": "1u", "J3": "X", "C3": "1u", "U3": "CODEC", "U4": "AMP", "FB1": "600R"}
        nets = {"VBAT": "J1.1 Q1.3/D", "VSYS": "Q1.2/S U1.2/VIN1/power_in C1.1 FB1.1", "G": "Q1.1/G R1.1", "GND": "J1.2 R1.2 C1.2 U1.3/GND/power_in U2.9/VSS/power_in C3.2", "VCCI": "U1.1/VCC/power_in", "SW": "U1.4/SW/output L1.1", "+3V3": "L1.2 U2.1/VDD/power_in FB1.2 Y1.4/VDD/power_in",
                "XIN": "Y1.3/OUT U2.2/XIN/input", "PLUG": "J2.1 U2.3/IN/input", "AUD": "C2.1 U4.1/IN/input", "AUDS": "C2.2 J3.1", "EN": "U2.4/EN/input C3.1", "DUMB": "U3.1/A1/input U3.2/A2/input", **{f"D{k}": f"U3.{k}/A{k}/input J3.{k}" for k in range(3, 14)}}
        src, out = xml("sketch", parts, nets), d / "sketch.json"
        go("board_graph.py", "draft", src, "--out", str(out))
        spec = json.loads(out.read_text(encoding="utf-8"))
        spec["ambient_c"] = [0, 40]
        out.write_text(json.dumps(spec), encoding="utf-8")
        return {"blocks": {b["name"]: b for b in spec["blocks"]}, "count": len(spec["blocks"]), "check": go("board_graph.py", "check", str(out), src)[1]}

    sketch = sketched()
    twins_of = lambda name, one, two: rules(xml(name, {"Q1": "AO3401A", "Q2": "AO3401A", "R1": "100k", "U1": "X", "J1": "A"}, {"G": "Q1.1/G Q2.1/G R1.1 U1.1/OUT/open_collector", "BAT": f"Q1.2/{one} J1.1", "MID": f"Q1.3/{two} Q2.2/S R1.2", "SYS": "Q2.3/D J1.2"}))

    def analog(low: float) -> str:
        src = xml("analog", {"U1": "MCU", "J1": "X"}, {"VA": "U1.1/VDDA/power_in J1.1", "VD": "U1.2/VDD/power_in J1.2", "GND": "U1.3/VSS/power_in J1.3"})
        (d / "analog.json").write_text(json.dumps({"schema_version": 1, "ambient_c": 25, "supplies": {"VA": {"v_range": [low, 3.3]}, "VD": {"v_range": [3.2, 3.4]}}, "nets": {"VA": {"v_range": [low, 3.3]}, "VD": {"v_range": [3.2, 3.4]}}, "blocks": [{"name": "load", "type": "load", "stage": "schematic", "in": "VD", "parts": ["U1"], "current_a": 0.1, "source": "x"}]}), encoding="utf-8")
        return go("board_graph.py", "check", str(d / "analog.json"), src)[1]

    shield = board("prot", fp("U1", "LTC", 10, 10, pad("1", "VIN", 0, "VIN", "power_in"), pad("2", "GND", 1, "GND", "power_in")), cap)
    ten = lambda *pins: plain_names([tuple(p.split("=")) for p in pins])

    def both_ways(script: str, nets: dict[str, str], parts: dict[str, str], *a: str) -> bool:
        """The same answer for pin names written by KiCad 9 and by KiCad 10 (VCP_12 on pin 12)."""
        new = {n: " ".join(re.sub(r"\.(\w+)/([^/ ]+)", r".\1/\2_\1", t) for t in pins.split()) for n, pins in nets.items()}
        (_, old_text), (_, new_text) = (go(script, *a, xml(f"k{k}", parts, n)) for k, n in (("9", nets), ("10", new)))
        return old_text.replace("k9.xml", "") == new_text.replace("k10.xml", "") and "VIOLATION" in old_text

    newer = lambda text, have: (d / "v.kicad_pcb").write_text(text, encoding="utf-8") and written_by_newer(d / "v.kicad_pcb", have)
    many_lines = [{"level": "error", "text": f"[ERROR] clearance: {k}"} for k in range(7)] + [{"level": "error", "text": "[ERROR] shorting_items: x"}, {"level": "warning", "text": "REVIEW [loop] a"}]
    short_list = rc.condense(many_lines)
    nameless = (re.sub(r' \(pin(function|type) "[^"]*"\)', "", chip), cap)

    def lent(kind: str) -> str:
        """A board without pin names beside a schematic that has them: in a sub-sheet of KiCad 9, or in the cache library of KiCad 5."""
        pcb = Path(board(f"lent-{kind}/b", *nameless))
        if kind == "new":
            pcb.with_suffix(".kicad_sch").write_text('(kicad_sch (version 20250114) (sheet (property "Sheetname" "s") (property "Sheetfile" "s.kicad_sch")))', encoding="utf-8")
            (pcb.parent / "s.kicad_sch").write_text('(kicad_sch (version 20250114) (lib_symbols (symbol "L:M" (property "Description" "m") (symbol "M_1_1" (pin power_in line (name "VDD") (number "1")) (pin passive line (name "~") (number "2")))))'
                                                    ' (symbol (lib_id "L:M") (uuid "abc") (property "Reference" "U7")))', encoding="utf-8")
        else:
            pcb.with_suffix(".sch").write_text("EESchema Schematic File Version 4\n$Comp\nL L:M U1\nU 1 1 5A\n$EndComp\n", encoding="utf-8")
            (pcb.parent / "b-cache.lib").write_text("DEF L_M U 0 40 Y Y 1 F N\nDRAW\nX VDD 1 0 0 100 R 50 50 1 1 W\nX PA0 2 0 0 100 R 50 50 1 1 B\nENDDRAW\nENDDEF\n", encoding="utf-8")
        go("pcb_audit.py", "netlist", str(pcb), "--out", str(d / f"lent-{kind}.xml"))
        return str(d / f"lent-{kind}.xml")

    def sketch_bead() -> bool:
        net = xml("bead", {"U1": "AP2204", "FB1": "600R", "U2": "MCU", "J1": "IN"}, {"VBUS": "J1.1 U1.1/VIN/power_in", "+3V3": "U1.3/VOUT/power_out FB1.1 U2.1/VDD/power_in", "+3V3A": "FB1.2 U2.2/VDDA/power_in", "GND": "J1.2 U1.2/GND/power_in U2.3/VSS/power_in"})
        Path(net).write_text(Path(net).read_text(encoding="utf-8").replace("<value>AP2204</value>", '<value>AP2204</value><libsource lib="R" part="AP2204" description="linear regulator"/>'), encoding="utf-8")
        go("board_graph.py", "draft", net, "--out", str(d / "bead.json"))
        return [b["type"] for b in json.loads((d / "bead.json").read_text(encoding="utf-8"))["blocks"]].count("series") == 1

    def marks() -> bool:
        from project_scan import read_mark
        seen = []
        for head, value in (('(rev "1")', "10k"), ('(rev "2") (date "x")', "10k"), ('(rev "2")', "12k"), ('(rev "1") (comment 1 "2 oz copper")', "10k"), ('(rev "1") (comment 1 "1 oz copper")', "10k")):
            (d / "rev.kicad_sch").write_text(f'(kicad_sch (title_block {head}) (symbol (value "{value}")))', encoding="utf-8")
            seen.append(read_mark(d / "rev.kicad_sch"))
        return seen[0] == seen[1] and len(set(seen)) == 4

    def lent_right() -> bool:
        """U1 is a controller on one sheet; another sheet, drawn once and used twice, has the template reference U1 and a symbol without identity."""
        pcb = Path(board("lent-two/b", *nameless))
        mcu, amp = ('(symbol "L:%s" (symbol "x_1_1" (pin power_in line (name "%s") (number "1")) (pin passive line (name "%s") (number "2"))))' % v for v in (("M", "VDD", "PA0"), ("A", "OUTA", "INA")))
        pcb.with_suffix(".kicad_sch").write_text(f'(kicad_sch (version 20250114) (lib_symbols {mcu}) (symbol (lib_id "L:M") (property "Reference" "U1")) (sheet (property "Sheetname" "s") (property "Sheetfile" "s.kicad_sch")))', encoding="utf-8")
        (pcb.parent / "s.kicad_sch").write_text(f'(kicad_sch (version 20250114) (lib_symbols {amp}) (symbol (lib_id "L:A") (property "Reference" "U1") (instances (project "b" (path "/a" (reference "U101")) (path "/b" (reference "U201"))))) (symbol (lib_id "L:A") (property "Reference" "U?")))', encoding="utf-8")
        text = pcb.read_text(encoding="utf-8")
        pcb.write_text(text.replace('(path "/abc")', ""), encoding="utf-8")
        go("pcb_audit.py", "netlist", str(pcb), "--out", str(d / "lent-two.xml"))
        return Netlist(str(d / "lent-two.xml")).pins["U1"]["1"][1] == "VDD"

    def plan_holes() -> bool:
        plan = lambda name, **what: (d / f"{name}.json").write_text(json.dumps({"changes": [{"id": "1", "why": "t", **what}]}), encoding="utf-8") and str(d / f"{name}.json")
        old, new = board("ph1", chip, cap, res, wire("+3V3"), wire("/Main/SIG", 12)), board("ph2", chip, cap, res, wire("+3V3"), wire("/Main/SIG", 13))
        same = go("pcb_audit.py", "layout-diff", old, old, "--plan", plan("ph-a", layout=["C1"]))
        other, own = go("pcb_audit.py", "layout-diff", old, new, "--plan", plan("ph-b", pins=["U1.1"])), go("pcb_audit.py", "layout-diff", old, new, "--plan", plan("ph-c", pins=["U1.3"]))
        return same[0] == 1 and "of C1 did not happen" in same[1] and other[0] == 1 and "unplanned" in other[1] and own[0] == 0

    def sketch_bridge() -> bool:
        nets = {"VBAT": "U6.1 D1.1/K U1.1/VM/passive " + " ".join(f"Q{k}.3/D" for k in (1, 3, 5, 7)), "GND": "U6.2 D1.2/A U1.2/GND/passive Q8.2/S " + " ".join(f"R{k}.2" for k in (1, 2, 3)), "LX": "Q7.2/S Q8.3/D L1.1", "VO": "L1.2 U1.9"}
        for k, (h, low) in enumerate(((1, 2), (3, 4), (5, 6)), 1):
            nets |= {f"PH{k}": f"Q{h}.2/S Q{low}.3/D U6.{k + 2}", f"SH{k}": f"Q{low}.2/S R{k}.1", f"GH{k}": f"Q{h}.1/G U1.{k + 2}", f"GL{k}": f"Q{low}.1/G U1.{k + 5}"}
        net = Path(xml("bridge", {**{f"Q{k}": "CSD18540Q5B" for k in range(1, 9)}, **{f"R{k}": "50m" for k in (1, 2, 3)}, "U1": "DRV8323", "U6": "XT30PW", "D1": "SMBJ26A", "L1": "33u"}, nets))
        net.write_text(net.read_text(encoding="utf-8").replace("<value>XT30PW</value>", "<value>XT30PW</value><footprint>C:AMASS_XT30PW-M_1x02</footprint>"), encoding="utf-8")
        go("board_graph.py", "draft", str(net), "--out", str(d / "bridge.json"))
        got = json.loads((d / "bridge.json").read_text(encoding="utf-8"))
        three = [b for b in got["blocks"] if "bridge" in b["type"]]
        return len(three) == 1 and three[0]["high_fets"] == ["Q1", "Q3", "Q5"] and three[0]["low_fets"] == ["Q2", "Q4", "Q6"] and "U1" in next(b for b in got["blocks"] if b["type"] == "clamp")["protects"] and got["supplies"]["VBAT"]["connector"] == "U6"

    buck_parts = {"U1": "LMR16006", "L1": "33u", "D3": "PMEG6010", "C1": "10u", "C2": "22u", "C3": "100n", "R1": "100k", "R2": "17.8k", "J1": "IN"}
    buck_nets = {"VIN": "J1.1 U1.1/VIN/power_in C1.1", "SW": "U1.2/SW/output L1.1 D3.1/K C3.1", "CB": "U1.3/CB/passive C3.2", "+5V": "L1.2 C2.1 R1.1", "FB": "R1.2 R2.1 U1.4/FB/input", "GND": "J1.2 U1.5/GND/power_in D3.2/A C1.2 C2.2 R2.2"}
    buck_ic = {"vin_min": 4, "vin_max": 60, "iout_max": 0.6, "ilim_min": 1.2, "fsw_khz": 700, "rds_hs_mohm": 900, "tj_max": 150, "rth_ja": 50, "vref": 0.765, "t_ss_ms": 2}

    def graph_of(name: str, parts: dict, nets: dict, spec: dict, about: dict[str, str] | None = None) -> str:
        net = Path(xml(name, parts, nets))
        text = net.read_text(encoding="utf-8")
        for r, words in (about or {}).items():
            text = text.replace(f'<comp ref="{r}"><value>{parts[r]}</value>', f'<comp ref="{r}"><value>{parts[r]}</value><libsource lib="D" part="{r[0]}" description="{words}"/>')
        net.write_text(text, encoding="utf-8")
        (d / f"{name}.json").write_text(json.dumps({"schema_version": 1, "ambient_c": [0, 40], "nodes": {}, **spec}), encoding="utf-8")
        return go("board_graph.py", "check", str(d / f"{name}.json"), str(net))[1]

    def diode_buck() -> bool:
        say = lambda name, free, **ic: graph_of(name, buck_parts, buck_nets, {"supplies": {"VIN": {"connector": "J1", "v_range": [9, 25]}}, "nets": {"VIN": {"v_range": [9, 25]}, "+5V": {"v_range": [4.9, 5.2]}},
            "nodes": {"U1": {"source": "x", "limits": {**buck_ic, **ic}}, "L1": {"source": "x", "limits": {"isat_a": 2.5, "irms_a": 1.8, "dcr_mohm": 170}}, "D3": {"source": "x", "limits": free}},
            "blocks": [{"name": "buck", "type": "buck", "stage": "schematic", "ic": "U1", "in": "VIN", "out": "+5V"}, {"name": "load", "type": "load", "stage": "schematic", "in": "+5V", "parts": ["R1"], "current_a": 0.5, "source": "x"}]})
        good, weak, blank = say("dbuck1", {"vf_v": 0.6, "i_max_a": 1.0, "v_abs_max": 60}), say("dbuck2", {"vf_v": 0.6, "i_max_a": 0.2, "v_abs_max": 20}), say("dbuck3", {})
        return "rds_ls_mohm" not in good + blank and "VIOLATION" not in good and "VIOLATION   [freewheel-current]" in weak and "VIOLATION   [freewheel-voltage]" in weak and "D3.vf_v" in blank and "D3.i_max_a" in blank and "VIOLATION   [freewheel-heat]" in say("dbuck4", {"vf_v": 0.6, "i_max_a": 1.0, "v_abs_max": 60, "rth_ja": 600, "tj_max": 125})

    def small_things() -> bool:
        parts = {"U1": "MCU", "D4": "LED", "R23": "1k", "Q1": "N-Channel 2N7002", "R16": "10", "C1": "10u", "J1": "IN", "R5": "100k"}
        nets = {"+3V3": "J1.1 U1.1/VDD/power_in C1.1", "GND": "J1.2 U1.2/VSS/power_in D4.1/K C1.2 Q1.2/S", "LED_OUT": "U1.3/PC10/bidirectional R23.1", "LA": "R23.2 D4.2/A", "GD": "U1.4/PA0/output R16.1", "G": "R16.2 Q1.1/G", "LOAD": "Q1.3/D J1.3"}
        say = lambda name, **r: graph_of(name, {**parts, **r}, nets, {"supplies": {"+3V3": {"connector": "J1", "v_range": [3.2, 3.4]}}, "nets": {"+3V3": {"v_range": [3.2, 3.4]}, "LED_OUT": {"v_range": [0, 3.4]}, "GD": {"v_range": [0, 12]}, "G": {"v_range": [0, 12]}},
            "nodes": {"D4": {"source": "x", "limits": {"vf_v": 2.0, "i_max_a": 0.02}}},
            "blocks": [{"name": "led", "type": "led", "stage": "schematic", "in": "LED_OUT", "r": "R23", "parts": ["D4", "R23"]}, {"name": "mcu", "type": "load", "stage": "schematic", "in": "+3V3", "parts": ["U1"], "current_a": 0.05, "source": "x"}]}, {"C1": "10u,50V X7R", "U1": "controller for LED driving, 3.3V VDD"})
        good, hot = say("led1"), say("led2", R23="10")
        return not any(w in good for w in ("orphan-rail", "collapsed", "resistor-stress", "cap-unrated", "VIOLATION   [led")) and "VIOLATION   [led" in hot

    def unreadable() -> bool:
        parts = {**{f"R{k}": "to be chosen" for k in range(1, 9)}, "J1": "USB", "U1": "MCU", "U2": "EEPROM", "Q1": "AO3401A", "Q2": "AO3401A", "U3": "BUCK", "C1": "100n"}
        nets = {"A": "J1.1/D+/bidirectional R1.1", "B": "R1.2 U1.1/D-/bidirectional", "G1": "Q1.1/G R2.1", "G2": "Q2.1/G R3.1", "DRV": "R2.2 R3.2 U1.2/PA0/bidirectional", "VIN": "Q1.2/S R4.1", "MID": "Q1.3/D Q2.2/S", "LOAD": "Q2.3/D",
                "SDA": "U1.3/SDA/bidirectional U2.5/SDA/bidirectional R5.1", "+3V3": "R5.2 U1.4/VDD/power_in U2.8/VCC/power_in", "EN": "U3.1/EN/input R6.1 U1.5/PA1/bidirectional", "BST": "U3.2/BST/input R7.1", "BC": "R7.2 C1.1", "SW": "C1.2 U3.3/SW/output", "CC1": "J1.A5/CC1 R8.1", "GND": "R6.2 R8.2 R4.2 U1.6/VSS/power_in U2.4/VSS/power_in U3.4/GND/power_in"}
        code, said, err = run("netlist_rules.py", xml("unread", parts, nets))
        return "NETLIST RULES" in said and "Traceback" not in said + err and "pair-one-way" not in said and "usb-crossed" not in said

    def packs_and_marks() -> bool:
        import xml.etree.ElementTree as ET
        from netlist_rules import array_parts, read_xml
        marked = Path(xml("marks", {"R1": "DNP", "R2": "10k"}, {"A": "R1.1 R2.1"}))
        text = marked.read_text(encoding="utf-8")
        once = [len(c.findall("property")) for c in read_xml(str(marked)).iter("comp")]
        marked.write_text(text.replace("<value>DNP</value>", '<value>DNP</value><property name="DNP"/>'), encoding="utf-8")
        again = [len(c.findall("property")) for c in read_xml(str(marked)).iter("comp")]
        pack = lambda *names: array_parts({str(k): n for k, n in enumerate(names)})
        return once == again == [1, 0] and len(pack("R1.1", "R1.2", "R2.1", "R2.2")) == 4 and not pack("R1.1", "R1.2", "R2.1", "COM") and not pack("R1.1", "R2.1", "R3.1", "R4.1")

    def phases_of(name: str, per_phase: int, phases: int) -> list[str]:
        nets, parts, k = {"VBAT": "J1.1", "GND": "J1.2"}, {"J1": "IN"}, 0
        for ph in range(phases):
            nets[f"PH{ph}"], nets[f"GH{ph}"], nets[f"GL{ph}"] = f"J1.{ph + 3}", "", ""
            for _ in range(per_phase):
                h, low, k = f"Q{k + 1}", f"Q{k + 2}", k + 2
                parts |= {h: "CSD18540Q5B", low: "CSD18540Q5B"}
                nets["VBAT"] += f" {h}.3/D"
                nets["GND"] += f" {low}.2/S"
                nets[f"PH{ph}"] += f" {h}.2/S {low}.3/D"
                nets[f"GH{ph}"] += f" {h}.1/G"
                nets[f"GL{ph}"] += f" {low}.1/G"
        go("board_graph.py", "draft", xml(name, parts, nets), "--out", str(d / f"{name}.json"))
        return sorted(b["type"] for b in json.loads((d / f"{name}.json").read_text(encoding="utf-8"))["blocks"] if "bridge" in b["type"])

    def gate_network() -> bool:
        """10 ohm in front of a gate with a pull-down and a turn-off diode: no steady heat, but a 10 ohm 'pull-down' has it."""
        parts = {"U1": "DRV", "Q1": "N-Channel 2N7002", "R1": "10", "R2": "10k", "R3": "4.7", "D1": "1N4148", "J1": "IN"}
        nets = {"+12V": "J1.1 U1.1/VDD/power_in", "GND": "J1.2 U1.2/VSS/power_in Q1.2/S R2.2", "HO": "U1.3/OUT/output R1.1 D1.1/K", "T": "D1.2/A R3.1", "G": "R1.2 R3.2 R2.1 Q1.1/G", "LOAD": "Q1.3/D J1.3"}
        say = lambda name, **r: graph_of(name, {**parts, **r}, nets, {"supplies": {"+12V": {"connector": "J1", "v_range": [11, 13]}}, "nets": {"+12V": {"v_range": [11, 13]}, "HO": {"v_range": [0, 12]}, "G": {"v_range": [0, 12]}, "T": {"v_range": [0, 12]}},
            "blocks": [{"name": "drv", "type": "load", "stage": "schematic", "in": "+12V", "parts": ["U1"], "current_a": 0.05, "source": "x"}]}).replace("resistor-unrated", "resistor-stress")
        stress = lambda text: "".join(x for x in text.splitlines() if "resistor-stress" in x)
        other = {**nets, "HO": "U1.3/OUT/output R1.1 R3.1", "T": "R3.2 D1.2/A", "G": "R1.2 D1.1/K R2.1 Q1.1/G"}  # the diode at the gate side
        first, nets = nets, other
        swapped = say("gn3")
        nets = first
        return not stress(say("gn1")) and "resistor-stress" in say("gn2", R2="10") and not stress(swapped) and not stress(say("gn4", R1="1k", R2="10k"))

    def undriven_ok() -> bool:
        net = xml("und", {"U1": "LNK3202", "U2": "PC817", "U3": "STM32F030", "C1": "100n", "U4": "PAM8403", "C2": "1u", "U5": "X", "C3": "1n", "J1": "P"},
                  {"FBK": "U1.2/FB/input U2.3//passive", "RS": "U3.4/NRST/input C1.1", "INR": "U4.1/INR/input C2.1", "CUT": "U5.1/EN/input C3.1", "VS": "J1.2 U1.3/VIN/power_in", "GND": "C1.2 C2.2 C3.2 J1.1 U1.1/GND/power_in U3.1/VSS/power_in U4.2/GND/power_in U5.2/GND/power_in"})
        (d / "und.json").write_text(json.dumps({"schema_version": 1, "ambient_c": [0, 40], "supplies": {"VS": {"connector": "J1", "v_range": [4, 6]}}, "nets": {"VS": {"v_range": [4, 6]}}, "nodes": {}, "blocks": [{"name": "l", "type": "load", "stage": "schematic", "in": "VS", "parts": ["U1"], "current_a": 0.1, "source": "x"}]}), encoding="utf-8")
        said = [x for x in go("board_graph.py", "check", str(d / "und.json"), net)[1].splitlines() if "undriven-input" in x]
        return len(said) == 2 and any("REVIEW" in x and "FBK" in x for x in said) and any("VIOLATION" in x and "CUT" in x for x in said)

    return [
        ("half board: parts without copper, some copper, and every net with copper are three stages", "STAGE placed, not routed: 3 parts" in bare[1] and "0 of 3 nets" in bare[1] and bare[0] == 2
         and "STAGE partly routed" in half[1] and "1 of 3 nets" in half[1] and half[0] == 2 and "STAGE routed" in done[1] and done[0] == 0),
        ("half board: parts parked beside the outline are not placed", "STAGE not placed" in parked[1] and "1 of 3" in parked[1] and parked[0] == 2),
        ("half board: a part of the netlist that is not on the board counts as not placed", "1 of 2 parts" in go("pcb_audit.py", "progress", board("lack", cap), "--netlist", xml("lack", {"C1": "100n", "U7": "X"}, {"GND": "C1.1 U7.1"}))[1]),
        ("half board: what comes next is said in order, schematic before placement before routing", (lambda t: t.index("1. schematic") < t.index("2. placement") < t.index("3. routing"))(bare[1]) and "NEXT" not in done[1]),
        ("netlist from the board file: parts, nets, pin names, pin types, sheets, and do-not-fit marks are the same as in an export", lifted[0] == 0 and net.pins["U1"]["1"] == ("+3V3", "VDD", "power_in") and net.dnp == {"R2"} and net.value["C1"] == "100n"
         and "a controller" in net.about["U1"] and net.sheet_short("/Main/SIG") == "SIG" and go("pcb_audit.py", "netlist", board("none"), "--out", str(d / "n.xml"))[0] == 2),
        ("outline: the large arc of a round board is no inverted corner, a small one is", density("round", ring(15) + "(gr_line (start 27.5 2) (end 27.5 28) (layer \"Edge.Cuts\"))")[0] == 0 and "INVERTED ARC" in density("corner", edge + ring(2))[1]),
        ("decoupling: charge pump and bootstrap pins are no supplies, whatever their pin type", "no capacitor" not in decoupled("pump", ("+3V3", "VDD", "power_in"), ("N1", "VCP", "power_in"), ("N2", "CPH", "power_in"), ("N3", "CPL", "power_in"), ("N4", "BST", "power_in"))
         and "U1 N5: no capacitor" in decoupled("vm", ("N5", "VM", "power_in"))),
        ("decoupling: in a symbol without pin types the supply pins are found by their names", "U1 N6: no capacitor" in decoupled("plain", ("N6", "VDDIO", "passive"), ("N7", "OUT", "passive")) and "N7" not in decoupled("plain", ("N6", "VDDIO", "passive"), ("N7", "OUT", "passive"))
         and "N8" not in decoupled("typed", ("+3V3", "VDD", "power_in"), ("N8", "VCC_OK", "passive"))),
        ("DRC: a distance that KiCad's own filler would have kept points to an old fill", "[REVIEW] zone-fill: 1 " in drc("zone", "Pad 1 [GND] of J1 ~ Zone [+3V3] on F.Cu", "Pad 1 [A] of J1 ~ Track [B] on F.Cu") and "zone-fill" not in drc("nozone", "Pad 1 [A] of J1 ~ Track [B] on F.Cu")),
        ("rules: BOOT0 of a driver with a controller inside is a strap pin, without one it is a bootstrap pin", "[bootstrap]" not in boot("b0", "PA3") and "[bootstrap]" not in boot("b1", "NRST") and "[bootstrap]" in boot("b2", "FB")),
        ("rules: an I2C pin tied to ground or to a supply is not a bus without pull-ups", "i2c-pullup" not in strap),
        ("rules: a chip whose pins are all 'passive' is named, because ERC cannot judge it", "[pin-types]" in rules(xml("pas", {"U1": "A", "U2": "B"}, passive)) and "1 of 2 chips" in rules(str(d / "pas.xml")) and "U1" in rules(str(d / "pas.xml")) and "[pin-types]" not in strap),
        ("rules: the two sides of a board connector carry the same names, another name is a question, ground on a supply is a violation",
         "mate-" not in plug("p0", "GND", "+5V", "A", "B") and "REVIEW [mate-names] J1: 1 of 4" in plug("p1", "GND", "+5V", "A", "C") and "VIOLATION [mate-ground] J1" in plug("p2", "+5V", "GND", "A", "B")),
        ("one command: a folder with several boards checks each of them and their connector", all(t in pair[1] for t in ("low: files", "top: files", "low: wiring", "top: wiring", "MATES low J1 = top J4: 4 of 4")) and "Traceback" not in pair[1]
         and len(json.loads((d / "pair-report.json").read_text(encoding="utf-8"))["results"]) >= 8 and many[0] == 2 and "9 boards could be meant" in many[1]),
        ("one command: wiring is checked from the board file when there is no netlist, and that is said", "netlist: made from the board file" in pair[1]),
        ("one command: long lists are shortened kind by kind, so that a rare finding is not buried", len(short_list) == 3 and "6 more" in short_list[0] and "shorting_items" in short_list[1]),
        ("project scan: text variables are filled in before values are compared", "value-differs" not in scan_values("1.78k", {"RA": "1.78k"}) and "value-differs" in scan_values("2k", {"RA": "1.78k"}) and "value-differs" not in scan_values("5k", {}, '(property "RA" "5k" (at 0 0 0))') and "text-variable" in scan_values("${RA}", {})),
        ("project scan: pin_to_pin as a warning is how KiCad delivers it, the strict run raises it all the same", severities("warning") == (False, "error")),
        ("KiCad 10 writes the pin number behind every pin name: it is taken off again, names of older files stay",
         ten("12=VCP_12", "1=PH/IN2_1", "3=") == ["VCP", "PH/IN2", ""] and ten("1=Pin_1_1", "2=Pin_2_2") == ["Pin_1", "Pin_2"] and ten("1=Pin_1", "2=Pin_2") == ["Pin_1", "Pin_2"] and ten("1=IO_1", "2=GND") == ["IO_1", "GND"] and ten("7=7_7", "8=8") == ["7", "8"]
         and both_ways("netlist_rules.py", {"B": "U1.1/BST/passive", "W": "U1.2/SW/output", "GND": "U1.3/GND/power_in J1.1/Pin_1/passive", "EN": "U1.4/EN/input J1.2/Pin_2/passive", "FB": "U1.5/FB/input"}, {"U1": "BUCK", "J1": "HDR"})
         and "U1 N5: no capacitor" in decoupled("ten", ("N5", "VM_1", "power_in"), ("N6", "VCP_2", "power_in")) and "N6" not in decoupled("ten", ("N5", "VM_1", "power_in"), ("N6", "VCP_2", "power_in"))),
        ("rules: an SPI clock called SCLK is no I2C line", "i2c-pullup" not in rules(xml("sclk", *clock))),
        ("rules: a gate driver's BST_A capacitor belongs to SH_A, not to SH_B", "[bootstrap]" not in gate("ga", "A") and "goes to MB instead" in gate("gb", "B") and "has no bootstrap" in rules(xml("gn", {"U1": "DRV"}, {"B": "U1.1/BST_A/power_in", "MA": "U1.2/SH_A/input"}))),
        ("rules: EN on a supply pin that the chip feeds itself (VINA of the TPS63020) is a question, no violation", (lambda o: "REVIEW [floating-control] U1" in o and "VIOLATION [floating-control]" not in o)(rules(xml("vina", {"U1": "TPS63020", "C1": "100n"}, {"N": "U1.1/VINA/input U1.12/EN/input C1.1", "GND": "U1.2/GND/power_in C1.2"})))
         and "VIOLATION [floating-control]" in rules(xml("vdd1", {"U1": "AMP", "C1": "100n"}, {"N": "U1.1/VDD/input U1.12/EN/input C1.1", "GND": "U1.2/GND/power_in C1.2"}))),
        ("rules: an enable pin with a no-connect mark is a question, without it a violation", "REVIEW [floating-control]" in rules(xml("nc1", {"U1": "REG"}, {"unconnected-(U1-EN-Pad1)": "U1.1/EN/input+no_connect", "GND": "U1.2/GND/power_in"}))
         and "VIOLATION [floating-control]" in rules(xml("nc2", {"U1": "REG"}, {"unconnected-(U1-EN-Pad1)": "U1.1/EN/input", "GND": "U1.2/GND/power_in"}))),
        ("pin names with subscripts are the plain ones: V_{DD} on ground is a reversed supply, ~{RESET} stays", plain_name("V_{DD}IO") == "VDDIO" and plain_name("~{RESET}") == "~{RESET}" and "[supply-pin] U1" in rules(xml("sub", {"U1": "X"}, {"GND": "U1.1/V_{DD}/power_in"}))),
        ("decoupling: an open supply pin and a surge stopper without an input capacitor are questions, the same part without its description is a violation",
         "REVIEW U1: supply pin 1 (VBUS)" in decoupled("open", ("unconnected-(U1-VBUS-Pad1)", "VBUS", "power_in"), ("+3V3", "VDD", "power_in")) and "REVIEW U1 VIN" in go("pcb_audit.py", "decoupling", shield, "--netlist", protector)[1] and "VIOLATION U1 VIN" in go("pcb_audit.py", "decoupling", shield)[1]),
        ("rules: what a part is comes from its package, value, and pins when its name does not say it", all(kind(r, v, b, n) == want for r, (v, b, n, want) in odd_names.items()) and kind("M_9", "A", "B", 3, "", "G", "S", "D") == "Q" and kind("PILOT", "x", "y", 2, "a connector") == "J"),
        ("rules: a chip called IC1 gets the same checks as U1", "[floating-control] IC1" in rules(eagle) and "no capacitor" in go("pcb_audit.py", "decoupling", board("eagle", fp("GL850G1", "GL850G", 10, 10, *(pad(str(k), f"N{k}", k, "VDD" if k == 1 else f"P{k}", "power_in" if k == 1 else "input") for k in range(1, 7))).replace("L:G", "L:SSOP28"), cap))[1]),
        ("parity: other names for the same connections are no contradiction, a joined, a split, and a bare pad are", joined("pa", "/A", "/A", "/B", "unconnected-(J1-4)")[0] == 0 and "2 net(s) only have another name" in joined("pa", "/A", "/A", "/B", "")[1]
         and "joined on the board" in joined("pb", "A", "A", "A", "")[1] and "apart on the board: A" in joined("pc", "A", "X", "B", "")[1] and "J1.3" in joined("pd", "A", "A", "", "")[1] and joined("pb", "A", "A", "A", "")[0] == 1 == joined("pd", "A", "A", "", "")[0]),
        ("DRC: another net name on a pad is an error until the connections are proved to be the same", named()[0] == 1 and named("--same-nets")[0] == 0 and "[REVIEW] net_conflict: 1" in named("--same-nets")[1]),
        ("one command: a board file is taken as its folder", "files" in go("run_checks.py", board("asfile/m", cap))[1] and "bad config" not in go("run_checks.py", str(d / "asfile" / "m.kicad_pcb"))[1]),
        ("decoupling: a board without a chip needs no capacitor, an empty one is not judged", go("pcb_audit.py", "decoupling", board("nochip", res))[0] == 0 and go("pcb_audit.py", "decoupling", board("nothing"))[0] == 2),
        ("half board: routed, but parts of the schematic are missing", (lambda t: "STAGE routed, parts missing" in t[1] and "NEXT" not in t[1] and t[0] == 2)(go("pcb_audit.py", "progress", board("miss", chip, cap, res, wire("GND"), wire("+3V3"), wire("/Main/SIG"), *(fp(f"R{k}", "1", 5, 5, pad("1", "GND")) for k in range(5, 15))), "--netlist", xml("miss", {"U1": "MCU", "C9": "1u"}, {"GND": "U1.2 C9.1"})))),
        ("a KiCad 5 board is read: modules, references without a property, plain net names, and arcs given by centre and angle", list(old.footprints) == ["U1"] and old.footprints["U1"].value == "REG" and [p.net for p in old.footprints["U1"].pads] == ["/VCC", "GND"]
         and abs(max(x for x, _ in old.edge_points) - 30) < 1e-6 and abs(min(y for _, y in old.edge_points)) < 1e-6 and max(y for _, y in old.edge_points) < 10.001 and not old.bad_arcs),
        ("isolated side: a ground of another name is a ground for the chips on it, a fed net is none", "no capacitor" not in go("pcb_audit.py", "decoupling", board("iso", island("POE-"), far_cap))[1] and "no capacitor" in go("pcb_audit.py", "decoupling", board("iso2", island("X"), far_cap))[1]
         and "[supply-pin]" not in rules(xml("pd1", pd, {"POE-": "U1.1/VSS/power_in U1.3/VSS/power_in J1.1", "POE+": "U1.2/VDD/power_in J1.2"})) and "[supply-pin] U1" in rules(xml("pd2", {**pd, "U2": "REG"}, {"+5V": "U1.1/VSS/power_in U2.1/VOUT/power_out", "GND": "U1.2/A"}))),
        ("rules: a fourth equal transistor that drives a buzzer is no odd channel, one without its load is", "REVIEW [channel-differs] Q4" in rules(xml("bz", *valves("BZ1.1"))) and "VIOLATION [channel-differs] Q4" in rules(xml("bz2", *valves("R9.1")))),
        ("outline: a part whose pads are on the board may have its origin beside it", "OUT-OF-BOARD" not in density("hang", edge)[1] and go("pcb_audit.py", "density", board("hang2", chip, cap, fp("J7", "BAT", 42, 10, pad("1", "GND", -4))))[0] == 0 and go("pcb_audit.py", "density", board("hang3", chip, cap, fp("J7", "BAT", 42, 10, pad("1", "GND", 4))))[0] == 1),
        ("values in the house style of a library (R_2k_0402) are read, and DNP in the value means not fitted", plain_value("C_100n_50V_0402") == "100n 50V 0402" and plain_value("RC0402") == "RC0402" and "i2c-pullup" not in i2c("v1", "+3V3")
         and Netlist(xml("dnpv", {"R1": "DNP", "R2": "NA(10k)", "R3": "NS16C550", "R4": "10k"}, {"A": "R1.1 R2.1 R3.1 R4.1"})).dnp == {"R1", "R2"}),
        ("rules: a pull-up behind a series resistor counts, one to a line that an output drives is a question, one to a plain line is none", "REVIEW [i2c-pullup]" in i2c("v2", "X") and "an output drives" in i2c("v2", "X") and "VIOLATION [i2c-pullup]" in i2c("v3", "Y") and i2c("v3", "Y").count("[i2c-pullup]") == 1),
        ("rules: a USB switch with both pairs crossed changes nothing, a hub may turn a port, a controller may not", "usb-swapped" not in usb("us", "USB SWITCH 2:1") and "REVIEW [usb-swapped]" in usb("uh", "USB7206") and "VIOLATION [usb-swapped]" in usb("um", "MCU")),
        ("rules: the two halves of a dual transistor may change places", "channel-differs" not in rules(duals("du1", False)) and "channel-differs" not in rules(duals("du2", True))),
        ("rules: V- of an amplifier on the negative supply is right, on a supply of other chips it is not", "[supply-pin]" not in amp("-12V", "") and "[supply-pin]" not in amp("VSUB", "") and "[supply-pin] U1" in amp("+5V", "U2.1/VCC/power_in")),
        ("rules: a bootstrap capacitor with a small resistor on the switch side is right", "[bootstrap]" not in snub),
        ("decoupling: 9 mm is a question for an amplifier and a violation for a controller; a sense pin is no supply", "REVIEW U1" in spread(8)[1] and spread(8)[0] == 0 and "VIOLATION U1" in spread(40)[1] and "no capacitor" not in decoupled("sns", ("+3V3", "VDD", "power_in"), ("N1", "V_{SNS}", "power_in"))),
        ("project scan: units of a chip that change with the sheet use are no doubled part", "duplicate-reference" not in scan_units()),
        ("rules: a transistor in quite another circuit is a question, no odd channel", "REVIEW [channel-differs] Q4" in other_use and "VIOLATION [channel" not in other_use),
        ("a name that only looks like a ground is none, a ground pin on a signal or a supply does not make a ground of it", [__import__("netlist_rules").is_ground(n) for n in ("GND", "AGND", "ISO_GND", "GND_ISO", "LED_GND", "RELAY_GND", "SENSE_GND", "GND_FLT", "EARTH_FAULT", "SW_GND")] == [True] * 4 + [False] * 6
         and not any(Netlist(xml(f"gp{k}", {"U1": "X", "U2": "Y", "J1": "B"}, {n: f"U1.1/GND/power_in {more} J1.1", "+5V": "U1.2/VDD/power_in U2.9/VDD/power_in"})).is_gnd(n) for k, (n, more) in enumerate((("CLK", "U2.1/SCK/output"), ("FB", "U2.1/FB/input"), ("VBUS", ""), ("VMOT", ""), ("-9V", ""))))
         and Netlist(xml("gp9", {"U1": "X", "J1": "B"}, {"RTN2": "U1.1/GND/power_in J1.1", "GND": "U1.3/GND/power_in", "+5V": "U1.2/VDD/power_in"})).is_gnd("RTN2") is False),
        ("rules: plus and minus of a mated pair are never alike", all("mate-names" in plug(f"pm{k}", *n) for k, n in enumerate((("GND", "-5V", "A", "B"), ("GND", "+5V", "A", "B+")))) and "mate-names" not in plug("pm9", "GND", "5V", "M_A", "B")),
        ("parity: a pad with a net that the schematic leaves open, and two pads of one number on two nets", "only on the board: 1" in joined("pe", "A", "A", "B", "", "GND")[1] and "pads of one number on different nets: J1.1" in go("pcb_audit.py", "parity", board("pf", fp("J1", "X", 10, 10, pad("1", "A"), pad("2", "A", 1), pad("3", "B", 2), pad("1", "GND", 3))), str(d / "pe.xml"))[1]),
        ("rules: V- on the same supply as its own V+ is a short, whoever feeds it", "[supply-pin] U1" in rules(xml("vm", {"U1": "TL071", "J1": "X"}, {"+12V": "U1.4/V-/power_in U1.7/V+/power_in J1.1"}))),
        ("rules: transistors between ground and a negative supply, in a battery switch, and complementary pairs are not called reversed", "fet-reversed" not in fet("fn", "2N7002", S="-12V", D="GND") and "fet-reversed" not in fet("fp", "AO3401A", S="GND", D="-12V_SW") and "VIOLATION [fet-reversed]" not in fet("fd", "N-Channel + P-Channel", S="LOAD", D="GND")
         and __import__("netlist_rules").P_TYPE.search("BSS83P") and not __import__("netlist_rules").P_TYPE.search("BSS83")),
        ("rules: a gate with only its clamp, and two joined gates without a driver, hang in the air", "nothing drives the gate" in gate_of("gz", "D1.1/K") and "nothing drives the gate" in gate_of("gj", "Q3.1/G")),
        ("values: relays and regulators keep their names, a shunt called R_010 is 10 mohm, the package is no value", __import__("netlist_rules").NOT_FITTED.match("NA-12W-K") is None and plain_value("R-78E5.0-0.5") == "R-78E5.0-0.5" and plain_value("R_010") == "R010" and plain_value("R_0603_10k") == "10k 0603"),
        ("decoupling: VS of a half-bridge driver is the switch node; 9 mm at a small switching regulator is a violation; VDD2 of an isolator needs GND2", "no capacitor" not in decoupled("hb", ("+3V3", "VCC", "passive"), ("SWN", "VS", "passive"), ("N2", "HO", "passive"))
         and "VIOLATION U1" in go("pcb_audit.py", "decoupling", board("farsw", fp("U1", "X", 2, 10, pad("1", "+3V3", 0, "VIN", "power_in"), pad("2", "S", 0, "SW", "output")), cap))[1]
         and "N7: no capacitor" in go("pcb_audit.py", "decoupling", board("isol", fp("U1", "ISO", 10, 10, pad("1", "N7", 0, "VDD2", "power_in"), pad("2", "G2", 1, "GND2", "power_in"), pad("3", "GND", 2, "GND1", "power_in")), fp("C1", "1u", 11, 11, pad("1", "N7"), pad("2", "GND", 1))))[1]),
        ("rules: crossed USB behind a resistor is found although the first net has the right name; a camera lane is no USB", "usb-crossed" in rules(xml("ubr", {"J1": "USB", "R1": "22", "U1": "MCU", "U2": "ESD ARRAY"}, {"USB_DP": "J1.1/D+/bidirectional R1.1 U2.1/D-/passive", "N": "R1.2 U1.1/D-/bidirectional"}))
         and "usb-swapped" not in rules(xml("mipi", {"U1": "CAM"}, {"CSI_D0P": "U1.1/D0N/input", "D1N": "U1.2/D1P/input"}))),
        ("rules: BST1 belongs to SW1, a resistor of unknown value proves nothing, a clamp does not hold a reset pin", "goes to L2 instead" in rules(xml("bs", {"U1": "DUAL", "C1": "1u"}, {"B": "U1.1/BST1/input C1.1", "L2": "C1.2 U1.3/SW2/output", "L1": "U1.2/SW1/output"}))
         and "[bootstrap]" in rules(xml("bt", {"U1": "BUCK", "C1": "1u", "R1": "to be chosen"}, {"B": "U1.1/BST/input C1.1", "M": "C1.2 R1.1", "L1": "R1.2 U1.2/SW/output"})) and "[floating-control]" in rules(xml("tv", {"U1": "MCU", "D1": "TVS"}, {"RST": "U1.1/NRST/input D1.1/K", "GND": "D1.2/A"}))),
        ("half board: a part that is not fitted may lie beside the board, and the two legs of one button need no track", stage("done2", chip, cap, res, wire("GND"), wire("+3V3"), wire("/Main/SIG"), fp("R9", "1", 99, 9, pad("1", "GND"), attr="smd dnp"), fp("SW1", "B", 9, 9, pad("1", "K"), pad("2", "K", 1)))[0] == 0),
        ("outline: a full circle drawn as one arc is no inverted corner", density("circle", '(gr_arc (start 20 5) (mid 20 25) (end 20.01 5) (layer "Edge.Cuts"))')[0] == 0),
        ("netlist from a KiCad 5 board: net names without quotes, and channel numbers survive", (lambda _: (lambda n: n.pins["U1"]["1"][0] == "/VCC" and n.pins["U1"]["2"][0] == "GND")(Netlist(str(d / "five.xml"))))(go("pcb_audit.py", "netlist", str(five), "--out", str(d / "five.xml")))
         and (lambda _: [f for _, f, _ in Netlist(str(d / "ch.xml")).pins["U1"].values()] == ["CH_1", "CH_2"])(go("pcb_audit.py", "netlist", board("ch", fp("U1", "X", 10, 10, pad("1", "A", 0, "CH_1_1"), pad("2", "B", 1, "CH_2_2")), version=20260206), "--out", str(d / "ch.xml")))),
        ("one command: two boards with the same sensor plug are no mates", "MATES" not in go("run_checks.py", folder("qwiic", {"one": plug_part("J1", "GND", "+3V3", "SDA", "SCL") + cap, "two": plug_part("J4", "GND", "+3V3", "SDA", "SCL") + cap}))[1]),
        ("one command: two kinds of finding without a rule name stay two lines", len(rc.condense([{"level": "error", "text": "VIOLATION U1 +3V3: no capacitor to ground"}, {"level": "error", "text": "VIOLATION U2 +5V: 1 of 2 supply pin(s) too far"}])) == 2),
        ("rules: two transistors with one gate that meet source to drain block one way only, source to source both", "VIOLATION [pair-one-way] Q1" in twins_of("tw1", "S", "D") and "pair-one-way" not in twins_of("tw2", "D", "S")),
        ("rules: a chip on a net drawn with the earth symbol is not fed the wrong way round", "[supply-pin]" not in rules(xml("earth", {"U1": "X", "U2": "PD", "J1": "P"}, {"Earth": "U1.1/GND/power_in U2.1/RTN/power_out", "V": "U1.2/VDD/power_in J1.1"}))),
        ("project scan: a new revision or date in the title block does not reopen a sheet, a new value and a new fabrication note do", marks()),
        ("graph: an analogue supply below the digital one is a question", "analog-supply-low" in analog(2.5) and "analog-supply-low" not in analog(3.2)),
        ("rules: 0 ohm between the USB-C connector and its port controller is no wrong Rd, a lone 0 ohm to ground is", "usb-c-cc" not in rules(xml("cc0", {"J1": "USB-C", "R1": "0R", "U1": "PD"}, {"CC1": "J1.A5/CC1 R1.1", "C_CC1": "R1.2 U1.1/CC1"})) and "usb-c-cc" in rules(xml("cc1", {"J1": "USB-C", "R1": "0R"}, {"CC1": "J1.A5/CC1 R1.1", "GND": "R1.2"}))),
        ("decoupling: an ESD array without a capacitor is a question", "REVIEW U1 VBUS" in go("pcb_audit.py", "decoupling", board("esdarr", fp("U1", "USBLC6-2SC6", 10, 10, pad("1", "VBUS", 0, "VBUS", "power_in"), pad("2", "GND", 1, "GND", "power_in"), pad("3", "D", 2, "IO")), cap))[1]),
        ("rules: an N channel with its drain on ground, a P channel with its source there, and a level shifter the wrong way round", "VIOLATION [fet-reversed]" in fet("f1", "2N7002", S="LOAD", D="GND") and "VIOLATION [fet-reversed]" in fet("f2", "AO3401A", S="GND", D="LOAD") and "fet-reversed" not in fet("f3", "2N7002", S="GND", D="LOAD")
         and "REVIEW [fet-reversed]" in fet("f4", "XYZ", S="LOAD", D="GND") and "fet-reversed" not in shifter("s1", "S", "D") and "VIOLATION [fet-reversed]" in shifter("s2", "D", "S")),
        ("rules: a gate that nothing drives, one that a transistor moves one way only, and gates on a bare controller pin", "nothing drives the gate" in gate_of("g0", "") and "one way only" in gate_of("g1", "Q2.3/D") and "gate-open" not in gate_of("g2", "Q2.3/D R1.1") and "1 gate(s) hang" in gate_of("g3", "U1.1/PA0/bidirectional")
         and "gate-open" not in gate_of("g4", "U1.1/PA0/bidirectional R1.1") and "gate-open" not in gate_of("g5", "U1.1/OUT/output") and "1 gate(s) hang" in gate_of("g6", "J1.1")),
        ("rules: a P channel whose gate is the plug's supply needs a resistor to ground", "with the plug out" in plugged("pl1", "") and "gate-open" not in plugged("pl2", " R1.1")),
        ("rules: D+ of the connector on D- of the chip is found without a telling net name, also behind 22 ohm", "[usb-crossed] J1" in path("u1", "D-", "D+") and "usb-crossed" not in path("u2", "D+", "D-")),
        ("rules: net names like UP_D0+ and UD- tell the side too", "[usb-swapped]" in rules(xml("ud", {"J1": "USB", "U1": "MCU"}, {"UP_D0+": "J1.1/D-/bidirectional U1.1", "UD-": "J1.2/D+/bidirectional U1.2"}))),
        ("rules: R10k is 10 kohm and R100 stays 0.1 ohm", (lambda o: o("R10k") == 1e4 and o("R4.7k") == 4700 and o("R100") == 0.1 and o("R10") == 0.1 and o("4k7") == 4700)(__import__("netlist_rules").ohms)),
        ("rules: ISO_GND and the minus of a battery are grounds, a switched ground and a negative supply are none", [Netlist(xml(f"gn{k}", {"U1": "X", "J1": "B"}, {n: "U1.1/GND/power_in J1.1", "+5V": "U1.2/VDD/power_in"})).is_gnd(n) for k, n in enumerate(("ISO_GND", "-BATT", "BATT-", "GND_ISO", "-B", "-12V"))] == [True, True, True, True, True, False]
         and not __import__("netlist_rules").is_ground("SW_GND")),
        ("rules: a label that repeats the name of a port pin is a question, one that misses a net of the same name on another sheet is a violation", "REVIEW [single-pin]" in rules(xml("lb1", {"U1": "SOC"}, {"PB8": "U1.1/PB8/input"})) and "VIOLATION [single-pin] U1" in rules(xml("lb2", {"U1": "SOC", "U2": "PMIC", "R1": "1k"}, {"NMI": "U1.1/NMI/input", "/Power/NMI": "U2.1/IRQ R1.1"}))
         and "another sheet" in rules(str(d / "lb2.xml")) and "VIOLATION [single-pin]" in rules(xml("lb3", {"U1": "SOC"}, {"PROG": "U1.1/PB9/input"})) and "pin 6" not in rules(xml("lb4", {"U1": "SOC"}, {"Net-(U1-Pad6)": "U1.6", "A": "U1.1"}))),
        ("rules: a supply pin with nothing but a capacitor is named", "1 supply pin(s) reach only capacitors: U3 VINA" in rules(xml("vina", {"U3": "TPS63020", "C6": "100n", "C7": "10u", "J1": "X"}, {"N": "U3.1/VINA/input C6.1", "+VCC": "U3.10/VIN/power_in C7.1 J1.1", "GND": "C6.2 C7.2 U3.2/GND/power_in"}))),
        ("draft on an unknown board: a reverse-polarity transistor is a series part, a driven one a switch, VIN goes before VCC, and no two blocks share a name",
         sketch["blocks"]["Q1 AO3401A"]["type"] == "series" and sketch["blocks"]["U1 LM62440"]["in"] == "VSYS" and len(sketch["blocks"]) == sketch["count"] and "body-diode-bypass" not in sketch["check"]),
        ("graph: a crystal, a plug, a coupling capacitor, and a symbol that calls everything an input are no undriven inputs, a capacitor to ground at EN is",
         "[undriven-input] (board) net EN " in sketch["check"] and all(f"net {n} " not in sketch["check"] for n in ("XIN", "PLUG", "AUD", "DUMB")) and ("0 crystal(s)" in sketch["check"] or "SPICE unavailable" in sketch["check"]) and "crystal-data" not in sketch["check"]),
        ("netlist from a board without pin names: the symbols of the schematic lend them, by identity, by reference, from a sub-sheet, and from a KiCad 5 library",
         all(f(Netlist(x).pins["U1"]) for x, f in ((lent("new"), lambda p: p["1"] == ("+3V3", "VDD", "power_in") and p["2"][1:] == ("", "passive")), (lent("old"), lambda p: p["1"][1:] == ("VDD", "power_in") and p["2"][1:] == ("PA0", "bidirectional"))))
         and "neither name nor type" in go("pcb_audit.py", "netlist", board("alone", *nameless), "--out", str(d / "alone.xml"))[1]),
        ("decoupling: a driver that rides on its own COM, a switch node and a drain typed as supply, and two grounds joined by 0 ohm need no capacitor to ground",
         "no capacitor" not in go("pcb_audit.py", "decoupling", board("ride", fp("U1", "DRV", 10, 10, pad("1", "VH", 0, "VDD", "power_in"), pad("2", "SWX", 1, "COM", "power_in"), pad("3", "SWX2", 2, "SW", "power_in"), pad("4", "DR", 3, "DRAIN", "power_in")), fp("C1", "1u", 11, 11, pad("1", "VH"), pad("2", "SWX", 1))))[1]
         and all(("no capacitor" in go("pcb_audit.py", "decoupling", board(f"tie{k}", fp("U1", "LDO", 10, 10, pad("1", "VX", 0, "VIN", "power_in"), pad("2", "GNDD", 1, "GND", "power_in")), fp("C1", "1u", 11, 11, pad("1", "VX"), pad("2", "/N", 1)), fp("R1", v, 20, 10, pad("1", "GNDD"), pad("2", "/N", 1))))[1]) == bad for k, (v, bad) in enumerate((("0", False), ("10k", True))))),
        ("decoupling: a controller board soldered on as a whole brings its own capacitors, 7 mm at a switching regulator is a violation", "VIOLATION" not in go("pcb_audit.py", "decoupling", board("ready", fp("U1", "WeAct_STM32 MiniCore", 10, 10, pad("1", "+5V", 0, "5V", "power_in")), cap))[1]
         and "VIOLATION U1" in go("pcb_audit.py", "decoupling", board("nearsw", fp("U1", "X", 4.3, 10, pad("1", "+3V3", 0, "VIN", "power_in"), pad("2", "S", 0, "SW", "output")), cap))[1]),
        ("netlist from a board without names: a template reference of a repeated sheet and a symbol without identity lend their pins to nobody else", lent_right()),
        ("rules: VDD_CORE and a switch node are no far ground, LOAD-1 is no negative supply, VBAT_SENSE is no supply", [Netlist(xml(f"fg{k}", {"U1": "X", "Q1": "2N7002", "L1": "10u", "C1": "1u", "J1": "B"}, {n: "U1.1/GND/power_in C1.1 " + rest, "+5V": "U1.2/VDD/power_in"})).is_gnd(n) for k, (n, rest) in enumerate((("VDD_CORE", ""), ("NODE", "L1.1"), ("NODE", "Q1.3/D"), ("FAR", "J1.1")))] == [False, False, False, True]
         and [bool(__import__("netlist_rules").LIVE_NAME.match(n)) for n in ("VCC_ISO", "VBUS_PROT", "+5V", "AMP_-5V", "MAIN_12V", "VDD_ADC", "VDDA_ADC", "LOAD-1", "CH_-1", "VBAT_SENSE", "VBUS_DET", "VIN_EN", "VSYNC", "VBAT_ADC", "VBUS_GND", "12V_GND", "PGND_12V", "12V-GND", "AVSS_3V3")] == [True] * 7 + [False] * 12
         and not any(__import__("netlist_rules").LIVE_NAME.search(n) for n in ("ADC_12V", "SENS_5V", "MON_-12V", "EN_12V", "DET_NEG"))),
        ("rules: V+ and V- on one negative rail is a short, VDD on EARTH too", "[supply-pin] U1" in rules(xml("vmm", {"U1": "TL071", "J1": "X"}, {"-5V": "U1.4/V-/power_in U1.7/V+/power_in J1.1"})) and "[supply-pin] U1" in rules(xml("vea", {"U1": "X", "J1": "P"}, {"EARTH": "U1.1/VDD/power_in J1.1"}))),
        ("layout-diff: a planned move that did not happen fails also on an unchanged board, a planned pin opens its own net only", plan_holes()),
        ("rules: back to back P channels with the resistor at the supply side are a question at most, a resistor without a value proves nothing",
         "VIOLATION [fet-reversed]" not in rules(xml("bb", {"Q1": "AO3401A", "Q2": "AO3401A", "R1": "100k", "U1": "M"}, {"VIN": "Q1.3/D/passive R1.1", "MID": "Q1.2/S/passive Q2.2/S/passive", "VOUT": "Q2.3/D/passive", "G": "Q1.1/G/input Q2.1/G/input R1.2 U1.1/OUT/output"}))),
        ("rules: an ESD array whose pins are all called I/O does not join D+ and D-, a camera plug is no USB", "usb-crossed" not in rules(xml("io4", {"J1": "USB", "U1": "MCU", "U2": "SRV05-4 ESD"}, {"A": "J1.1/D+/bidirectional U2.1/IO/passive U1.1/D+/bidirectional", "B": "J1.2/D-/bidirectional U2.3/IO/passive U1.2/D-/bidirectional", "NC1": "U2.4/IO/passive", "NC2": "U2.6/IO/passive"}))
         and "usb-crossed" not in rules(xml("camx", {"J1": "MIPI CAM", "U1": "STM32G431"}, {"A": "J1.1/D+/bidirectional U1.33/PA11/bidirectional"}))),
        ("graph: it runs every wiring rule that the command runs", (lambda words: len(words) >= 15 and not [n for n in dir(__import__("netlist_rules")) if n.startswith("check_") and n != "check_voltage" and n not in words])(set(re.findall(r"check_\w+", __import__("inspect").getsource(__import__("netlist_rules").all_rules))))
         and "all_rules(nl" in (S / "bg_checks.py").read_text(encoding="utf-8")),
        ("rules: a clamp of three pins across D+ and D- is no way from one to the other", "usb-crossed" not in rules(xml("aac", {"J1": "USB", "U1": "MCU", "D1": "PESD5V0S2BT ESD"}, {"A": "J1.1/D+/bidirectional D1.1/A1/passive U1.1/D+/bidirectional", "B": "J1.2/D-/bidirectional D1.2/A1/passive U1.2/D-/bidirectional", "GND": "D1.3/K/passive"}))),
        ("rules: an N channel with resistor and clamp at the drain is found too, a pair of P channels drain to drain is a question at most", "REVIEW [fet-reversed]" in rules(xml("nrd", {"Q1": "2N7002", "R1": "10k", "D1": "BZT52C12", "U1": "M"}, {"LOAD": "Q1.3/D/passive R1.1 D1.1", "OUT": "Q1.2/S/passive", "G": "Q1.1/G/input R1.2 D1.2 U1.1/OUT/output"}))
         and "VIOLATION [fet-reversed]" in rules(xml("par", {"Q1": "AO3401A", "Q2": "AO3401A", "R1": "100k", "U1": "M"}, {"VIN": "Q1.3/D/passive Q2.3/D/passive R1.1", "VOUT": "Q1.2/S/passive Q2.2/S/passive", "G": "Q1.1/G/input Q2.1/G/input R1.2 U1.1/OUT/output"}))
         and "VIOLATION [fet-reversed]" not in rules(xml("dd", {"Q1": "AO3401A", "Q2": "AO3401A", "R1": "100k", "U1": "M"}, {"VIN": "Q1.2/S/passive", "MID": "Q1.3/D/passive Q2.3/D/passive R1.1", "VOUT": "Q2.2/S/passive", "G": "Q1.1/G/input Q2.1/G/input R1.2 U1.1/OUT/output"}))),
        ("parts: a module on pin sockets stays a chip, a battery plug numbered U6 does not", (lambda k: k("U1", "TMC2209_Module", "C:PinSocket_2x08_P2.54mm", "", list("abcdefgh")) == "U" and k("U6", "XT30PW", "C:AMASS_XT30PW-M", "", ["", ""]) == "J")(__import__("netlist_rules").part_kind)),
        ("rules: resistors without a readable value, in every place where a rule looks through one, prove nothing and stop nothing", unreadable()),
        ("rules: a part marked do not fit by its value is taken out once, and a pack is taken apart only when every resistor has its two ends", packs_and_marks()),
        ("values: two package names and no value do not hang", plain_value("R_0402_0603") == "R_0402_0603"),
        ("rules: a VOUT of a converter with passive pins is a signal, of a regulator a supply", [Netlist(xml(f"vo{k}", {"U1": "X", "C1": "1u"}, {"OUT": "U1.1/VOUT/passive C1.1", "GND": "U1.2/GND/passive C1.2", "+5V": f"U1.3/{f}/passive"})).is_supply("OUT") for k, f in enumerate(("VDD", "VIN"))] == [False, True]),
        ("rules: BAT_GND and 48V_GND are grounds", all(__import__("netlist_rules").is_ground(n) for n in ("BAT_GND", "MOT_GND", "48V_GND", "RS485_GND"))),
        ("rules: names that differ only by the sign in the middle are different lines", "mate-names" in rules(xml("sg1", {"J1": "H", "U1": "X"}, {"GND": "J1.1 U1.1/GND/power_in", "USB_D+_CON": "J1.2", "MAIN_-12V": "J1.3", "I2C-SDA": "J1.4"}), "--mate", xml("sg2", {"J9": "H", "U3": "X"}, {"GND": "J9.1 U3.1/GND/power_in", "USB_D-_CON": "J9.2", "12V": "J9.3", "I2C_SDA": "J9.4"}), "J1:J9") and "2 of 4 pins" in rules(str(d / "sg1.xml"), "--mate", str(d / "sg2.xml"), "J1:J9")),
        ("rules: an input grounded through the plug is a question, a driven line is a violation", "REVIEW [mate-ground]" in plug("plin", "GND", "+5V", "GND", "B") and "VIOLATION [mate-ground]" in rules(xml("dr1", {"J1": "H", "U1": "X"}, {"GND": "J1.1 U1.1/GND/power_in", "LINE": "J1.2 U1.2/OUT/output"}), "--mate", xml("dr2", {"J9": "H", "U3": "X"}, {"GND": "J9.1 J9.2 U3.1/GND/power_in"}), "J1:J9")),
        ("rules: transistors of unknown type must be equal to be a pair, and a pair is found behind its gate resistors", "pair-one-way" not in rules(xml("pu", {"Q1": "AAA", "Q2": "BBB", "U1": "M"}, {"A": "Q1.3/D", "M": "Q1.2/S Q2.3/D", "B": "Q2.2/S", "G": "Q1.1/G Q2.1/G U1.1/OUT/output"}))
         and "pair-one-way" in rules(xml("pr", {"Q1": "2N7002", "Q2": "2N7002", "R1": "10", "R2": "10", "U1": "M"}, {"A": "Q1.3/D", "M": "Q1.2/S Q2.3/D", "B": "Q2.2/S", "G1": "Q1.1/G R1.1", "G2": "Q2.1/G R2.1", "DRV": "R1.2 R2.2 U1.1/OUT/output"}))),
        ("values: a package name without a value stays a name; the clamp from EN to the supply holds nothing", plain_value("R_0402") == "R_0402" and "[floating-control]" in rules(xml("clv", {"U1": "MCU", "D1": "BAT54", "J1": "P"}, {"EN": "U1.1/EN/input D1.1/A", "+5V": "D1.2/K J1.1 U1.2/VDD/power_in"}))),
        ("project scan: a parts list in the top folder belongs to the board beside it", (lambda o, a, b: o(Path("/r/bom.csv"), [a, b]) == [a])(__import__("project_scan").owners, Path("/r/controller.kicad_pcb"), Path("/r/sub/display.kicad_pcb"))),
        ("outline: the radius of an arc does not depend on where its middle point lies", all(abs(__import__("pcb_audit")._arc_radius((10 * math.cos(a), 10 * math.sin(a)), (10 * math.cos(b), 10 * math.sin(b)), (10 * math.cos(c), 10 * math.sin(c))) - 10) < 1e-9 for a, b, c in ((0, 0.3, 3), (0, 1.5, 3), (0, 4, 5)))),
        ("rules: crossed USB is found behind an ESD array and at a controller pin that is named after its port", "usb-crossed" in rules(xml("esdx", {"J1": "USB", "U1": "STM32G431", "U2": "USBLC6-2SC6"}, {"IN+": "J1.1/D+/bidirectional U2.3/IO2", "IN-": "U2.1/IO1", "GND": "U2.2/GND/passive", "VBUS": "U2.5/VBUS/passive", "OUT": "U2.4/IO2 U1.33/PA11/bidirectional"}))
         and "usb-crossed" not in rules(xml("esdy", {"J1": "USB", "U1": "STM32G431", "U2": "USBLC6-2SC6"}, {"IN+": "J1.1/D+/bidirectional U2.3/IO2", "IN-": "U2.1/IO1", "GND": "U2.2/GND/passive", "VBUS": "U2.5/VBUS/passive", "OUT": "U2.4/IO2 U1.34/PA12/bidirectional"}))),
        ("rules: an electrolytic capacitor with + on ground is a violation, on a negative supply, in front of a battery or without poles it is none", polar("GND", "+12V") == "VIOLATION" and polar("-15V", "GND") == "VIOLATION" and polar("GND", "AVN1") == "" and polar("BAT-", "BAT+") == polar("VBAT(-)", "VBAT(+)") == polar("V-", "GND") == polar("0V", "+24V") == "VIOLATION" and polar("+0V8", "0V") == ""
         and polar("+12V", "GND") == polar("GND", "-15V") == polar("GND", "V_N5") == polar("GND", "V-") == polar("+3V3_VNA", "GND") == polar("+12V", "+5V") == polar("GND", "+12V", "C_0805") == polar("GND", "+12V", "CP_Elec", "100u NP") == "" and polar("GND", "+12V", "tantal:CASE_B") == polar("GND", "Net-(U1-X)") == "REVIEW"),
        ("rules: a rail that may be negative, one end of a balanced output, and a footprint of another library make a question at most", all(polar(*a) != "VIOLATION" for a in (("AMP_OUT-", "EXT_SPK+"), ("ISENSE-", "+5V"), ("GND", "VOFF"), ("GND", "V-12V"), *((x, "GND") for x in ("OUT1_MINUS", "CELL2_MINUS", "DRV-", "INV-")), *(("GND", x) for x in ("AVEE", "VEEA", "AVNEG", "ANA_N15V", "MINUS_12V", "N_12V", "15VN")), ("GND", "VBIAS"), ("GND", "VAUX_N"), ("GND", "M15V"), ("-5V", "V15_MINUS"), ("GND", "+12V", "x:CP_Elec")))
         and polar("GND", "+12V", value="100uF BP") == "" and polar("GND", "+12V", value="100uF_NP") == polar("M1_24V", "GND") == "" and polar("V15_MINUS", "GND") == polar("GND", "VOUT") == "REVIEW" and polar("VEE", "GND") == polar("GND", "+5V_USB") == polar("GND", "VIN") == "VIOLATION"),
        ("rules: a capacitor between two rails with declared voltages is compared by them", polar_rails("+5V", "+12V") and not polar_rails("+12V", "+5V") and not polar_rails("ZERO", "GND")
         and not polar_rails("+24V", "+5V") and not polar_rails("-5V", "-15V") and not polar_rails("VDD_CORE", "+0V5") and polar_rails("AC_OUT", "+12V") and polar_rails("-15V", "GND") and polar_rails("BELOW", "GND") and not polar_rails("AC_OUT", "GND") and polar_rails("GND", "+3V3") and polar_rails("-15V", "+5V")),
        ("rules: the name of the pin tells + and -, not its number", polar("GND", "+12V", pins=("Cathode", "Anode")) == "" and polar("GND", "+12V", pins=("-", "+")) == "" and polar("+12V", "GND", pins=("-", "+")) == "VIOLATION"),
        ("rules: crossed SPI is found by the name of the net, by the other chip, and by the port of an STM32", spi("SDO", "SDI") == "" and spi("SDI", "SDO") == "VIOLATION" and spi("MOSI", "MISO", a="N1", b="N2") == "VIOLATION" and spi("MISO", "MOSI", a="N1", b="N2") == ""
         and "VIOLATION [spi-crossed] U1" in spi_ports("STM32G431", "PA7", "PA6") and "spi-crossed" not in spi_ports("STM32G431", "PA6", "PA7") and "REVIEW [spi-crossed] U1" in spi_ports("STM32H743", "PA7", "PA6")),
        ("rules: one line alone, a master whose SDO drives MOSI, and three-wire SPI are no violation", spi("SDO", "SDO") == "REVIEW" and spi("SDI", "SDO", more="U2.9/RC5/bidirectional") == "" and "spi-crossed" not in rules(xml("sp3w", {"U1": "STM32G431", "U2": "ADC"}, {"SPI_MOSI": "U1.1/PA7 U2.1/SDI U2.2/SDO", "CS": "U1.3/PA4 U2.3/CS", "CK": "U1.5/PA5 U2.5/SCK"}))),
        ("rules: chips in a chain, audio data, a USB bridge, and amplifier outputs on analog pins are no crossed SPI", not any("VIOLATION [spi-crossed]" in spi_of(*a) for a in (
            ({"U1": "MCU", "U2": "DRV", "U3": "DRV", "U4": "DRV"}, {"A": "U2.1/SDO U3.2/SDI", "B": "U3.1/SDO U4.2/SDI", "C": "U2.3/CS U3.3/CS U4.3/CS U1.1/X"}),
            ({"U2": "TLV320", "U3": "ADAU1701"}, {"I2S_A": "U2.1/DOUT U3.2/DIN", "I2S_B": "U2.2/DIN U3.1/DOUT", "C": "U2.3/CS U3.3/CS"}),
            ({"U1": "CP2130", "J1": "H"}, {"SPI_MOSI": "U1.1/SDO J1.1", "SPI_MISO": "U1.2/SDI J1.2", "C": "U1.3/CS J1.3"}),
            ({"U1": "STM32G431", "U2": "DRV83"}, {"A": "U1.1/PA7 U2.1/CSA_SO", "B": "U1.2/PA6 U2.2/CSA_SI", "C": "U1.3/PA4 U2.3/nSCS"}),
            ({"U1": "STM32H743", "U2": "ADC"}, {"A": "U1.1/PA7 U2.1/SDO", "B": "U1.2/PA6 U2.2/SDI", "C": "U1.3/PA4 U2.3/CS"}),
            ({"U1": "ATMEGA", "U2": "MCP3008"}, {"SPI_MOSI": "U1.1/PB4(MISO) U2.1/DOUT", "SPI_MISO": "U1.2/PB3(MOSI) U2.2/DIN", "C": "U1.3/PB2 U2.3/CS"}),
            ({"U1": "STM32G431", "U2": "L6470", "U3": "L6470", "U4": "L6470"}, {"SPI_MOSI": "U1.1/PA7 U3.1/SDI,MOSI", "D1": "U2.1/SDI,MOSI U3.2/SDO,MISO", "D2": "U2.2/SDO,MISO U4.1/SDI,MOSI", "SPI_MISO": "U1.2/PA6 U4.2/SDO,MISO", "C": "U2.3/CS U3.3/CS U4.3/CS"}),
            ({"U1": "STM32H743", "U2": "ADC", "R1": "33", "R2": "33"}, {"N1": "U1.1/PA7 R1.1", "SPI_MOSI": "R1.2 U2.1/SDO", "N2": "U1.2/PA6 R2.1", "SPI_MISO": "R2.2 U2.2/SDI", "C": "U1.3/PA4 U2.3/CS"}),
            ({"U1": "STM32G431", "U2": "ADC", "R1": "33", "R2": "33"}, {"SPI_MISO": "U1.1/PA7 R1.1", "N1": "R1.2 U2.1/SDI", "SPI_MOSI": "U1.2/PA6 R2.1", "N2": "R2.2 U2.2/SDO", "C": "U1.3/PA4 U2.3/CS"}),
            ({"U1": "STM32G431", "J1": "H", "J2": "H"}, {"SPI1_MISO": "U1.1/PA7 J1.1", "SPI2_MOSI": "U1.2/PB14 J2.1"}),
            ({"U2": "ADuM3154", "U3": "ADC"}, {"ISO_MOSI": "U2.1/SO U3.1/SDI", "ISO_MISO": "U2.2/SI U3.2/SDO", "C": "U2.3/CS U3.3/CS"}),
            ({"U1": "FT4222", "U2": "ADC"}, {"SPI_MISO": "U1.1/MOSI U2.1/SDI", "SPI_MOSI": "U1.2/MISO U2.2/SDO", "C": "U1.3/X U2.3/CS"}),
            ({"U1": "STM32G431", "U2": "CODEC"}, {"I2S2_A": "U1.1/PB14 U2.1/SDI", "I2S2_B": "U1.2/PB15 U2.2/SDO", "C": "U1.3/PA4 U2.3/CS"}),
            ({"U1": "MCU", "U2": "ADS1256"}, {"PICO_RX": "U1.1/X U2.1/SDO", "HOST_MISO": "U1.2/Y U2.2/SDI", "C": "U1.3/Z U2.3/CS"})))),
        ("rules: crossed SPI is found behind a resistor, on a Pico, and at a chip whose select pin is called CS_N", "VIOLATION [spi-crossed] U2" in spi_of({"U1": "MCU", "U2": "ADC", "R1": "33"}, {"SPI_MISO": "U1.1/X R1.1", "N": "R1.2 U2.1/SDI", "SPI_MOSI": "U1.2/Y U2.2/SDO", "C": "U1.3/Z U2.3/CS_N"})
         and "VIOLATION [spi-crossed] U2" in spi_of({"U1": "MCU", "U2": "ADC"}, {"PICO_MISO": "U1.1/X U2.1/SDI", "PICO_MOSI": "U1.2/Y U2.2/SDO", "C": "U1.3/Z U2.3/CS"}) and "VIOLATION [spi-crossed] U2" in spi_of({"U1": "STM32G431", "U2": "ADC"}, {"A": "U1.1/PA7 U2.1/SDO", "B": "U1.2/TIM3_CH1,PA6 U2.2/SDI", "C": "U1.3/PA4 U2.3/CS"})
         and "VIOLATION [spi-crossed] U2" in spi_of({"U1": "STM32G431", "U2": "ADC", "R1": "33", "R2": "33"}, {"N1": "U1.1/PA7 R1.1", "A": "R1.2 U2.1/SDO", "N2": "U1.2/PA6 R2.1", "B": "R2.2 U2.2/SDI", "C": "U1.3/PA4 U2.3/CS"})),
        ("rules: port numbers on a flash chip, and a port expander or clamp with IO0 to IO3, are no crossed data lines", "spi-crossed" not in spi_of({"U1": "MCU", "U2": "W25Q"}, {"SPI_MOSI": "U1.1/A U2.5/DI(IO0)", "SPI_MISO": "U1.2/B U2.2/DO(IO1)", "MCU_PD0": "U1.3/C U2.3/WP(IO2)", "MCU_PD1": "U1.4/D U2.7/HOLD(IO3)", "C": "U1.5/E U2.1/CS"})
         + spi_of({"U1": "MCU", "U5": "PCA9536"}, {f"Q_D{3 - k}": f"U5.{k + 1}/IO{k} U1.{k + 1}/X{k}" for k in range(4)})
         + spi_of({"U1": "MCU", "U2": "SDRAM"}, {**{f"FMC_D{(3 - k) if k < 4 else k}": f"U2.{k + 1}/DQ{k} U1.{k + 1}/X{k}" for k in range(16)}, **{f"A{k}": f"U2.{k + 20}/A{k}" for k in range(10)}, "C": "U1.50/E U2.50/CS"})),
        ("rules: data lines of a flash chip that changed places are found by their numbers", "VIOLATION [spi-crossed] U2" in flash("1", "0") and "spi-crossed" not in flash("0", "1") + flash("7", "1")),
        ("rules: when the port and the chip agree and only the net is misnamed, that is a question", (lambda o: "REVIEW [spi-names]" in o and "spi-crossed" not in o)(rules(xml("spnm", {"U1": "STM32G431", "U2": "ADC"}, {"SPI_MISO": "U1.1/PA7 U2.1/SDI", "SPI_MOSI": "U1.2/PA6 U2.2/SDO", "CS": "U1.3/PA4 U2.3/CS", "CK": "U1.5/PA5 U2.5/SCK"})))),
        ("decoupling: a crystal beside its chip passes, 15 mm away is a question, 30 mm a violation, also behind a resistor; an oscillator may be anywhere", crystal(4) == "" and crystal(15) == "REVIEW" and crystal(30) == crystal(30, through=True) == "VIOLATION" and crystal(30, value="25MHz oscillator") == ""
         and crystal(30, value="ECS_2520MV", far="+3V3") == crystal(30, value="ECS_2520MV", far="AVDD") == crystal(30, value="CAN_HDR", ref="X1") == "" and crystal(30, value="12MHz", ref="X1") == crystal(30, bias=True) == "VIOLATION"),
        ("rules: NRST of an STM32 with its capacitor is complete, on another chip it is a question, without anything a violation", "floating-control" not in rules(xml("rs1", {"U1": "STM32F030", "C1": "100n"}, {"R": "U1.1/NRST/input C1.1"}))
         and "REVIEW [floating-control]" in rules(xml("rs2", {"U1": "XYZ", "C1": "100n"}, {"R": "U1.1/RST/input C1.1"})) and "VIOLATION [floating-control]" in rules(xml("rs3", {"U1": "XYZ"}, {"R": "U1.1/RST/input"}))),
        ("rules: a regulator buffered against the negative bus rides on it, its ground on a live rail stays a fault", "supply-pin" not in rules(xml("rd1", {"U1": "LDO", "C1": "1u", "U2": "X"}, {"HV_DCN": "U1.3/GND/power_in C1.2 U2.1/Z/power_in", "VISO": "U1.1/IN/power_in C1.1"}))
         and "[supply-pin] U1" in rules(xml("rd2", {"U1": "LDO", "C1": "1u", "U2": "X"}, {"VBAT": "U1.3/GND/power_in C1.2 U2.1/Z/power_in", "VISO": "U1.1/IN/power_in C1.1"}))),
        ("project scan: a parts list belongs to the board it is named after, else to the nearest one", (lambda o, a, b: o(Path("/p/A/fab/A_BOM.csv"), [a, b]) == [a] and o(Path("/p/B/fab/bom.csv"), [a, b]) == [b] and o(Path("/p/bom.csv"), [a, b]) == [a, b])(__import__("project_scan").owners, Path("/p/A/A.kicad_pcb"), Path("/p/B/B.kicad_pcb"))),
        ("one command: two versions of one board are not plugged into each other", "MATES" not in go("run_checks.py", folder("twins", {n: plug_part("J1", "GND", "+3V3", "SIG_A", "SIG_B", "SIG_C") + cap + res for n in ("full", "lite")}))[1]),
        ("draft: three half-bridges with shunts are one three-phase bridge, the clamp protects the driver too, a battery plug called U6 is an input, and a converter's own pair is no bridge", sketch_bridge()),
        ("draft: one bead is one block, also when it is reached from both sides", sketch_bead()),
        ("draft: three transistors in parallel on one phase are three half-bridges, two per phase on three phases two three-phase bridges", phases_of("par1", 3, 1) == ["half_bridge"] * 3 and phases_of("par3", 2, 3) == ["three_phase_bridge"] * 2 and phases_of("par2", 1, 2) == ["half_bridge"] * 2),
        ("graph: the network in front of a gate has no steady heat, a wrong pull-down has", gate_network()),
        ("graph: a buck with a diode instead of a lower transistor is calculated, its diode is judged for current and reverse voltage, and a wrong diode fails", diode_buck()),
        ("graph: an LED on a controller pin is calculated, a resistor in front of a gate has no steady heat, and '10u,50V' in the description is a rating", small_things()),
        ("graph: an input that only an optocoupler without pin types can drive is a question, NRST of an STM32 with its capacitor is none, an unused audio input on a capacitor neither", undriven_ok()),
        ("rules: a signal that meets ground in the plug is a violation, a detect pin is none", "a signal is held at ground" in plug("plsig", "GND", "+5V", "GND", "B") and "mate-ground" not in rules(xml("det1", {"J1": "H", "U1": "X"}, {"GND": "J1.1 U1.1/GND/power_in", "A": "J1.2", "PLUG_DET": "J1.3", "B": "J1.4"}), "--mate", xml("det2", {"J9": "H", "U3": "X"}, {"GND": "J9.1 J9.3 U3.1/GND/power_in", "A": "J9.2", "B": "J9.4"}), "J1:J9")),
        ("rules: a P channel whose gate resistor or clamp goes to the drain is reversed, one with both at the source is not, and a charger must not reach the battery through the body diode",
         all(("fet-reversed" in rules(xml(f"rev{k}", {"Q1": "AO3401A", part: value, "U1": "M"}, {"VIN": f"Q1.2/{a}/passive {part}.1", "LOAD": f"Q1.3/{b}/passive", "G": f"Q1.1/G/input {part}.2 U1.1/OUT/output"}))) == bad
             for k, (part, value, a, b, bad) in enumerate((("R1", "10k", "S", "D", False), ("R1", "10k", "D", "S", True), ("D1", "BZT52C12", "D", "S", True), ("D1", "BZT52C12", "S", "D", False))))
         and ["without control" in rules(xml(f"pp{k}", {"Q1": "AO3401A", "D4": "1N5819", "U1": "CHG", "R1": "47k"}, {"VBUS": "Q1.1/G/input D4.2/A U1.4/VDD/power_in R1.1", "VSYS": f"Q1.3/{a}/passive D4.1/K", "BATT": f"Q1.2/{b}/passive U1.3/VBAT/power_out", "GND": "R1.2 U1.2/VSS/power_in"})) for k, (a, b) in enumerate((("S", "D"), ("D", "S")))] == [False, True]),
        ("a file of a newer KiCad is named as such, an older or unnamed one is not", newer('(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0")', "9.0.0") == "10.0" and newer('(kicad_pcb (version 20241229) (generator_version "9.0")', "9.0.4") == "" and newer("(kicad_pcb (version 20221018) (generator pcbnew)", "9.0.0") == ""),
    ]


def test_ledger(d: Path) -> list[tuple[str, bool]]:
    """Pins that stay open, quotes that are not in the datasheet, and changes nobody planned."""
    def net(name: str, parts: dict[str, str], nets: dict[str, str]) -> str:
        body = "".join(f'<comp ref="{k}"><value>{v.split("@")[0]}</value><footprint>F</footprint><tstamps>{(v.split("@") + [k])[1]}</tstamps></comp>' for k, v in parts.items())
        rows = "".join(f'<net name="{n}">' + "".join(f'<node ref="{t.split(":")[0].split(".")[0]}" pin="{t.split(":")[0].split(".")[1]}" pinfunction="{(t.split(":") + [""])[1]}"/>' for t in pins.split()) + "</net>" for n, pins in nets.items())
        (d / f"{name}.xml").write_text(f"<export><components>{body}</components><nets>{rows}</nets></export>", encoding="utf-8")
        return str(d / f"{name}.xml")

    def go(*a: str) -> tuple[int, str]:
        c, o, e = run("ledger.py", *a)
        return (c, o) if "Traceback" not in e else (99, e)

    parts = {"U1": "REG", "R1": "10k", "R2": "1k", "C1": "1u", "Q1": "FET", "Q2": "FET", "R3": "10", "R4": "10"}
    nets = {"VIN": "U1.1:VIN C1.1 R1.1", "EN": "U1.2:EN R1.2", "GND": "U1.3:GND C1.2 R2.2", "OUT": "U1.4:OUT R2.1", "G1": "Q1.1:G R3.1", "G2": "Q2.1:G R4.1", "D1": "Q1.2:D", "D2": "Q2.2:D", "DRV": "R3.2 R4.2"}
    base = net("base", parts, nets)
    led = str(d / "led.json")
    start = go("draft", base, "--out", led)
    untouched, second = go("check", led, base), go("draft", base, "--out", led)
    texts = d / "texts"
    texts.mkdir()
    (texts / "errata.txt").write_text("Errata sheet of the chip, for all steps: the boot ROM drives EN high until reset ends", encoding="utf-8")
    (texts / "REG.txt").write_text("Absolute maximum\nVIN  –0.3 to 42 V\nEN rising threshold   1.25 V typical", encoding="utf-8")

    def filled(change=lambda p: None) -> str:
        data = json.loads((d / "led.json").read_text(encoding="utf-8"))
        for e in data["parts"].values():
            for p in e["pins"].values():
                p.update(status="ok", rule="as the datasheet asks")
        data["parts"]["U1"]["pins"]["2"].update(quote="EN rising threshold 1.25V", page=6)
        data["parts"]["U1"]["facts"] = [{"name": "vin_max", "value": 42, "page": 4, "quote": "VIN -0.3 to 42 V"}]
        change(data["parts"])
        (d / "f.json").write_text(json.dumps(data), encoding="utf-8")
        return str(d / "f.json")

    chk = lambda change=lambda p: None, xml=base, *a: go("check", filled(change), xml, "--texts", str(texts), *a)
    graph = lambda v: (d / "g.json").write_text(json.dumps({"nodes": {"U1": {"limits": {"vin_max": v, "iout_max": 1}}}}), encoding="utf-8") and str(d / "g.json")
    tolerant = str((d / "gt.json").write_text(json.dumps({"nodes": {"U1": {"pin_specs": {"EN": {"five_v_tolerant": True}}}}}), encoding="utf-8") and d / "gt.json")
    tol = lambda quote: chk(lambda p: p["U1"]["pins"]["2"].update(quote=quote), base, "--graph", tolerant)
    other_r = net("r1", {**parts, "R1": "100k"}, nets)
    moved = net("moved", parts, {**nets, "VIN": "U1.1:VIN C1.1", "EN": "U1.2:EN", "OUT": "U1.4:OUT R2.1 R1.1", "X": "R1.2"})
    renamed = net("ren", {**{k: v for k, v in parts.items() if k != "R1"}, "R9": "10k@R1"}, {**{k: v.replace("R1.", "R9.") for k, v in nets.items() if k != "OUT"}, "VOUT": nets["OUT"]})
    swapped_a, swapped_b = (net(f"sw{x}{y}", {**parts, "R1": f"10k@{x}", "R2": f"1k@{y}"} if x == "a" else {**parts, "R1": f"1k@{x}", "R2": f"10k@{y}"}, n) for x, y, n in (("a", "b", nets), ("b", "a", {**nets, "VIN": "U1.1:VIN C1.1 R2.1", "EN": "U1.2:EN R2.2", "GND": "U1.3:GND C1.2 R1.2", "OUT": "U1.4:OUT R1.1"})))
    added = net("added", {**parts, "R9": "1k"}, {**nets, "EN": nets["EN"] + " R9.1", "GND": nets["GND"] + " R9.2"})

    def channels(k: str, a: str) -> tuple[int, str]:
        xml = net(f"ch{k}", {"U1": "DUAL", "Q1": "FET", "Q2": "FET", "D1": "SS34", "D2": "SS34"}, {"O1": "U1.1:OUT1 Q1.1:G D1.1:K", "O2": f"U1.7:OUT2 Q2.1:G D2.{1 if k == 'K' else 2}:{k}", "GND": f"U1.4:GND D1.2:A D2.{2 if k == 'K' else 1}:{a} Q1.2:S Q2.2:S"})
        led3 = d / f"ch{k}.json"
        go("draft", xml, "--out", str(led3))
        data = json.loads(led3.read_text(encoding="utf-8"))
        data["parts"]["Q2"]["same_as"] = "Q1"
        led3.write_text(json.dumps(data), encoding="utf-8")
        return go("check", str(led3), xml)

    def accepted() -> bool:
        led2 = filled()
        before = Path(led2).read_text(encoding="utf-8")
        refused = go("accept", led2, other_r, "U1.2", "--because", "ok")[0] == 2 and go("accept", led2, other_r, "U1.2", "U1.99", "--because", "100k still pulls EN up")[0] == 2 and Path(led2).read_text(encoding="utf-8") == before
        open_before = go("check", led2, other_r, "--texts", str(texts))
        done = go("accept", led2, other_r, "U1.1", "U1.2", "--because", "100k still pulls EN above its threshold")
        return refused and open_before[0] == 2 and done[0] == 0 and "pins-changed" not in go("check", led2, other_r, "--texts", str(texts))[1]

    plan = lambda *items: (d / "plan.json").write_text(json.dumps({"changes": [{"id": str(k + 1), "why": "x", **i} for k, i in enumerate(items)]}), encoding="utf-8") and str(d / "plan.json")
    has = lambda got, rc, *needles: got[0] == rc and all(n in got[1] for n in needles)
    return [
        ("ledger: a new ledger holds every pin of every chip and transistor and is open, and it is never overwritten", has(start, 0, "3 part(s), 8 pin(s)") and has(untouched, 2, "U1 (REG): 4 of 4 pin(s) not read") and second[0] == 2),
        ("ledger: read pins with reasons and quotes that are in the text are complete", has(chk(), 0, "2 quote(s) found", "8 of 8 pin(s) read")),
        ("ledger: a chip pin with a reason and no quote is named, a diode or transistor pin is not", has(chk(), 0, "[no-quote] 3 chip pin(s)", "U1 1 (VIN), 3 (GND), 4 (OUT)")),
        ("ledger: one unread pin, one without a reason, one wrong pin", has(chk(lambda p: p["U1"]["pins"]["4"].update(status="open")), 2, "1 of 4 pin(s) not read: 4 (OUT)") and has(chk(lambda p: p["U1"]["pins"]["4"].update(rule=" ")), 2, "[no-reason]")
         and has(chk(lambda p: p["U1"]["pins"]["4"].update(status="wrong", rule="needs 10 uF")), 1, "[wrong-pin] U1.4 (OUT) on OUT: needs 10 uF")),
        ("ledger: an invented quote and a number that is not in its quote are violations", has(chk(lambda p: p["U1"]["pins"]["2"].update(quote="EN threshold 2.0 V")), 1, "[false-quote]") and has(chk(lambda p: p["U1"]["facts"][0].update(value=65)), 1, "[fact-not-in-quote]")
         and has(chk(lambda p: p["U1"]["facts"][0].update(quote="VIN up to 42 V")), 1, "[false-quote]") and has(go("check", filled(), base), 2, "[quotes-not-checked] 2 quote(s)")),
        ("ledger: a quote may skip words with '...' but not change their order", has(chk(lambda p: p["U1"]["pins"]["2"].update(quote="EN rising ... 1.25 V")), 0) and has(chk(lambda p: p["U1"]["pins"]["2"].update(quote="1.25 V ... EN rising")), 1, "[false-quote]")),
        ("ledger: a resistor that changed beside a pin opens that pin again, and only the pins it touches", has(chk(xml=other_r), 2, "[pins-changed] U1", "R1.2=100k") and "4 (OUT)" not in next(x for x in chk(xml=other_r)[1].splitlines() if "[pins-changed] U1" in x)),
        ("ledger: same_as holds for two FETs with equal parts around them, and breaks with another gate resistor",
         has(chk(lambda p: p["Q2"].update(same_as="Q1")), 0) and has(chk(lambda p: p["Q2"].update(same_as="Q1"), net("r4", {**parts, "R4": "100"}, nets)), 1, "[same-as] Q2 is not wired like Q1", "R=100") and has(chk(lambda p: p["Q2"].update(same_as="U1")), 1, "different parts")),
        ("ledger: the two channels of one driver are twins, a part turned the other way round is none",
         "same-as" not in channels("K", "A")[1] and has(channels("A", "K"), 1, "[same-as] Q2 is not wired like Q1")),
        ("ledger: a limit in the board graph that differs from its quoted fact is a violation, one without a fact is counted", has(chk(lambda p: None, base, "--graph", graph(60)), 1, "calculates with 60, the quoted fact is 42") and has(chk(lambda p: None, base, "--graph", graph(42)), 0, "1 of 2 limits", "U1.iout_max")),
        ("ledger: a netlist without pins, a ledger that is no object, and a twin that is itself a copy are refused",
         go("draft", net("nopins", {"U1": "X"}, {}), "--out", str(d / "n.json"))[0] == 2 and go("check", str((d / "bad.json").write_text('{"parts": []}', encoding="utf-8") and d / "bad.json"), base)[0] == 2
         and has(chk(lambda p: (p["Q2"].update(same_as="Q1"), p["Q1"].update(same_as="Q2"))), 2, "[same-as]") and has(chk(lambda p: p["Q2"].update(same_as="Q9")), 2, "[same-as]")),
        ("ledger: a fact in millivolts may be quoted in volts, other numbers may not", (lambda m: m.has_number(1250, "1.25 V") and m.has_number([0.985, 1.015], "0.985 1 1.015") and not m.has_number(125, "1.25 V") and not m.has_number([1.0, 9.0], "1.0") and not m.has_number("x", "x"))(__import__("ledger"))),
        ("ledger: a pin called 5 V tolerant without a quote is named, one whose quote says TT is wrong, FT is fine",
         has(chk(lambda p: p["U1"]["pins"]["2"].update(quote=""), base, "--graph", tolerant), 2, "[tolerance-without-quote] 1 pin(s)", "U1.EN") and has(chk(lambda p: p["U1"]["pins"]["2"].update(quote="18 EN I/O TT_a"), base, "--graph", tolerant), 1, "[not-tolerant] U1.EN")
         and "toleran" not in chk(lambda p: p["U1"]["pins"]["2"].update(quote="18 EN I/O FT_a"), base, "--graph", tolerant)[1]),
        ("ledger: a number counts with its sign and in the unit that the name of the fact promises",
         (lambda h: h(-12, "V_GS max -12 V") and not h(-12, "V_GS max 12 V") and not h(50, "50 uA", "i_max_a") and h(50, "50 A", "i_max_a") and h(0.05, "50 mA", "i_max_a") and h(35, "35 mOhm", "rds_hot_mohm") and not h(35, "35 Ohm", "rds_hot_mohm") and h(725, "RDSON at 100mA 0.725", "rds_hs_mohm")
          and h(725, "RDSON at 100 mA 0.725", "rds_hs_mohm") and h(35, "35 mOhm", "rds_mohm_max") and not h(50, "50 Hz", "i_max_a") and not h(0.042, "VIN max at 10 mA: 42", "vin_max") and h(50, "Leakage 25 50 uA", "i_leak_ua")
          and h(42, "VIN max (10 V/us): 42", "vin_v_max") and h(42, "VIN max (10 V/us): 42", "vin_max") and h(725, "RDSON at 100  mA 0.725", "rds_hs_mohm") and not h(15000, "Supply current (mA) at TA = 25 °C: 15", "i_q_ma") and h(15, "Supply current (mA) at TA = 25 °C: 15", "i_q_ma")
          and not h(0.042, "VIN max (10 V/ms): 42", "vin_v_max") and not h(-40, "Operating range 25-40 V", "v_min_v") and h(-40, "Operating range -40 to 25 V", "v_min_v"))(__import__("ledger").has_number)),
        ("ledger: 'not 5 V tolerant' is no proof of tolerance, and a case temperature TC is no pin type",
         has(tol("PA0: not 5 V tolerant, max VDD + 0.3 V"), 1, "[not-tolerant] U1.EN") and not re.search(r"not-tolerant|tolerance-without", tol("5 V tolerant I/O (TC = 25 C)")[1]) and has(tol("EN I/O TC"), 1, "[not-tolerant] U1.EN")
         and all(has(tol(q), 1, "[not-tolerant] U1.EN") for q in ("PA0: Not 5 V, max VDD + 0.3 V", "NON-5V I/O", "is not rated 5 V tolerant")) and not any("not-tolerant" in tol(q)[1] for q in ("No pull-up, 5 V tolerant", "5 V tolerant, TC <= 85 C", "FT, TC: 25 C"))),
        ("ledger: a few words on a scanned page are a watermark, not a text", (lambda m: not m.readable("Copyright 2024 Texas Instruments Incorporated Confidential") and m.readable("one two three four five six", 5))(__import__("ledger"))),
        ("ledger: a pull-up and a pull-down make no twins, two gate resistors from different outputs do",
         has(chk(lambda p: p["Q2"].update(same_as="Q1"), net("pulls", {**parts, "R5": "10k", "R6": "10k"}, {**nets, "G1": nets["G1"] + " R5.1", "G2": nets["G2"] + " R6.1", "GND": nets["GND"] + " R5.2", "+5V": "R6.2"})), 1, "[same-as] Q2 is not wired like Q1")
         and all("same-as" in chk(lambda p: p["Q2"].update(same_as="Q1"), net(f"rail{v}", parts, {**nets, "DRV": "R3.2", v: "R4.2"}))[1] for v in ("VBAT", "24V", "3V3", "VSYS"))
         and "same-as" not in chk(lambda p: p["Q2"].update(same_as="Q1"), net("gates", parts, {**nets, "DRV": "R3.2", "DRV2": "R4.2"}))[1]),
        ("ledger: quotes of several pieces go on after the piece before, and a fact with a doubtful entry is refused",
         (lambda m: m.has_quote("A 1 ... B 2 ... C 3", m.plain("A 1 x B 2 y C 3")) and not m.has_quote("A 12 ... 2 B", m.plain("A 12 B")) and not m.has_quote("", "text") and m.has_quote("A ... B ... C", m.plain("A x B " + "y" * 250 + " B " + "z" * 250 + " C")) and not m.has_quote("A ... B ... C", m.plain("A x C y B")) and m.has_quote("rise 5 ... 7", m.plain("rise 5 none " + "x" * 900 + " rise 5 max 7")))(__import__("ledger"))
         and has(chk(lambda p: p["U1"]["facts"].append({"name": "i", "value": None, "quote": "x"})), 1, "[fact-not-in-quote]") and go("check", str((d / "nop.json").write_text('{"parts": {}}', encoding="utf-8") and d / "nop.json"), base)[0] == 2),
        ("ledger: what lies beside a pin on a large net or on ground is only its name, and a three-terminal part has no far end",
         (lambda n: n.beside("U1", "3") == "GND" and n.beside("U1", "1") == "C1.1=1u to GND, R1.1=10k to EN" and n.beside("R3", "1") == "Q1.1=FET" and n.beside("U1", "9", True) == "BIG")(__import__("ledger").Nets(net("big", {**parts, **{f"C{k}": "1u" for k in range(2, 30)}}, {**nets, "BIG": "U1.9:X " + " ".join(f"C{k}.1" for k in range(2, 30))})))),
        ("ledger: two pieces of one quote must stand near each other", (lambda m: m.has_quote("EN rising ... 1.25", m.plain("EN rising threshold 1.25 V")) and not m.has_quote("EN rising ... 1.25", m.plain("EN rising " + "x" * 900 + " 1.25 V")))(__import__("ledger"))),
        ("ledger: a quote may come from another document, and is looked up there",
         has(chk(lambda p: p["U1"]["pins"]["2"].update(quote="ROM drives EN high", source="errata.pdf")), 0, "2 quote(s) found") and has(chk(lambda p: p["U1"]["pins"]["2"].update(quote="ROM drives EN high")), 1, "[false-quote]")),
        ("ledger: a pull-up that became a pull-down opens the pin, although value and part are the same", has(chk(xml=net("flip", parts, {**nets, "VIN": "U1.1:VIN C1.1", "GND": nets["GND"] + " R1.1"})), 2, "[pins-changed] U1", "10k to GND")),
        ("ledger: a resistor may hold quoted limits without having its pins read", has(chk(lambda p: p.update(R1={"value": "10k", "footprint": "F", "pins": {}, "facts": [{"name": "p_max_w", "value": 1, "quote": ""}]})), 2, "[fact-without-quote] R1") and "part-gone" not in chk(lambda p: p.update(R1={"value": "10k", "footprint": "F", "pins": {}, "facts": [{"name": "p_max_w", "value": 1, "quote": ""}]}))[1]),
        ("ledger accept: a reopened pin is closed with a reason; without one, or for an unknown pin, nothing is written", accepted()),
        ("ledger diff: two parts that swapped numbers are no change, another pin name in the symbol is one",
         has(go("diff", swapped_a, swapped_b), 0, "R1 is now R2", "R2 is now R1", "0 change(s)") and has(go("diff", base, net("pinname", parts, {**nets, "EN": "U1.2:SYNC R1.2"})), 2, "U1.2 is called SYNC in the symbol, was EN")),
        ("ledger diff: a plan says the value and net it expects, and names nothing that did not happen",
         has(go("diff", base, other_r, "--plan", plan({"parts": ["R1"], "expect": {"R1": "100k", "R1.2": "EN"}})), 0) and has(go("diff", base, other_r, "--plan", plan({"parts": ["R1"], "expect": {"R1": "47k"}})), 1, "[not-as-planned]", "R1 should be 47k and is 100k")
         and has(go("diff", base, other_r, "--plan", plan({"parts": ["R1", "R2"]})), 1, "[not-done]", "nothing happened to R2")
         and has(go("diff", base, added, "--plan", plan({"parts": ["R9"]})), 0, "[value-not-planned]") and "value-not-planned" not in go("diff", base, added, "--plan", plan({"parts": ["R9"], "expect": {"R9": "1k", "R9.2": "GND"}}))[1]),
        ("ledger diff: an expected value with a slash is compared as a whole, and a value alone does not say where a new part goes",
         has(go("diff", base, net("slash", {**parts, "R1": "10k/1%"}, nets), "--plan", plan({"parts": ["R1"], "expect": {"R1": "10k/1%"}})), 0) and "value-not-planned" in go("diff", base, added, "--plan", plan({"parts": ["R9"], "expect": {"R9": "1k"}}))[1]),
        ("ledger diff: nothing changed, and a new net name or part number is no change", has(go("diff", base, base), 0, "0 change(s)") and has(go("diff", base, renamed), 0, "R1 is now R9", "net OUT is now VOUT, same pins", "0 change(s)")),
        ("ledger diff: another value and a moved resistor are found pin by pin", has(go("diff", base, other_r), 2, "R1 value: 10k -> 100k") and has(go("diff", base, moved), 2, "R1.1 (-) moved from VIN to OUT", "R1.2 (-) moved from EN to X")),
        ("ledger diff: every change needs a plan and every plan its change", has(go("diff", base, other_r, "--plan", plan({"parts": ["R1"]})), 0, "[planned]") and has(go("diff", base, other_r, "--plan", plan({"parts": ["R2"]})), 1, "[unplanned] R1 value", "[not-done] planned change 1")
         and has(go("diff", base, moved, "--plan", plan({"pins": ["R1.*"]})), 0) and go("diff", base, moved, "--plan", plan({"pins": ["R1.1"], "why": ""}))[0] == 2),
    ]


def test_netlist_rules(d: Path) -> list[tuple[str, bool]]:
    lib = {"QP": ' <libsource part="AO3401A" description="P-Channel MOSFET"/>'}

    def net(name: str, parts: dict[str, str], nets: dict[str, str]) -> str:
        """nets: name -> 'REF.PIN[/FUNC[/TYPE]] ...'"""
        comps = "".join(f'<comp ref="{r}"><value>{v}</value><footprint>{"Package_SO:SOIC-8" if r[0] == "Q" else "X:Y"}</footprint>{lib.get(r[:2], "")}</comp>' for r, v in parts.items())
        body = ""
        for n, nodes in nets.items():
            body += f'<net name="{n}">'
            for t in nodes.split():
                p, *rest = t.split("/")
                fn, ty = (rest + ["", ""])[:2]
                fn = fn.replace("|", "/")
                ref, pin = p.split(".")
                body += f'<node ref="{ref}" pin="{pin}" pinfunction="{fn}" pintype="{ty or "passive"}"/>'
            body += "</net>"
        f = d / f"nr_{name}.xml"
        f.write_text(f"<export><components>{comps}</components><nets>{body}</nets></export>", encoding="utf-8")
        return str(f)

    def chk(rc_exp: int, needle: str, *a: str) -> bool:
        c, o, e = run("netlist_rules.py", *a)
        return c == rc_exp and needle in o + e and "Traceback" not in e

    held = lambda pins: run("netlist_rules.py", net(f"held{abs(hash(pins))}", {"U1": "MCU", "U2": "XCVR", "R1": "10k", **({"TP1": "TP"} if "TP1" in pins else {}), **({"C1": "1n"} if "C1" in pins else {}), **({"U3": "GATE"} if "U3" in pins else {})}, {"CTL": f"U1.1/PA1/bidirectional {pins}", "GND": "R1.2 U2.5/GND/power_in"}))[1]
    surge = lambda rng: run("netlist_rules.py", net("surge", {"D1": "SMAJ33CA", "C1": "1uF 50V", "J1": "x"}, {"V24": "J1.1 D1.1 C1.1", "GND": "J1.2 D1.2 C1.2"}), "--rails", str((d / "sg.json").write_text('{"V24": %s}' % rng, encoding="utf-8") and d / "sg.json"))[1]

    def pinout(order: str, package: str) -> tuple[int, str]:
        f = Path(net(f"pin{order}{package}", {"Q1": "X", "J1": "x"}, {f"N{k}": f"Q1.{k}/{fn} J1.{k}" for k, fn in enumerate(order, 1)}))
        f.write_text(f.read_text(encoding="utf-8").replace("Package_SO:SOIC-8", f"Package_TO:{package}"), encoding="utf-8")
        c, o, _ = run("netlist_rules.py", str(f))
        return c, next((t for t in ("pad 2 is the tab", "pad 3 of a three-pin SOT-23") if t in o), "")

    series = lambda pull: run("netlist_rules.py", net(f"ser{len(pull)}", {"U1": "MCU", "U2": "XCVR", "R1": "100", "R2": "10k"}, {"A": "U1.1/PA1/bidirectional R1.1", "B": "R1.2 U2.2/STB/input" + pull, "GND": "U2.5/GND/power_in U1.9/GND/power_in" + (" R2.2" if pull else "")}))[1]

    def sot(order: str) -> str:
        f = Path(net(f"sot{order}", {"Q1": "X", "J1": "x"}, {f"N{k}": f"Q1.{k}/{fn} J1.{k}" for k, fn in enumerate(order, 1)}))
        f.write_text(f.read_text(encoding="utf-8").replace("Package_SO:SOIC-8", "Package_TO_SOT_SMD:SOT-23"), encoding="utf-8")
        return run("netlist_rules.py", str(f))[1]

    def tab(order: str) -> bool:
        f = Path(net(f"tab{order}", {"Q1": "X", "J1": "x"}, {f"N{k}": f"Q1.{k}/{fn} J1.{k}" for k, fn in enumerate(order, 1)}))
        f.write_text(f.read_text(encoding="utf-8").replace("Package_SO:SOIC-8", "Package_TO:TO-252-3_TabPin2"), encoding="utf-8")
        return "pad 1 of TO-252-3_TabPin2 is the source" in run("netlist_rules.py", str(f))[1]

    rails = d / "nr_rails.json"
    rails.write_text(json.dumps({"VBUS": [0, 60], "\\+3V3": [0, 3.6]}), encoding="utf-8")
    bom = d / "nr_bom.csv"
    bom.write_text("Designator,Description\nC1,2.2uF 100V X7R\n", encoding="utf-8")
    rl = ("--rails", str(rails))
    fet = {"Q1": "AO4292", "R1": "330", "R2": "10k", "D1": "SS510", "J1": "OUT", "U1": "DRV"}

    def low_side(k: str, a: str, r2: str = "10k", **drop: bool) -> tuple[dict, dict]:
        parts = {**fet, "R2": r2}
        nets = {"VBUS": f"D1.{k} J1.2 U1.8/VCC/power_in", "/SW": f"Q1.5/D D1.{a} J1.1", "G": "Q1.4/G R1.2" + (" R2.1" if r2 != "none" else ""), "DRV": "R1.1 U1.1/OUT/output",
                "GND": "Q1.1/S U1.4/GND/power_in" + (" R2.2" if r2 != "none" else "")}
        if r2 == "none":
            parts.pop("R2")
        return parts, nets

    ok = net("ok", *low_side("1/K", "2/A"))
    i2c = lambda n, r="4.7k", swap=False: net(n, {"U1": "EXP", "R1": r, "R2": r}, {"+3V3": "U1.9/VDD/power_in R1.1 R2.1", "/I2C_SCL": f"R1.2 U1.{'2/SDA' if swap else '1/SCL'}", "/I2C_SDA": f"R2.2 U1.{'1/SCL' if swap else '2/SDA'}"})
    half = net("half", {"U1": "EXP", "J1": "MB"}, {"+3V3": "U1.9/VDD/power_in J1.1", "/M_SCL": "U1.1/SCL J1.2", "/M_SDA": "U1.2/SDA J1.3"})
    mate = lambda n, r: net(n, {"J5": "DB", "U2": "MCU", "R1": r, "R2": r}, {"+3V3": "J5.1 R1.1 R2.1 U2.1/VDD/power_in", "/SCL": "J5.2 R1.2", "/SDA": "J5.3 R2.2"})
    four = lambda n, odd: net(n, {**{f"Q{i}": "AO4292" for i in range(1, 5)}, **{f"R{i}": "10k" for i in range(1, 5)}}, {**{f"G{i}": f"Q{i}.4/G R{i}.1" for i in range(1, 5)}, "GND": " ".join(f"Q{i}.1/S" + ("" if i == odd else f" R{i}.2") for i in range(1, 5))})
    capn = lambda v: net(f"cap{v}".replace(" ", "_").replace(".", "p"), {"C1": v}, {"VBUS": "C1.1", "GND": "C1.2"})
    usb = lambda v: net(f"usb{v}", {"J1": "USB-C", "R1": v, "R2": "5.1k"}, {"CC1": "J1.A5/CC1 R1.1", "CC2": "J1.B5/CC2 R2.1", "GND": "R1.2 R2.2 J1.A1/GND"})
    reg = lambda r3, c1=True: net(f"reg{r3}{c1}", {"U3": "BUCK", "R3": r3, "R4": "10k", **({"C1": "100nF"} if c1 else {})}, {"+3V3": "R3.1", "FB": "R3.2 R4.1 U3.4/VFB/input", "GND": "R4.2 U3.1/GND/power_in", "SW": "U3.2/SW/output" + (" C1.2" if c1 else ""), "BST": "U3.6/VBST" + (" C1.1" if c1 else "")})
    return [
        ("rules: correct low-side switch is clean", chk(0, "0 violations", ok) and "REVIEW" not in run("netlist_rules.py", ok)[1]),
        ("rules: coverage is stated without rails", chk(0, "voltage limits NOT checked", ok)),
        ("rules: reversed flyback diode", chk(1, "[flyback-reversed] D1", net("fly", *low_side("2/A", "1/K")))),
        ("rules: the reference implied by a divider uses the middle of the rail (3.3 V over 23k and 10k is 1.00 V)", "V_ref about 1.00 V" in run("netlist_rules.py", net("vref", {"U1": "REG", "R1": "23k", "R2": "10k", "J1": "x"}, {"V33": "U1.1/OUT R1.1 J1.1", "FB": "U1.2/FB/input R1.2 R2.1", "GND": "U1.3/GND/power_in R2.2 J1.2"}), "--rails", str((d / "vr.json").write_text('{"V33": [3.2, 3.4]}', encoding="utf-8") and d / "vr.json"))[1]),
        ("rules: DE and RE joined and held by nothing but the controller float in between during reset; a resistor settles it, a lone STB is a question to the datasheet",
         "DE and RE are joined" in held("U2.2/~{RE}/input U2.3/DE/input") and "reset-level" not in held("U2.2/~{RE}/input U2.3/DE/input R1.1") and "only U1 drives STB" in held("U2.2/STB/input") and "reset-level" not in held("U2.2/RXD/input")),
        ("rules: a test point or a series resistor does not hold a line in reset, a pull behind the series resistor does, an output drives it",
         all("reset-level" in held(x) for x in ("U2.2/STB/input TP1.1", "U2.2/~{RE}/input U2.3/DE/input C1.1")) and "reset-level" in series("") and "reset-level" not in series(" R2.1") and "reset-level" not in held("U2.2/STB/input U3.1/Q/output")),
        ("rules: controller pins that switch something on are listed once for the boot chapter, a clock line is not",
         (lambda o: o.count("[boot-pins]") == 1 and "PA6 (EN3 to U8)" in o and "PB0 (DRV to Q1)" in o and "PA5" not in o)(run("netlist_rules.py", net("boot", {"U4": "STM32", "U8": "HSD", "Q1": "AO4292", "R1": "1k", "R2": "10k", "U9": "FLASH"}, {"EN3": "U4.1/PA6/bidirectional U8.1/IN1/input", "DRV": "U4.2/PB0/bidirectional R1.1", "G": "R1.2 Q1.4/G R2.1", "CLK": "U4.3/PA5/bidirectional U9.1/SCK/input", "GND": "R2.2 Q1.1/S U4.5/VSS/power_in U8.4/GND/power_in U9.4/GND/power_in", "D": "Q1.5/D U8.5/X"}))[1])),
        ("rules: the pins of dual transistors and names with two functions count as switching pins too",
         (lambda o: all(x in o for x in ("PA0 (N0 to Q1)", "PA1 (N1 to U2)", "PA2 (N2 to U2)", "PA3 (N3 to U2)", "PA4 (N4 to U2)")))(run("netlist_rules.py", net("boot2", {"U1": "MCU", "Q1": "DUAL", "U2": "BUCK"},
             {f"N{k}": f"U1.{k + 1}/PA{k}/bidirectional {to}/input" for k, to in enumerate(("Q1.1/G1", "U2.1/EN|UVLO", "U2.2/nEN", "U2.3/SHDN_N", "U2.4/IN1|PWM"))}))[1])),
        ("rules: the emitter on pad 1 of a SOT-23 is a question, the base there is not", "pad 1 of SOT-23 is the emitter" in sot("EBC") and "package-pinout" not in sot("BEC")),
        ("rules: source on pad 1 and gate on pad 2 of a SOT-23 is a question, gate on 1 and source on 2 is not", "pad 1 of SOT-23 is the source" in sot("SGD") and "package-pinout" not in sot("GSD")),
        ("rules: a CC pull-up of no known value, a divider on a capacitor, and a bad --mate argument", chk(1, "neither Rd nor a standard Rp", net("cc_rp", {"J1": "USB-C", "R1": "150k"}, {"CC1": "J1.A5/CC1 R1.1", "+5V": "R1.2"}))
         and "on C1: " not in run("netlist_rules.py", net("dv", {"C1": "1uF 50V", "R1": "10k", "R2": "10k"}, {"VBUS": "R1.1", "M": "R1.2 R2.1 C1.1", "GND": "R2.2 C1.2"}), *rl)[1] and chk(0, "1/1 checked", net("dv2", {"C1": "1uF 50V", "R1": "10k", "R2": "10k"}, {"VBUS": "R1.1", "M": "R1.2 R2.1 C1.1", "GND": "R2.2 C1.2"}), *rl)
         and chk(1, "cap-voltage] C1: 60.0 V", net("dv3", {"C1": "1uF 50V", "R1": "10k"}, {"VBUS": "R1.1 C1.1", "GND": "C1.2 R1.2"}), *rl) and chk(2, "--mate needs", ok, "--mate", ok)),
        ("rules: I2C pulls to a rail without a plus sign count, a single DE pin is no joined pair, and an SCL net on a connector needs no pull here",
         chk(0, "0 violations", net("i2c_v", {"U1": "EXP", "R1": "4.7k", "R2": "4.7k"}, {"VCC": "U1.9/VDD/power_in R1.1 R2.1", "/I2C_SCL": "R1.2 U1.1/SCL", "/I2C_SDA": "R2.2 U1.2/SDA"})) and "DE and RE are joined" not in held("U2.3/DE/input")),
        ("rules: a resistor pack whose pin names do not tell the pairs is named", "[pack-not-read] RN1" in run("netlist_rules.py", net("packq", {"U1": "MCU", "RN1": "4x10k"}, {f"N{k}": f"U1.{k}/PA{k}/bidirectional RN1.{k}" for k in range(1, 9)}))[1]),
        ("rules: source on pad 1 of a tab package is a question, gate there is not", tab("SDG") and not tab("GDS")),
        ("rules: the resistors of a pack count one by one: an enable pin behind R2 of RN1 is not floating, behind nothing it is",
         "floating-control" not in run("netlist_rules.py", net("pack", {"U1": "MCU", "U2": "REG", "RN1": "4x10k"}, {"G1": "U1.1/PA0/bidirectional RN1.2/R2.1", "E1": "U2.1/EN/input RN1.7/R2.2", "N1": "RN1.1/R1.1 U1.2", "N2": "RN1.8/R1.2 U1.3"}))[1]
         and "floating-control" in run("netlist_rules.py", net("nopack", {"U1": "MCU", "U2": "REG", "C1": "1n"}, {"E1": "U2.1/EN/input C1.1", "N1": "C1.2 U1.2"}))[1]),
        ("rules: a third number in rails.json is the surge: the capacitor must stand it, the stand-off of the TVS looks at the working voltage",
         (lambda o: "cap-voltage] C1: 53.0 V across a 50 V part" in o and "tvs-standoff" not in o)(surge("[0, 30, 53]")) and "tvs-standoff" in surge("[0, 53]")),
        ("rules: the tab of a SOT-223 transistor is its drain, pad 3 of a SOT-23 nearly always too", pinout("GSD", "SOT-223-3_TabPin2") == (1, "pad 2 is the tab") and pinout("GDS", "SOT-223-3_TabPin2") == (0, "") and pinout("GDS", "SOT-23") == (0, "pad 3 of a three-pin SOT-23")
         and pinout("GSD", "SOT-23") == (0, "") and pinout("BEC", "TO-252-3_TabPin2") == (1, "pad 2 is the tab") and pinout("GSD", "TO-263-7_TabPin4") == (0, "")),
        ("rules: gate divider halves the drive", chk(1, "to 50%", net("div", *low_side("1/K", "2/A", "330")))),
        ("rules: missing gate pull-down is a review item", chk(0, "[gate-pulldown] Q1", net("nopd", *low_side("1/K", "2/A", "none")))),
        ("rules: supply pins reversed", chk(1, "[supply-pin] U1", net("sup", {"U1": "OPA", "U2": "REG"}, {"+3V3": "U1.4/V-/power_in U2.1/OUT/power_out", "GND": "U1.8/V+/power_in U2.2/GND/power_in"}))),
        ("rules: I2C correct, swapped, and 1 Mohm", chk(0, "0 violations", i2c("i_ok")) and chk(1, "[i2c-swapped]", i2c("i_sw", swap=True)) and chk(1, "1000000 ohm", i2c("i_1m", "1M"))),
        ("rules: pull-up on the mated board is followed", chk(0, "use --mate", half) and chk(0, "0 violations | 0 to review", half, "--mate", mate("m_ok", "4k7"), "J1:J5") and chk(1, "effective pull-up", half, "--mate", mate("m_bad", "1M"), "J1:J5")),
        ("rules: odd channel out of four", chk(0, "0 violations", four("ch0", 0)) and chk(1, "[channel-differs] Q3", four("ch3", 3))),
        ("rules: 16 V capacitor on a 60 V rail", chk(1, "60.0 V across a 16 V part", capn("2.2uF 16V"), *rl) and chk(0, "1/1 checked (100%)", capn("2.2uF 100V"), *rl)),
        ("rules: rating read from the BOM, else uncheckable coverage", chk(0, "1/1 checked", capn("2.2uF"), *rl, "--bom", str(bom)) and chk(2, "below --min-coverage", capn("2.2uF"), *rl, "--min-coverage", "50")),
        ("rules: TVS standoff below the rail", chk(1, "[tvs-standoff] D1", net("tvs", {"D1": "SMAJ36CA"}, {"VBUS": "D1.1", "GND": "D1.2"}), *rl)),
        ("rules: unidirectional TVS reversed", chk(1, "[tvs-reversed] D1", net("tvsr", {"D1": "SMF6.0A"}, {"IN": "D1.2/A", "GND": "D1.1/K"}))),
        ("rules: USB-C Rd 5.1k passes, 51k fails", chk(0, "0 violations", usb("5k1")) and chk(1, "[usb-c-cc] R1", usb("51k"))),
        ("rules: CC open, tied together, or strapped wrong",
         chk(1, "has no resistor", net("cc_open", {"J1": "USB-C"}, {"unconnected-(J1-CC1-PadA5)": "J1.A5/CC1"})) and chk(1, "tied together", net("cc_tied", {"J1": "USB-C", "R1": "5.1k"}, {"CC": "J1.A5/CC1 J1.B5/CC2 R1.1", "GND": "R1.2"}))
         and chk(1, "[usb-c-cc] R1: 0R", net("cc_zero", {"J1": "USB-C", "R1": "0R"}, {"CC1": "J1.A5/CC1 R1.1", "GND": "R1.2"}))),
        ("rules: D+/D- swap seen behind a suffix", chk(1, "[usb-swapped] J1", net("dp", {"J1": "USB-C", "U1": "ESD"}, {"USB_DM_CON": "J1.A6/D+ U1.1", "USB_DP_CON": "J1.A7/D- U1.3"}))),
        ("rules: milliohm shunt keeps the FET low-side", chk(1, "[flyback-reversed] D1", net("shunt", {**low_side("2/A", "1/K")[0], "R9": "10m 1W"}, {**low_side("2/A", "1/K")[1], "GND": "U1.4/GND/power_in R9.2 R2.2", "SNS": "Q1.1/S R9.1"}))),
        ("rules: UART on a multi-function pin is not I2C", chk(0, "0 violations", net("mux", {"U1": "MCU", "U2": "MOD"}, {"UART_TX": "U1.1/PB6|I2C1_SCL|USART1_TX U2.1/RX"}))),
        ("rules: feedback 33k/10k plausible, 330k/10k not", chk(0, "about 0.77 V", reg("33k"), *rl) and chk(1, "[feedback] U3", reg("330k"), *rl)),
        ("rules: missing bootstrap capacitor", chk(1, "[bootstrap] U3", reg("33k", False), *rl)),
        ("rules: enable pin with only a capacitor", chk(1, "[floating-control] U1", net("en", {"U1": "MCU", "C1": "1uF"}, {"EN": "U1.3/EN/input C1.1", "GND": "C1.2 U1.1/GND/power_in"}))),
        ("rules: IC pin alone on a drawn net", chk(1, "[single-pin] U1: pin 4 (RON)", net("ron", {"U1": "BUCK", "C1": "1uF"}, {"RON": "U1.4/RON/input", "VIN": "U1.2/VIN/power_in C1.1", "GND": "U1.1/GND/power_in C1.2"})) and chk(0, "0 violations", net("nc", {"U1": "BUCK", "C1": "1uF"}, {"unconnected-(U1-PG-Pad6)": "U1.6/PG/open_collector", "VIN": "U1.2/VIN/power_in C1.1", "GND": "U1.1/GND/power_in C1.2"}))),
        ("rules: non-netlist XML is uncheckable", chk(2, "UNCHECKABLE", str(Path(ok).with_name("n.xml")))),
        ("rules: short() preserves Net-(...) and parenthesized sheets; duplicate net raises Uncheckable",
         (lambda: _test_netlist_rules_fixes(d))()),
    ]


def _test_netlist_rules_fixes(d: Path) -> bool:
    import netlist_rules as nr
    ok_short = (
        nr.short("Net-(U4-MODE/GND_SEL)") == "Net-(U4-MODE/GND_SEL)"
        and not nr.is_ground("Net-(U4-MODE/GND_SEL)")
        and nr.short("/Motor (A)/GND") == "GND"
        and nr.is_ground("/Motor (A)/GND")
        and nr.short("/Besleme/Net-(U201-EN/UVLO)") == "Net-(U201-EN/UVLO)"
    )
    # Duplicate net name raises Uncheckable
    dup = d / "nr_dup.xml"
    dup.write_text('<export><components><comp ref="R1"><value>10k</value></comp></components><nets><net name="A"><node ref="R1" pin="1"/></net><net name="A"><node ref="R1" pin="2"/></net></nets></export>', encoding="utf-8")
    try:
        nr.Netlist(str(dup))
        ok_dup = False
    except nr.Uncheckable:
        ok_dup = True
    # DNP gate pull-down must be ignored (review fires); exclude_from_bom is NOT DNP; single-pin ignores DNP option
    dnp_xml = d / "nr_dnp.xml"
    dnp_xml.write_text(
        '<export><sheets><sheet name="/"/><sheet name="/Main/"/></sheets><components>'
        '<comp ref="Q1"><value>AO4292</value><footprint>Package_SO:SOIC-8</footprint><property name="exclude_from_bom"/></comp>'
        '<comp ref="R1"><value>330</value><footprint>R</footprint></comp>'
        '<comp ref="R2"><value>10k</value><footprint>R</footprint><property name="dnp"/></comp>'
        '<comp ref="R3"><value>10k</value><footprint>R</footprint><property name="dnp"/></comp>'
        '<comp ref="U1"><value>DRV</value><footprint>U</footprint></comp>'
        '<comp ref="J1"><value>OUT</value><footprint>J</footprint></comp>'
        '<comp ref="D1"><value>SS510</value><footprint>D</footprint></comp>'
        '</components><nets>'
        '<net name="/Main/AIN/GND"><node ref="U1" pin="2" pinfunction="IN" pintype="input"/><node ref="R3" pin="1"/></net>'
        '<net name="VBUS"><node ref="D1" pin="1" pinfunction="K"/><node ref="J1" pin="2"/><node ref="U1" pin="8" pinfunction="VCC" pintype="power_in"/></net>'
        '<net name="SW"><node ref="Q1" pin="5" pinfunction="D"/><node ref="D1" pin="2" pinfunction="A"/><node ref="J1" pin="1"/></net>'
        '<net name="G"><node ref="Q1" pin="4" pinfunction="G"/><node ref="R1" pin="2"/><node ref="R2" pin="1"/></net>'
        '<net name="DRV"><node ref="R1" pin="1"/><node ref="U1" pin="1" pinfunction="OUT" pintype="output"/></net>'
        '<net name="GND"><node ref="Q1" pin="1" pinfunction="S"/><node ref="U1" pin="4" pinfunction="GND" pintype="power_in"/><node ref="R2" pin="2"/></net>'
        '</nets></export>',
        encoding="utf-8",
    )
    c, o, e = run("netlist_rules.py", str(dnp_xml))
    # R2 is DNP -> Q1 must trigger [gate-pulldown], and /Main/AIN/GND must NOT trigger false ground or single-pin violation
    ok_dnp = c == 0 and "[gate-pulldown] Q1" in o and "single-pin" not in o and "supply-pin" not in o and "DNP" in o
    return ok_short and ok_dup and ok_dnp


def test_board_graph(d: Path) -> list[tuple[str, bool]]:
    net_xml = d / "buck.xml"
    net_xml.write_text(
        '<export><components>'
        '<comp ref="J1"><value>VIN_CONN</value><footprint>X:J</footprint></comp>'
        '<comp ref="U1"><value>LM5164</value><footprint>X:SO8</footprint><libsource part="LM5164" description="buck"/></comp>'
        '<comp ref="L1"><value>68uH 2A</value><footprint>X:L</footprint></comp>'
        '<comp ref="C1"><value>100nF 50V</value><footprint>X:0603</footprint></comp>'
        '<comp ref="U2"><value>MCU</value><footprint>X:QFN</footprint></comp>'
        '</components><nets>'
        '<net name="VIN"><node ref="J1" pin="1" pinfunction="1" pintype="passive"/><node ref="U1" pin="1" pinfunction="VIN" pintype="power_in"/></net>'
        '<net name="SW"><node ref="U1" pin="2" pinfunction="SW" pintype="power_out"/><node ref="L1" pin="1" pinfunction="1" pintype="passive"/></net>'
        '<net name="+5V"><node ref="L1" pin="2" pinfunction="2" pintype="passive"/><node ref="C1" pin="1" pinfunction="1" pintype="passive"/><node ref="U2" pin="1" pinfunction="VDD" pintype="power_in"/></net>'
        '<net name="GND"><node ref="U1" pin="3" pinfunction="GND" pintype="power_in"/><node ref="C1" pin="2" pinfunction="2" pintype="passive"/><node ref="U2" pin="2" pinfunction="GND" pintype="power_in"/></net>'
        '</nets></export>',
        encoding="utf-8",
    )
    en_gnd_xml = d / "en_gnd.xml"
    en_gnd_xml.write_text(net_xml.read_text(encoding="utf-8").replace(
        '<node ref="U1" pin="3" pinfunction="GND" pintype="power_in"/>',
        '<node ref="U1" pin="3" pinfunction="GND" pintype="power_in"/><node ref="U1" pin="4" pinfunction="EN" pintype="input"/>',
    ), encoding="utf-8")

    def base_spec() -> dict:
        return {
            "schema_version": 1,
            "ambient_c": [-10, 50],
            "copper_oz": [1.0, 0.5],
            "supplies": {"VIN": {"connector": "J1", "v_range": [12.0, 24.0]}},
            "nets": {"VIN": {"class": "supply", "v_range": [12.0, 24.0]}, "+5V": {"class": "power_rail", "v_range": [4.8, 5.2]}},
            "nodes": {
                "U1": {"kind": "regulator_buck", "source": "TI DS p.5", "limits": {"vin_min": 6, "vin_max": 100, "iout_max": 1, "ilim_min": 1.25, "fsw_khz": 400, "rds_hs_mohm": 725, "rds_ls_mohm": 330, "tj_max": 150, "rth_ja": 43.4}, "pin_specs": {"VIN": {"role": "power_in"}}},
                "L1": {"kind": "inductor", "source": "TDK DS", "limits": {"isat_a": 2.0, "irms_a": 2.0, "dcr_mohm": 90}},
            },
            "blocks": [
                {"name": "5V buck", "type": "buck", "stage": "schematic", "ic": "U1", "in": "VIN", "out": "+5V", "ports": [{"net": "VIN", "dir": "in", "v_range": [12, 24]}, {"net": "+5V", "dir": "out", "v_range": [4.8, 5.2]}]},
                {"name": "MCU load", "type": "load", "stage": "schematic", "in": "+5V", "parts": ["U2"], "current_a": 0.1, "source": "MCU DS"},
            ],
        }

    def chk(spec: dict, exp_rc: int, needle: str, *extra: str, xml: Path = net_xml) -> bool:
        p = d / f"s_{abs(hash((json.dumps(spec, sort_keys=True), needle, extra, str(xml))))}.json"
        p.write_text(json.dumps(spec), encoding="utf-8")
        c, o, e = run("board_graph.py", "check", str(p), str(xml), "--checks", "c1", *extra)
        return c == exp_rc and needle in o + e and "Traceback" not in e

    s_ok = base_spec()
    s_typo = {**base_spec(), "supples": {}}
    s_ghost_node = base_spec(); s_ghost_node["nodes"]["U99"] = {"kind": "ic", "source": "x", "limits": {"tj_max": 125}}
    s_no_src = base_spec(); s_no_src["nodes"]["U1"]["source"] = ""
    s_zero_rth = base_spec(); s_zero_rth["nodes"]["U1"]["limits"]["rth_ja"] = 0
    s_inv_vin = base_spec(); s_inv_vin["nodes"]["U1"]["limits"]["vin_min"] = 120
    s_contra_l = base_spec(); s_contra_l["nodes"]["L1"]["limits"].update(isat_a=5.0, irms_a=5.0)
    s_contra_c = base_spec(); s_contra_c["nodes"]["C1"] = {"kind": "capacitor", "source": "DS", "limits": {"c_eff_uf": 10.0}}
    s_ghost_pin = base_spec(); s_ghost_pin["nodes"]["U1"]["pin_specs"]["NO_SUCH_PIN"] = {"role": "input"}
    s_bad_conn = base_spec(); s_bad_conn["supplies"]["VIN"]["connector"] = "C1"
    s_orphan_part = base_spec(); s_orphan_part["blocks"] = [s_orphan_part["blocks"][0]]
    s_stage_noboard = base_spec(); s_stage_noboard["blocks"][0]["stage"] = "layout_locked"
    s_dup_block = base_spec(); s_dup_block["blocks"].append(dict(s_dup_block["blocks"][0]))
    s_bad_wire = base_spec(); s_bad_wire["blocks"][0]["in"] = "+5V"
    s_rev_amb = base_spec(); s_rev_amb["ambient_c"] = [50, -10]
    s_hi_amb = base_spec(); s_hi_amb["ambient_c"] = [0, 200]
    s_neg_oz = base_spec(); s_neg_oz["copper_oz"] = [-1.0, 0.5]
    s_dup_owner = base_spec(); s_dup_owner["blocks"].append({"name": "extra", "type": "other", "stage": "schematic", "parts": ["L1"]})

    # Ambiguous short net name across two sheets + 4n7 capacitor + fuse + TVS for draft/resolve checks
    ambig_xml = d / "ambig.xml"
    ambig_xml.write_text(
        '<export><components>'
        '<comp ref="J1"><value>IN</value><footprint>X:J</footprint></comp>'
        '<comp ref="F1"><value>2A 60V</value><footprint>X:F</footprint></comp>'
        '<comp ref="D1"><value>SMBJ15A</value><footprint>X:D</footprint><libsource part="TVS" description="TVS"/></comp>'
        '<comp ref="U1"><value>LM5164</value><footprint>X:SO8</footprint></comp>'
        '<comp ref="L1"><value>68uH 2A</value><footprint>X:L</footprint></comp>'
        '<comp ref="C1"><value>4n7 50V</value><footprint>X:0603</footprint></comp>'
        '</components><nets>'
        '<net name="/A/SIG"><node ref="J1" pin="1"/><node ref="F1" pin="1"/></net>'
        '<net name="/B/SIG"><node ref="F1" pin="2"/><node ref="D1" pin="1"/><node ref="U1" pin="1" pinfunction="VIN" pintype="power_in"/></net>'
        '<net name="SW"><node ref="U1" pin="2" pinfunction="SW"/><node ref="L1" pin="1"/></net>'
        '<net name="+5V"><node ref="L1" pin="2"/><node ref="C1" pin="1"/></net>'
        '<net name="GND"><node ref="U1" pin="3" pinfunction="GND"/><node ref="D1" pin="2"/><node ref="C1" pin="2"/></net>'
        '</nets></export>',
        encoding="utf-8",
    )
    s_ambig = base_spec()
    s_ambig["supplies"] = {"SIG": {"connector": "J1", "v_range": [12, 24]}}
    s_ambig["nets"] = {"SIG": {"class": "supply", "v_range": [12, 24]}}
    s_ambig["blocks"] = [{"name": "5V buck", "type": "buck", "stage": "schematic", "ic": "U1", "in": "/B/SIG", "out": "+5V"}]
    s_4n7_bad = base_spec()
    s_4n7_bad["supplies"] = {"/A/SIG": {"connector": "J1", "v_range": [12, 24]}}
    s_4n7_bad["nets"] = {"/A/SIG": {"class": "supply", "v_range": [12, 24]}, "/B/SIG": {"class": "power_rail", "v_range": [12, 24]}, "+5V": {"class": "power_rail", "v_range": [4.8, 5.2]}}
    s_4n7_bad["nodes"]["C1"] = {"kind": "capacitor", "source": "DS", "limits": {"c_eff_uf": 0.01}}  # 10 nF > 1.2 * 4.7 nF
    s_4n7_bad["blocks"] = [{"name": "5V buck", "type": "buck", "stage": "schematic", "ic": "U1", "in": "/B/SIG", "out": "+5V"}]

    # draft must produce skeleton (with fuse & TVS) that fails check (rc 2) until filled, and refuse overwrite without --force
    dr = d / "draft.json"
    c_dr, o_dr, e_dr = run("board_graph.py", "draft", str(ambig_xml), "--out", str(dr))
    c_dr_no_force, _, _ = run("board_graph.py", "draft", str(ambig_xml), "--out", str(dr))
    c_dr_chk, o_dr_chk, _ = run("board_graph.py", "check", str(dr), str(ambig_xml))
    dr_obj = json.loads(dr.read_text(encoding="utf-8")) if dr.is_file() else {}
    dr_types = {b.get("type") for b in dr_obj.get("blocks", [])}

    # import-blocks migrates a valid blocks.json cleanly and refuses overwrite without --force
    old_blk = d / "old_blocks.json"
    old_blk.write_text(json.dumps({
        "ambient_c": [-10, 50], "copper_oz": [1, 0.5], "supplies": {"VIN": "J1"},
        "nets": {"VIN": [12, 24], "+5V": [4.8, 5.2]},
        "parts": {
            "U1": {"source": "TI DS", "vin_min": 6, "vin_max": 100, "iout_max": 1, "ilim_min": 1.25, "fsw_khz": 400, "rds_hs_mohm": 725, "rds_ls_mohm": 330, "tj_max": 150, "rth_ja": 43.4},
            "L1": {"source": "TDK", "isat_a": 2.0, "irms_a": 2.0, "dcr_mohm": 90},
        },
        "blocks": [
            {"name": "5V buck", "type": "buck", "ic": "U1", "in": "VIN", "out": "+5V"},
            {"name": "MCU", "type": "load", "in": "+5V", "parts": ["U2"], "current_a": 0.1, "source": "DS"},
        ],
    }), encoding="utf-8")
    imp_out = d / "imp.json"
    c_imp, o_imp, e_imp = run("board_graph.py", "import-blocks", str(old_blk), str(net_xml), "--out", str(imp_out))
    c_imp_nf, _, _ = run("board_graph.py", "import-blocks", str(old_blk), str(net_xml), "--out", str(imp_out))
    c_imp_chk, o_imp_chk, _ = run("board_graph.py", "check", str(imp_out), str(net_xml), "--checks", "c1")

    return [
        ("graph C1: clean schematic passes (rc 0)", chk(s_ok, 0, "GRAPH VERDICT (rc=0)")),
        ("graph C1: standalone --block passes even when rest is missing", chk(s_orphan_part, 0, "standalone block '5V buck'", "--block", "5V buck")),
        ("graph C1: unknown top-level typo rejected (rc 2)", chk(s_typo, 2, "unknown top-level")),
        ("graph C1: ghost node caught (rc 1)", chk(s_ghost_node, 1, "[ghost-node]")),
        ("graph C1: missing datasheet source is UNCHECKABLE (rc 2)", chk(s_no_src, 2, "[missing-source]")),
        ("graph C1: zero R_thJA rejected (rc 2)", chk(s_zero_rth, 2, "[nonpositive-limit]")),
        ("graph C1: vin_min > vin_max rejected (rc 2)", chk(s_inv_vin, 2, "[inverted-limits]")),
        ("graph C1: reversed ambient_c rejected (rc 2)", chk(s_rev_amb, 2, "reversed")),
        ("graph C1: unphysical ambient_c > 175 rejected (rc 2)", chk(s_hi_amb, 2, "physical range")),
        ("graph C1: negative copper_oz rejected (rc 2)", chk(s_neg_oz, 2, "negative")),
        ("graph C1: duplicate non-IC owner gives REVIEW and rc 2 under --strict", chk(s_dup_owner, 0, "[duplicate-owner]") and chk(s_dup_owner, 2, "[duplicate-owner]", "--strict")),
        ("graph C1: ambiguous short net name rejected (rc 1)", chk(s_ambig, 1, "ambiguous", xml=ambig_xml)),
        ("graph C1: 4n7 SI parsing catches bogus 0.01 uF c_eff (rc 1)", chk(s_4n7_bad, 1, "[value-contradiction]", "--block", "5V buck", xml=ambig_xml)),
        ("graph C1: inductor limit contradicting schematic value caught (rc 1)", chk(s_contra_l, 1, "[value-contradiction]")),
        ("graph C1: capacitor c_eff > nominal caught (rc 1)", chk(s_contra_c, 1, "[value-contradiction]")),
        ("graph C1: unknown pin_spec caught (rc 1)", chk(s_ghost_pin, 1, "[ghost-pin]")),
        ("graph C1: supply connector on wrong net caught (rc 1)", chk(s_bad_conn, 1, "[supply-wiring]")),
        ("graph C1: unowned active part blocks whole-board pass (rc 2)", chk(s_orphan_part, 2, "[unowned-parts]")),
        ("graph C1: layout_locked without --board is UNCHECKABLE (rc 2)", chk(s_stage_noboard, 2, "[stage-board]")),
        ("graph C1: duplicate block name caught (rc 1)", chk(s_dup_block, 1, "[duplicate-block]")),
        ("graph C1: block wiring mismatch caught (rc 1)", chk(s_bad_wire, 1, "[wiring-mismatch]")),
        ("graph C1: grounded active-high EN pin caught (rc 1)", chk(s_ok, 1, "[enable-grounded]", xml=en_gnd_xml)),
        ("graph C1: draft detects buck+fuse+TVS, blocks overwrite, never passes unfilled",
         c_dr == 0 and c_dr_no_force == 2 and {"buck", "series", "clamp"} <= dr_types and "Traceback" not in e_dr and c_dr_chk == 2),
        ("graph C1: import-blocks migrates cleanly, blocks overwrite, passes check",
         c_imp == 0 and c_imp_nf == 2 and "IMPORTED" in o_imp and "Traceback" not in e_imp and c_imp_chk == 0 and "GRAPH VERDICT (rc=0)" in o_imp_chk),
    ]


def test_graph_c2(d: Path) -> list[tuple[str, bool]]:
    # Build a small mixed-voltage MCU + 5V sensor + switched-rail netlist
    c2_xml = d / "iface.xml"
    c2_xml.write_text(
        '<export><components>'
        '<comp ref="J1"><value>PWR</value><footprint>X:J</footprint></comp>'
        '<comp ref="U1"><value>MCU_3V3</value><footprint>X:QFN</footprint></comp>'
        '<comp ref="U2"><value>MOD_5V</value><footprint>X:SO8</footprint></comp>'
        '<comp ref="R1"><value>10k</value><footprint>X:0603</footprint></comp>'
        '<comp ref="R2"><value>100</value><footprint>X:0603</footprint></comp>'
        '</components><nets>'
        '<net name="+5V"><node ref="J1" pin="1" pintype="passive"/><node ref="U2" pin="1" pinfunction="VCC" pintype="power_in"/></net>'
        '<net name="+3V3"><node ref="J1" pin="2" pintype="passive"/><node ref="U1" pin="1" pinfunction="VDD" pintype="power_in"/></net>'
        '<net name="GND"><node ref="J1" pin="3" pintype="passive"/><node ref="U1" pin="2" pinfunction="GND" pintype="power_in"/><node ref="U2" pin="2" pinfunction="GND" pintype="power_in"/></net>'
        '<net name="SIG_DIRECT"><node ref="U1" pin="3" pinfunction="PA0" pintype="bidirectional"/><node ref="U2" pin="3" pinfunction="TX" pintype="output"/></net>'
        '<net name="SIG_R10K_SRC"><node ref="U2" pin="4" pinfunction="OUT2" pintype="output"/><node ref="R1" pin="1" pintype="passive"/></net>'
        '<net name="SIG_R10K_RX"><node ref="R1" pin="2" pintype="passive"/><node ref="U1" pin="4" pinfunction="PA1" pintype="input"/></net>'
        '<net name="SIG_R100_SRC"><node ref="U2" pin="5" pinfunction="OUT3" pintype="output"/><node ref="R2" pin="1" pintype="passive"/></net>'
        '<net name="SIG_R100_RX"><node ref="R2" pin="2" pintype="passive"/><node ref="U1" pin="5" pinfunction="PA2" pintype="input"/></net>'
        '</nets></export>',
        encoding="utf-8",
    )

    def make_iface_spec(u1_pins: dict, u2_pins: dict, nets_extra: dict | None = None, blocks_extra: list | None = None) -> dict:
        nets = {
            "+5V": {"class": "supply", "v_range": [4.75, 5.25], "powered_when": "always"},
            "+3V3": {"class": "supply", "v_range": [3.23, 3.37], "powered_when": "always"},
        }
        if nets_extra:
            nets.update(nets_extra)
        blocks = blocks_extra if blocks_extra is not None else [
            {"name": "MCU", "type": "mcu", "stage": "schematic", "parts": ["U1", "R1", "R2"],
             "ports": [{"net": "+3V3", "dir": "in", "v_range": [3.0, 3.6], "i_max_a": 0.2}]},
            {"name": "MOD", "type": "sensor", "stage": "schematic", "parts": ["U2"],
             "ports": [{"net": "+5V", "dir": "in", "v_range": [4.5, 5.5], "i_max_a": 0.1}]},
        ]
        return {
            "schema_version": 1, "ambient_c": [0, 50],
            "supplies": {"+5V": {"connector": "J1", "v_range": [4.75, 5.25]}, "+3V3": {"connector": "J1", "v_range": [3.23, 3.37]}},
            "nets": nets,
            "nodes": {
                "U1": {"kind": "ic", "source": "MCU DS", "limits": {"tj_max": 125}, "pin_specs": u1_pins},
                "U2": {"kind": "sensor", "source": "MOD DS", "limits": {"tj_max": 125}, "pin_specs": u2_pins},
            },
            "blocks": blocks,
        }

    def run_c2(spec: dict, exp_rc: int, needle: str, *extra: str) -> bool:
        p = d / f"c2_{abs(hash((json.dumps(spec, sort_keys=True), needle, extra)))}.json"
        p.write_text(json.dumps(spec), encoding="utf-8")
        c, o, e = run("board_graph.py", "check", str(p), str(c2_xml), "--checks", "c2", *extra)
        return c == exp_rc and needle in o + e and "Traceback" not in e

    # 1. Clean 3.3V -> 3.3V interface passes
    s_clean = make_iface_spec(
        {"PA0": {"role": "cmos_in", "domain": "+3V3", "logic": "CMOS_3V3"}},
        {"TX": {"role": "cmos_out", "domain": "+5V", "logic": "CMOS_3V3"}},
    )
    s_no_io_v = json.loads(json.dumps(s_clean))
    s_clean["nodes"]["U2"]["limits"]["io_v"] = 3.3
    # 2. 3.3V CMOS output -> 5V CMOS input fails HIGH margin (2.90 V < 3.50 V)
    s_logic_bad = make_iface_spec(
        {"PA0": {"role": "cmos_out", "domain": "+3V3", "logic": "CMOS_3V3"}},
        {"TX": {"role": "cmos_in", "domain": "+5V", "logic": "CMOS_5V"}},
    )
    # 3. 3.3V CMOS output -> 5V TTL input passes HIGH margin (2.90 V >= 2.00 V)
    s_ttl_ok = make_iface_spec(
        {"PA0": {"role": "cmos_out", "domain": "+3V3", "logic": "CMOS_3V3"}},
        {"TX": {"role": "cmos_in", "domain": "+5V", "logic": "TTL_5V"}},
    )
    # 4. Direct 5V output into non-5V-tolerant 3.3V pin -> back-feed VIOLATION
    s_5v_direct = make_iface_spec(
        {"PA0": {"role": "cmos_in", "domain": "+3V3", "logic": "CMOS_3V3"}},
        {"TX": {"role": "cmos_out", "domain": "+5V", "logic": "CMOS_5V"}},
    )
    # 5. Same 5V output into 5V-tolerant 3.3V pin -> clean!
    s_5v_tol = make_iface_spec(
        {"PA0": {"role": "cmos_in", "domain": "+3V3", "logic": "CMOS_3V3", "five_v_tolerant": True, "v_abs_max": 5.5}},
        {"TX": {"role": "cmos_out", "domain": "+5V", "logic": "CMOS_5V"}},
    )
    # 6. 5V -> 10k series resistor -> 3.3V pin: (5.25 - 3.53)/10k = 0.17 mA <= 2 mA -> REVIEW (rc 0 normal, rc 2 --strict)
    s_r10k = make_iface_spec(
        {"PA1": {"role": "cmos_in", "domain": "+3V3", "logic": "CMOS_3V3"}},
        {"OUT2": {"role": "cmos_out", "domain": "+5V", "logic": "CMOS_5V"}},
    )
    s_r10k_ok = make_iface_spec(
        {"PA1": {"role": "cmos_in", "domain": "+3V3", "logic": "CMOS_3V3", "clamp_max_ma": 1.0}},
        {"OUT2": {"role": "cmos_out", "domain": "+5V", "logic": "CMOS_5V"}},
    )
    # 7. 5V -> 100 ohm series resistor -> 3.3V pin: (5.25 - 3.53)/100 = 17.2 mA > 2 mA -> VIOLATION
    s_r100 = make_iface_spec(
        {"PA2": {"role": "cmos_in", "domain": "+3V3", "logic": "CMOS_3V3"}},
        {"OUT3": {"role": "cmos_out", "domain": "+5V", "logic": "CMOS_5V"}},
    )
    # 8. Powered-off rail back-feed: +3V3 is switched, always-on 3.3V signal drives PA0 -> VIOLATION [back-feed-power-off]
    s_pwroff = make_iface_spec(
        {"PA0": {"role": "cmos_in", "domain": "+3V3", "logic": "CMOS_3V3", "five_v_tolerant": True, "v_abs_max": 5.5}},
        {"TX": {"role": "cmos_out", "logic": "CMOS_3V3"}},
        nets_extra={"+3V3": {"class": "supply", "v_range": [3.23, 3.37], "powered_when": "switched"},
                    "SIG_DIRECT": {"class": "signal_digital", "v_range": [0.0, 3.3], "powered_when": "always"}},
    )
    # 9. Multi-driver push-pull contention on SIG_DIRECT
    s_multidrv = make_iface_spec(
        {"PA0": {"role": "cmos_out", "domain": "+3V3", "logic": "CMOS_3V3"}},
        {"TX": {"role": "cmos_out", "domain": "+3V3", "logic": "CMOS_3V3"}},
    )
    # 10. Block port contract violations: voltage mismatch, current overload, ripple mismatch
    s_port_v = make_iface_spec({}, {}, blocks_extra=[
        {"name": "SRC", "type": "other", "parts": ["U2"], "ports": [{"net": "+5V", "dir": "out", "v_range": [4.5, 5.6], "i_max_a": 0.5, "ripple_max_mv": 80}]},
        {"name": "DST1", "type": "other", "parts": ["U1"], "ports": [{"net": "+5V", "dir": "in", "v_range": [4.75, 5.25], "i_max_a": 0.4, "ripple_max_mv": 50}]},
        {"name": "DST2", "type": "other", "parts": ["R1"], "ports": [{"net": "+5V", "dir": "in", "v_range": [4.5, 5.6], "i_max_a": 0.3}]},
    ])

    return [
        ("graph C2: a 5V module with its own 3.3V I/O supply passes, without io_v it counts as driving 5V",
         run_c2(s_clean, 0, "GRAPH VERDICT (rc=0)") and run_c2(s_no_io_v, 1, "driven up to 5.25 V")),
        ("graph C2: 3.3V CMOS -> 5V CMOS fails HIGH margin (2.90 < 3.50 V)", run_c2(s_logic_bad, 1, "[logic-high-margin]")),
        ("graph C2: 3.3V CMOS -> 5V TTL passes HIGH margin (2.90 >= 2.00 V)", run_c2(s_ttl_ok, 0, "GRAPH VERDICT (rc=0)")),
        ("graph C2: direct 5V -> 3.3V pin caught as back-feed VIOLATION", run_c2(s_5v_direct, 1, "[back-feed]")),
        ("graph C2: 5V -> 5V-tolerant 3.3V pin passes when powered", run_c2(s_5v_tol, 0, "GRAPH VERDICT (rc=0)")),
        ("graph C2: 5V -> 10k -> 3.3V pin fails (0.17 mA) when the datasheet allowance is not given", run_c2(s_r10k, 1, "0.17 mA through its protection diode")),
        ("graph C2: the same pin with a datasheet clamp_max_ma gives REVIEW and rc 2 under --strict", run_c2(s_r10k_ok, 0, "0.17 mA") and run_c2(s_r10k_ok, 2, "[clamped-current-limited]", "--strict")),
        ("graph C2: 5V -> 100R -> 3.3V pin fails (17.2 mA > 2 mA)", run_c2(s_r100, 1, "17.2 mA")),
        ("graph C2: always-on signal into switched-off 3.3V rail caught as back-feed-power-off", run_c2(s_pwroff, 1, "[back-feed-power-off]")),
        ("graph C2: two push-pull drivers on same net caught as multi-driver", run_c2(s_multidrv, 1, "[multi-driver]")),
        ("graph C2: port contract catches voltage, ripple, and summed current overload",
         run_c2(s_port_v, 1, "[port-voltage-mismatch]") and run_c2(s_port_v, 1, "[port-ripple-mismatch]") and run_c2(s_port_v, 1, "[port-current-overload]")),
    ]


def test_graph_c2_extra(d: Path) -> list[tuple[str, bool]]:
    # Open-drain pull-up, LOW margin, undervoltage, undriven input, RC rise time, multi-producer port & port LOW mismatch
    ex_xml = d / "c2_ex.xml"
    ex_xml.write_text(
        '<export><components>'
        '<comp ref="J1"><value>PWR</value><footprint>X:J</footprint></comp>'
        '<comp ref="U1"><value>MCU</value><footprint>X:U</footprint></comp>'
        '<comp ref="U2"><value>SENS</value><footprint>X:U</footprint></comp>'
        '<comp ref="R1"><value>47k</value><footprint>X:0603</footprint></comp>'
        '<comp ref="R2"><value>10k</value><footprint>X:0603</footprint></comp>'
        '<comp ref="C1"><value>100pF</value><footprint>X:0603</footprint></comp>'
        '</components><nets>'
        '<net name="+1V8"><node ref="J1" pin="1"/><node ref="R1" pin="1"/></net>'
        '<net name="-5V"><node ref="J1" pin="2"/><node ref="U1" pin="5" pinfunction="NEG" pintype="input"/></net>'
        '<net name="+3V3"><node ref="J1" pin="3"/><node ref="U1" pin="1" pinfunction="VDD" pintype="power_in"/><node ref="U2" pin="1" pinfunction="VDD" pintype="power_in"/></net>'
        '<net name="GND"><node ref="J1" pin="4"/><node ref="U1" pin="2"/><node ref="U2" pin="2"/><node ref="C1" pin="2"/></net>'
        '<net name="OD_BUS"><node ref="U1" pin="3" pinfunction="OD_TX" pintype="open_collector"/><node ref="U2" pin="3" pinfunction="OD_RX" pintype="input"/><node ref="R1" pin="2"/><node ref="C1" pin="1"/></net>'
        '<net name="RC_SRC"><node ref="U2" pin="4" pinfunction="DRV" pintype="output"/><node ref="R2" pin="1"/></net>'
        '<net name="RC_DST"><node ref="R2" pin="2"/><node ref="U1" pin="4" pinfunction="IN1" pintype="input"/></net>'
        '<net name="FLOAT_IN"><node ref="U2" pin="5" pinfunction="DIN" pintype="input"/><node ref="U1" pin="6" pinfunction="DIN2" pintype="input"/></net>'
        '</nets></export>',
        encoding="utf-8",
    )
    spec = {
        "schema_version": 1, "ambient_c": [0, 50],
        "supplies": {"+3V3": {"connector": "J1", "v_range": [3.3, 3.3]}, "+1V8": {"connector": "J1", "v_range": [1.8, 1.8]}, "-5V": {"connector": "J1", "v_range": [-5.0, -5.0]}},
        "nets": {"+3V3": {"class": "supply", "v_range": [3.3, 3.3]}, "+1V8": {"class": "supply", "v_range": [1.8, 1.8]}, "-5V": {"class": "supply", "v_range": [-5.0, -5.0]}},
        "logic_families": {"BAD_LOW": {"vdd": 3.3, "vil_max": 0.99, "vih_min": 2.31, "vol_max": 1.2, "voh_min": 2.9}},
        "nodes": {
            "U1": {"kind": "ic", "source": "DS", "limits": {"tj_max": 125}, "pin_specs": {
                "OD_TX": {"role": "open_drain", "domain": "+3V3", "logic": "I2C_3V3"},
                "IN1": {"role": "cmos_in", "domain": "+3V3", "logic": "CMOS_3V3", "c_in_pf": 10.0, "max_rise_ns": 100.0},
                "NEG": {"role": "analog_in", "v_abs_min": -0.3, "v_abs_max": 3.6},
            }},
            "U2": {"kind": "sensor", "source": "DS", "limits": {"tj_max": 125}, "pin_specs": {
                "OD_RX": {"role": "open_drain", "domain": "+3V3", "logic": "I2C_3V3", "c_in_pf": 10.0, "max_rise_ns": 300.0},
                "DRV": {"role": "cmos_out", "domain": "+3V3", "logic": "BAD_LOW"},
            }},
        },
        "blocks": [
            {"name": "B1", "type": "mcu", "parts": ["U1", "R1", "R2", "C1"],
             "ports": [{"net": "+3V3", "dir": "out", "v_range": [3.2, 3.4], "logic": "BAD_LOW"}]},
            {"name": "B2", "type": "sensor", "parts": ["U2"],
             "ports": [{"net": "+3V3", "dir": "out", "v_range": [3.2, 3.4]}, {"net": "+3V3", "dir": "in", "v_range": [3.2, 3.4], "logic": "CMOS_3V3"}]},
        ],
    }
    p = d / "c2_ex.json"
    p.write_text(json.dumps(spec), encoding="utf-8")
    c, o, e = run("board_graph.py", "check", str(p), str(ex_xml), "--checks", "c2")
    return [
        ("graph C2 extra: open-drain 1.8V pull-up fails 3.3V HIGH margin + RC rise time (47k*120pF & 10k*20pF)",
         c == 1 and "Traceback" not in e and "[logic-high-margin]" in o and o.count("[rc-rise-time]") >= 2),
        ("graph C2 extra: LOW margin, pin-undervoltage (-5V < -0.3V), undriven-input, port-multi-producer & port-logic-mismatch",
         c == 1 and "[logic-low-margin]" in o and "[pin-undervoltage]" in o and "[undriven-input]" in o
         and "[port-multi-producer]" in o and "[port-logic-mismatch]" in o),
    ]


def test_graph_c3_c4(d: Path) -> list[tuple[str, bool]]:
    # 1. 3-resistor ladder MNA test: 24V -> R1(1k) -> MID1 -> R2(1k) -> MID2 -> R3(1k) -> GND
    # Hand calc: V(MID1) = 16.0 V, V(MID2) = 8.0 V; each R drops 8 V -> P = 64 mW (> 62.5 mW for 0402!); C_MID rated 10 V sees 16 V!
    mna_xml = d / "mna.xml"
    mna_xml.write_text(
        '<export><components>'
        '<comp ref="J1"><value>IN</value><footprint>X:J</footprint></comp>'
        '<comp ref="R1"><value>1k</value><footprint>Resistor_SMD:R_0402_1005Metric</footprint></comp>'
        '<comp ref="R2"><value>1k</value><footprint>Resistor_SMD:R_0603_1608Metric</footprint></comp>'
        '<comp ref="R3"><value>1k</value><footprint>Resistor_SMD:R_0603_1608Metric</footprint></comp>'
        '<comp ref="C1"><value>100nF 10V</value><footprint>Capacitor_SMD:C_0603</footprint></comp>'
        '<comp ref="F1"><value>2A</value><footprint>X:F</footprint></comp>'
        '<comp ref="D1"><value>SMBJ26A</value><footprint>X:D</footprint></comp>'
        '<comp ref="U1"><value>LOAD</value><footprint>X:U</footprint></comp>'
        '</components><nets>'
        '<net name="VIN"><node ref="J1" pin="1"/><node ref="F1" pin="1"/></net>'
        '<net name="VBUS"><node ref="F1" pin="2"/><node ref="D1" pin="1"/><node ref="R1" pin="1"/><node ref="U1" pin="1" pintype="power_in"/></net>'
        '<net name="MID1"><node ref="R1" pin="2"/><node ref="R2" pin="1"/><node ref="C1" pin="1"/></net>'
        '<net name="MID2"><node ref="R2" pin="2"/><node ref="R3" pin="1"/></net>'
        '<net name="GND"><node ref="R3" pin="2"/><node ref="C1" pin="2"/><node ref="D1" pin="2"/><node ref="U1" pin="2"/></net>'
        '</nets></export>',
        encoding="utf-8",
    )
    mna_spec = {
        "schema_version": 1, "ambient_c": [0, 50],
        "supplies": {"VIN": {"connector": "J1", "v_range": [24.0, 24.0]}},
        "nets": {"VIN": {"class": "supply", "v_range": [24.0, 24.0]}, "VBUS": {"class": "power_rail", "v_range": [23.5, 24.1]}},
        "nodes": {
            "F1": {"kind": "fuse", "source": "Fuse DS", "limits": {"i_max_a": 2.0, "r_mohm": 50.0, "p_max_w": 0.5, "i2t_a2s": 5.0}},
            "D1": {"kind": "tvs", "source": "TVS DS", "limits": {"vrwm": 26.0, "vc_max": 42.1}},
            "U1": {"kind": "ic", "source": "U1 DS", "limits": {"v_abs_max": 30.0, "i2t_max_a2s": 2.0}},
        },
        "blocks": [
            {"name": "fuse", "type": "series", "part": "F1", "in": "VIN", "out": "VBUS", "protects": ["U1"]},
            {"name": "tvs", "type": "clamp", "part": "D1", "in": "VBUS", "protects": ["U1"]},
            {"name": "load", "type": "load", "in": "VBUS", "parts": ["U1", "R1", "R2", "R3", "C1"], "current_a": 0.5, "source": "DS"},
        ],
    }
    p_mna = d / "mna_spec.json"
    p_mna.write_text(json.dumps(mna_spec), encoding="utf-8")
    c_mna, o_mna, e_mna = run("board_graph.py", "check", str(p_mna), str(mna_xml), "--checks", "c3,c4")

    # 2. Boost converter worst-case at V_in,min = 6V -> 24V @ 1A: I_L_avg = 4.0 A, peak = 4.32 A > I_sat = 3.5 A
    boost_xml = d / "boost.xml"
    boost_xml.write_text(
        '<export><components>'
        '<comp ref="J1"><value>IN</value><footprint>X:J</footprint></comp>'
        '<comp ref="U1"><value>LM3481</value><footprint>X:SO</footprint></comp>'
        '<comp ref="L1"><value>22uH 3.5A</value><footprint>X:L</footprint></comp>'
        '<comp ref="U2"><value>LOAD</value><footprint>X:U</footprint></comp>'
        '</components><nets>'
        '<net name="VIN"><node ref="J1" pin="1"/><node ref="U1" pin="1" pinfunction="VIN" pintype="power_in"/><node ref="L1" pin="1"/></net>'
        '<net name="SW"><node ref="U1" pin="2" pinfunction="SW" pintype="power_out"/><node ref="L1" pin="2"/></net>'
        '<net name="+24V"><node ref="U1" pin="3" pinfunction="VOUT" pintype="power_out"/><node ref="U2" pin="1" pintype="power_in"/></net>'
        '<net name="GND"><node ref="U1" pin="4" pinfunction="GND"/><node ref="U2" pin="2"/></net>'
        '</nets></export>',
        encoding="utf-8",
    )
    boost_spec = {
        "schema_version": 1, "ambient_c": [0, 50],
        "supplies": {"VIN": {"connector": "J1", "v_range": [6.0, 12.0]}},
        "nets": {"VIN": {"class": "supply", "v_range": [6.0, 12.0]}, "+24V": {"class": "power_rail", "v_range": [23.5, 24.5]}},
        "nodes": {
            "U1": {"kind": "regulator_boost", "source": "TI DS", "limits": {"vin_min": 4.5, "vin_max": 20, "iout_max": 2.0, "ilim_min": 6.0, "fsw_khz": 400, "rds_ls_mohm": 50, "tj_max": 150, "rth_ja": 50}},
            "L1": {"kind": "inductor", "source": "Coil DS", "limits": {"isat_a": 3.5, "irms_a": 5.0, "dcr_mohm": 30}},
        },
        "blocks": [
            {"name": "24V boost", "type": "boost", "ic": "U1", "in": "VIN", "out": "+24V"},
            {"name": "load", "type": "load", "in": "+24V", "parts": ["U2"], "current_a": 1.0, "source": "DS"},
        ],
    }
    p_bst = d / "boost_spec.json"
    p_bst.write_text(json.dumps(boost_spec), encoding="utf-8")
    c_bst, o_bst, e_bst = run("board_graph.py", "check", str(p_bst), str(boost_xml), "--checks", "c3,c4")

    # 3. Power loop detection (rail A -> rail B -> rail A) must fail C3
    loop_spec = {
        "schema_version": 1, "ambient_c": [0, 50],
        "supplies": {"VIN": {"connector": "J1", "v_range": [24.0, 24.0]}},
        "nets": {"VIN": {"class": "supply", "v_range": [24.0, 24.0]}, "VBUS": {"class": "power_rail", "v_range": [23.0, 24.0]}},
        "nodes": {"F1": {"kind": "fuse", "source": "DS", "limits": {"i_max_a": 2.0, "r_mohm": 50.0, "p_max_w": 0.5}}},
        "blocks": [
            {"name": "fwd", "type": "series", "part": "F1", "in": "VIN", "out": "VBUS"},
            {"name": "rev", "type": "series", "part": "F1", "in": "VBUS", "out": "VIN"},
        ],
    }
    p_lp = d / "loop_spec.json"
    p_lp.write_text(json.dumps(loop_spec), encoding="utf-8")
    c_lp, o_lp, _ = run("board_graph.py", "check", str(p_lp), str(mna_xml), "--checks", "c3")

    return [
        ("graph C3+C4: 3-resistor MNA catches 15.98V across 10V cap, 63.9mW on 0402 R1, TVS clamp > 30V, and fuse I^2t",
         c_mna == 1 and "Traceback" not in e_mna and "[energy-balance]" in o_mna
         and "[cap-overvoltage]" in o_mna and "15.98 V" in o_mna
         and "[resistor-stress]" in o_mna and "R1" in o_mna
         and "[tvs-clamp-too-high]" in o_mna and "[tvs-standoff]" not in o_mna and "[fuse-i2t-too-slow]" in o_mna),
        ("graph C3+C4: boost inductor saturation caught at V_in,min with losses (5.05 A > 3.5 A)",
         c_bst == 1 and "Traceback" not in e_bst and "[inductor-sat]" in o_bst and "5.05 A" in o_bst and "P_in=27.36 W" in o_bst),
        ("graph C3: power feedback loop caught as VIOLATION", c_lp == 1 and "power loop" in o_lp),
    ]


def test_graph_c3_c4_physics(d: Path) -> list[tuple[str, bool]]:
    # Full buck + series diode + LDO + 3-phase bridge + MNA r_tol corner + cap RMS + Arrhenius life + V_GS/gate-drive
    xml = d / "full_phys.xml"
    xml.write_text(
        '<export><components>'
        '<comp ref="J1"><value>BAT</value><footprint>X:J</footprint></comp>'
        '<comp ref="U1"><value>BUCK</value><footprint>X:SO8</footprint></comp>'
        '<comp ref="L1"><value>10uH 3A</value><footprint>X:L</footprint></comp>'
        '<comp ref="C1"><value>22uF 50V</value><footprint>X:C</footprint></comp>'
        '<comp ref="C2"><value>22uF 10V</value><footprint>X:C</footprint></comp>'
        '<comp ref="R1"><value>100k</value><footprint>X:0603</footprint></comp>'
        '<comp ref="R2"><value>10k</value><footprint>X:0603</footprint></comp>'
        '<comp ref="R3"><value>100k</value><footprint>X:0603</footprint></comp>'
        '<comp ref="R4"><value>10k</value><footprint>X:0603</footprint></comp>'
        '<comp ref="D1"><value>SS14</value><footprint>X:D</footprint></comp>'
        '<comp ref="U2"><value>LDO</value><footprint>X:SOT</footprint></comp>'
        '<comp ref="R5"><value>6k7</value><footprint>Resistor_SMD:R_0603</footprint></comp>'
        '<comp ref="R6"><value>3k3</value><footprint>Resistor_SMD:R_0603</footprint></comp>'
        '<comp ref="C3"><value>100nF 1.7V</value><footprint>X:0603</footprint></comp>'
        '<comp ref="Q1"><value>FET</value><footprint>X:Q</footprint></comp>'
        '<comp ref="Q2"><value>FET</value><footprint>X:Q</footprint></comp>'
        '<comp ref="Q3"><value>FET</value><footprint>X:Q</footprint></comp>'
        '<comp ref="Q4"><value>FET</value><footprint>X:Q</footprint></comp>'
        '<comp ref="Q5"><value>FET</value><footprint>X:Q</footprint></comp>'
        '<comp ref="Q6"><value>FET</value><footprint>X:Q</footprint></comp>'
        '<comp ref="U3"><value>MCU</value><footprint>X:QFN</footprint></comp>'
        '</components><nets>'
        '<net name="VIN"><node ref="J1" pin="1"/><node ref="C1" pin="1"/><node ref="U1" pin="1" pinfunction="VIN" pintype="power_in"/><node ref="R3" pin="1"/><node ref="Q1" pin="1"/><node ref="Q2" pin="1"/><node ref="Q3" pin="1"/></net>'
        '<net name="SW"><node ref="U1" pin="2" pinfunction="SW" pintype="power_out"/><node ref="L1" pin="1"/></net>'
        '<net name="FB"><node ref="U1" pin="3" pinfunction="FB" pintype="input"/><node ref="R1" pin="2"/><node ref="R2" pin="1"/></net>'
        '<net name="EN"><node ref="U1" pin="4" pinfunction="EN" pintype="input"/><node ref="R3" pin="2"/><node ref="R4" pin="1"/></net>'
        '<net name="+5V"><node ref="L1" pin="2"/><node ref="C2" pin="1"/><node ref="R1" pin="1"/><node ref="D1" pin="1"/><node ref="R5" pin="1"/></net>'
        '<net name="VD"><node ref="D1" pin="2"/><node ref="U2" pin="1" pinfunction="VIN" pintype="power_in"/></net>'
        '<net name="+3V3"><node ref="U2" pin="2" pinfunction="VOUT" pintype="power_out"/><node ref="U3" pin="1" pintype="power_in"/></net>'
        '<net name="DIV_MID"><node ref="R5" pin="2"/><node ref="R6" pin="1"/><node ref="C3" pin="1"/></net>'
        '<net name="GND"><node ref="C1" pin="2"/><node ref="C2" pin="2"/><node ref="U1" pin="5" pinfunction="GND"/><node ref="R2" pin="2"/><node ref="R4" pin="2"/><node ref="U2" pin="3" pinfunction="GND"/><node ref="R6" pin="2"/><node ref="C3" pin="2"/><node ref="U3" pin="2"/><node ref="Q4" pin="2"/><node ref="Q5" pin="2"/><node ref="Q6" pin="2"/></net>'
        '</nets></export>',
        encoding="utf-8",
    )
    fet_lim = {"vds_max": 100, "vgs_max": 20, "rds_hot_mohm": 5.0, "rds_is_hot": False, "t_on_ns": 30, "t_off_ns": 40, "qg_nc": 100, "qrr_nc": 80, "t_dead_ns": 200, "vsd_v": 1.0, "coss_pf": 1000, "tj_max": 150, "rth_jc": 1.5, "rth_cs": 0.5, "rth_sa": 40.0}
    spec = {
        "schema_version": 1, "ambient_c": [0, 80], "r_tol": 0.05,
        "supplies": {"VIN": {"connector": "J1", "v_range": [12.0, 24.0]}},
        "nets": {"VIN": {"class": "supply", "v_range": [12.0, 24.0]}, "+5V": {"class": "power_rail", "v_range": [4.8, 5.2]}, "VD": {"class": "power_rail", "v_range": [4.0, 4.7]}, "+3V3": {"class": "power_rail", "v_range": [3.2, 3.4]}},
        "nodes": {
            "U1": {"kind": "regulator_buck", "source": "DS", "limits": {"vin_min": 6, "vin_max": 36, "iout_max": 2.0, "ilim_min": 3.0, "fsw_khz": 400, "rds_hs_mohm": 200, "rds_ls_mohm": 150, "tj_max": 150, "rth_ja": 50, "vref": 0.8, "ven_rise_v": 1.5, "toff_min_ns": 100, "t_ss_ms": 0.05}},
            "L1": {"kind": "inductor", "source": "DS", "limits": {"isat_a": 3.0, "irms_a": 3.0, "dcr_mohm": 40}},
            "C1": {"kind": "capacitor", "source": "DS", "limits": {"i_rms_max_a": 0.3, "life_hours": 1000, "t_rated_c": 85}},
            "C2": {"kind": "capacitor", "source": "DS", "limits": {"c_eff_uf": 15.0, "esr_mohm": 200.0, "life_hours": 1000, "t_rated_c": 70}},
            "D1": {"kind": "diode", "source": "DS", "limits": {"i_max_a": 2.0, "vf_v": 0.5, "r_mohm": 50, "p_max_w": 0.5}},
            "U2": {"kind": "regulator_linear", "source": "DS", "limits": {"vin_max": 4.2, "vdo_v": 1.0, "iout_max": 1.0, "tj_max": 125, "rth_ja": 100, "iq_ma": 5.0}},
            **{f"Q{k}": {"kind": "mosfet_n", "source": "FET DS", "limits": dict(fet_lim)} for k in range(1, 7)},
        },
        "blocks": [
            {"name": "5V buck", "type": "buck", "ic": "U1", "in": "VIN", "out": "+5V", "ripple_max_mv": 50, "startup_load_a": 1.5, "parts": ["C1", "C2", "R1", "R2", "R3", "R4"]},
            {"name": "diode", "type": "series", "part": "D1", "in": "+5V", "out": "VD"},
            {"name": "3v3 ldo", "type": "linear", "ic": "U2", "in": "VD", "out": "+3V3"},
            {"name": "mcu", "type": "load", "in": "+3V3", "parts": ["U3", "R5", "R6", "C3"], "current_a": 1.0, "source": "DS"},
            {"name": "motor", "type": "three_phase_bridge", "in": "VIN", "high_fets": ["Q1", "Q2", "Q3"], "low_fets": ["Q4", "Q5", "Q6"],
             "current_a": 15.0, "bus_current_a": 10.0, "fsw_khz": 25.0, "vgs_drive_v": 22.0, "gate_supply_max_ma": 10.0,
             "thermal_group_rth_c_per_w": 8.0, "overshoot_v": 10.0, "source": "Motor DS"},
        ],
    }
    p = d / "full_phys.json"
    p.write_text(json.dumps(spec), encoding="utf-8")
    c, o, e = run("board_graph.py", "check", str(p), str(xml), "--checks", "c3,c4,c5,c6")
    has_spice = "[spice-unavailable]" not in o
    return [
        ("graph C3+C4 physics: buck FB/UVLO, LDO vin_max+dropout, cap RMS, MNA r_tol, Arrhenius life+overtemp, 3-phase Vgs+gate-drive",
         c == 1 and "Traceback" not in e and "[fb-divider]" in o and "[uvlo-too-high]" in o and "losses 7.28 W" in o
         and "[vin-range]" in o and "[ldo-dropout]" in o and "[cap-ripple-current]" in o and "0.574 A" in o and "[cap-overvoltage]" in o
         and "[series-power]" in o and "[cap-short-life]" in o and "[cap-overtemp]" in o and "[vgs-overvoltage]" in o and "[gate-drive-current]" in o),
        ("graph C5+C6 physics: buck ESR ripple + startup-inrush + switching ngspice .tran + shared-heatsink 3-phase thermal",
         c == 1 and "[ripple-exceeded]" in o and "299.5 mV" in o and "[startup-inrush]" in o
         and (not has_spice or ("[spice-buck-verified]" in o and "[spice-power-consistent]" in o and "I_rms=1.0" in o))
         and ("[over-temperature]" in o or "[thermal-runaway]" in o)),
    ]


def test_graph_numeric_guards(d: Path) -> list[tuple[str, bool]]:
    # Hand-computed guards: buck efficiency=0.80 (P_in=6.25 W exact), ton_min violation, CMOS LDO scaling,
    # dual-FET half_bridge + overshoot_v > vds_max, hotplug > 0.1 J, 100nF excluded from buck C_out.
    xml = d / "num.xml"
    xml.write_text(
        '<export><components>'
        '<comp ref="J1"><value>IN</value><footprint>X:J</footprint></comp>'
        '<comp ref="C0"><value>1000uF 63V</value><footprint>X:C</footprint></comp>'
        '<comp ref="U1"><value>BUCK</value><footprint>X:U</footprint></comp>'
        '<comp ref="L1"><value>10uH 3A</value><footprint>X:L</footprint></comp>'
        '<comp ref="C1"><value>100nF 16V</value><footprint>X:C</footprint></comp>'
        '<comp ref="U2"><value>LDO</value><footprint>X:U</footprint></comp>'
        '<comp ref="Q1"><value>DUALFET</value><footprint>X:Q</footprint></comp>'
        '<comp ref="U3"><value>LOAD</value><footprint>X:U</footprint></comp>'
        '</components><nets>'
        '<net name="VIN"><node ref="J1" pin="1"/><node ref="C0" pin="1"/><node ref="U1" pin="1" pinfunction="VIN" pintype="power_in"/><node ref="Q1" pin="1"/></net>'
        '<net name="SW"><node ref="U1" pin="2" pinfunction="SW" pintype="power_out"/><node ref="L1" pin="1"/></net>'
        '<net name="+5V"><node ref="L1" pin="2"/><node ref="C1" pin="1"/><node ref="U2" pin="1" pinfunction="VIN" pintype="power_in"/></net>'
        '<net name="+3V3"><node ref="U2" pin="2" pinfunction="VOUT" pintype="power_out"/><node ref="U3" pin="1" pintype="power_in"/></net>'
        '<net name="GND"><node ref="C0" pin="2"/><node ref="U1" pin="3" pinfunction="GND"/><node ref="C1" pin="2"/><node ref="U2" pin="3" pinfunction="GND"/><node ref="Q1" pin="2"/><node ref="U3" pin="2"/></net>'
        '</nets></export>',
        encoding="utf-8",
    )
    # 50V -> 5V @ 1A with efficiency=0.80 -> buck P_in = 5/0.80 = 6.25 W exact! (half_bridge draws 50V*0.5A=25W -> total P_in=31.25 W)
    # ton = 5 / 50 / 1MHz = 100 ns < ton_min 150 ns -> [ton-min]!
    # LDO: 5V->3.3V headroom 1.7V, vdo=2.0V @ 2A, cmos_pass=True at 1A -> need 1.0V <= 1.7V (PASS!); with cmos_pass=False -> 2.0V > 1.7V (FAIL!).
    # Dual FET half_bridge (high=Q1, low=Q1): V_in=50V + overshoot=60V = 110V > vds_max 100V -> [vds-max]!
    # Hot-plug: 1000uF @ 50V = 1.25 J > 0.1 J -> [hotplug-inrush]!
    spec = {
        "schema_version": 1, "ambient_c": [0, 50],
        "supplies": {"VIN": {"connector": "J1", "v_range": [50.0, 50.0]}},
        "nets": {"VIN": {"class": "supply", "v_range": [50.0, 50.0]}, "+5V": {"class": "power_rail", "v_range": [5.0, 5.0]}, "+3V3": {"class": "power_rail", "v_range": [3.3, 3.3]}},
        "nodes": {
            "U1": {"kind": "regulator_buck", "source": "DS", "limits": {"vin_min": 6, "vin_max": 60, "iout_max": 2.0, "ilim_min": 3.0, "fsw_khz": 1000, "rds_hs_mohm": 100, "rds_ls_mohm": 100, "tj_max": 150, "rth_ja": 50, "efficiency": 0.80, "ton_min_ns": 150}},
            "L1": {"kind": "inductor", "source": "DS", "limits": {"isat_a": 3.0, "irms_a": 3.0, "dcr_mohm": 50}},
            "U2": {"kind": "regulator_linear", "source": "DS", "limits": {"vin_max": 6.0, "vdo_v": 2.0, "iout_max": 2.0, "tj_max": 125, "rth_ja": 40, "cmos_pass": True}},
            "Q1": {"kind": "mosfet_n", "source": "DS", "limits": {"vds_max": 100, "rds_hot_mohm": 100, "rds_is_hot": False, "t_on_ns": 50, "t_off_ns": 50, "qg_nc": 50, "tj_max": 150, "rth_ja": 60}},
        },
        "blocks": [
            {"name": "5V buck", "type": "buck", "ic": "U1", "in": "VIN", "out": "+5V", "parts": ["C0", "C1"]},
            {"name": "3v3 ldo", "type": "linear", "ic": "U2", "in": "+5V", "out": "+3V3"},
            {"name": "load", "type": "load", "in": "+3V3", "parts": ["U3"], "current_a": 1.0, "source": "DS"},
            {"name": "hb", "type": "half_bridge", "in": "VIN", "high": "Q1", "low": "Q1", "current_a": 2.0, "bus_current_a": 0.5, "fsw_khz": 50.0, "overshoot_v": 60.0, "source": "DS"},
        ],
    }
    p1 = d / "num1.json"
    p1.write_text(json.dumps(spec), encoding="utf-8")
    c1, o1, e1 = run("board_graph.py", "check", str(p1), str(xml), "--checks", "c3,c4,c5,c6")

    spec_bjt = json.loads(json.dumps(spec))
    spec_bjt["nodes"]["U2"]["limits"]["cmos_pass"] = False
    p2 = d / "num2.json"
    p2.write_text(json.dumps(spec_bjt), encoding="utf-8")
    c2, o2, _ = run("board_graph.py", "check", str(p2), str(xml), "--checks", "c3,c4")

    return [
        ("graph numeric: buck efficiency=0.80 exact P_in=31.25 W, ton_min, dual-FET overshoot+thermal, 100nF excluded, hotplug 1.25 J",
         c1 == 1 and "Traceback" not in e1 and "P_in=31.25 W" in o1 and "[ton-min]" in o1
         and "[vds-max]" in o1 and "[ldo-dropout]" not in o1 and "[no-output-cap]" in o1
         and "[hotplug-inrush]" in o1 and "1.25 J" in o1 and "Q1: coupled T_J=" in o1),
        ("graph numeric: bipolar LDO (cmos_pass=False) does NOT scale dropout with current",
         c2 == 1 and "[ldo-dropout]" in o2),
    ]


def test_graph_deep_physics(d: Path) -> list[tuple[str, bool]]:
    # Targets surviving physics mutants directly with exact hand-computed values:
    # 1) Q_rr loss + heatsink chain (rth_jc+rth_cs+rth_sa) + dual-FET mult=2 + shared thermal_group_rth exact T_J
    # 2) Resistor high-temperature derating at T_A = 120 C (0603: 100 mW * (155-120)/85 = 41.2 mW < 50 mW -> VIOLATION)
    # 3) Buck inductor RMS limit violation, boost V_in >= V_out rejection, connector r_source_ohm & low_side switch
    # 4) Clean PCB pass (kills lo-0.02 <= v <= hi+0.02 mutant) + 2D KCL pour with real via (kills top_via[0] > 0 mutant)
    # 5) Standalone --block across C2, C5, C7 (kills target_block selected filter mutants)
    xml = d / "deep.xml"
    xml.write_text(
        '<export><components>'
        '<comp ref="J1"><value>IN</value><footprint>X:J</footprint></comp>'
        '<comp ref="Q1"><value>FET</value><footprint>X:Q</footprint></comp>'
        '<comp ref="R1"><value>2k</value><footprint>Resistor_SMD:R_0603_1608Metric</footprint></comp>'
        '<comp ref="U1"><value>RX</value><footprint>X:U</footprint></comp>'
        '</components><nets>'
        '<net name="VIN"><node ref="J1" pin="1"/><node ref="R1" pin="1"/><node ref="Q1" pin="3" pinfunction="D"/></net>'
        '<net name="SIG"><node ref="J1" pin="2" pinfunction="SIG_IN"/><node ref="U1" pin="1" pinfunction="IN" pintype="input"/></net>'
        '<net name="+3V3"><node ref="J1" pin="3"/><node ref="U1" pin="2" pinfunction="VDD" pintype="power_in"/></net>'
        '<net name="GND"><node ref="R1" pin="2"/><node ref="Q1" pin="2" pinfunction="S"/><node ref="U1" pin="3" pinfunction="GND"/></net>'
        '</nets></export>',
        encoding="utf-8",
    )
    # 1a. Q_rr = 2000 nC @ 50 V, 50 kHz -> P_qrr = 2000e-9 * 50 * 50e3 = 5.0 W alone!
    #     With rds=0.1mOhm (negligible), t_on=t_off=0, rth_jc=2, rth_cs=1, rth_sa=7 -> R_th = 10 C/W, T_A = 50 C.
    #     Dual-FET (high=Q1, low=Q1): the leg recovers once per cycle -> P_pkg = 5.0 W -> T_J = 50 + 5*10 = 100.0 C exact
    spec_qrr = {
        "schema_version": 1, "ambient_c": [0, 50],
        "supplies": {"VIN": {"connector": "J1", "v_range": [50.0, 50.0]}, "+3V3": {"connector": "J1", "v_range": [3.3, 3.3]}},
        "nets": {"VIN": {"class": "supply", "v_range": [50.0, 50.0]}, "+3V3": {"class": "supply", "v_range": [3.3, 3.3], "powered_when": "sw_off"}},
        "nodes": {
            "Q1": {"kind": "mosfet_n", "source": "DS", "limits": {
                "vds_max": 100, "rds_hot_mohm": 0.1, "rds_is_hot": True, "t_on_ns": 0.001, "t_off_ns": 0.001,
                "qg_nc": 10, "qrr_nc": 2000, "tj_max": 95, "rth_jc": 2.0, "rth_cs": 1.0, "rth_sa": 7.0,
            }},
            "J1": {"kind": "connector", "source": "DS", "limits": {"v_abs_max": 5.5},
                   "pin_specs": {"SIG_IN": {"role": "cmos_out", "logic": "CMOS_3V3", "r_source_ohm": 1000.0}}},
            "U1": {"kind": "ic", "source": "DS", "limits": {"tj_max": 125},
                   "pin_specs": {"IN": {"role": "cmos_in", "domain": "+3V3", "logic": "CMOS_3V3", "clamp_max_ma": 5.0}}},
        },
        "blocks": [
            {"name": "hb_qrr", "type": "half_bridge", "in": "VIN", "high": "Q1", "low": "Q1",
             "current_a": 1.0, "bus_current_a": 0.5, "fsw_khz": 50.0, "overshoot_v": 5.0, "source": "DS"},
            {"name": "rx", "type": "load", "in": "+3V3", "parts": ["U1", "R1"], "current_a": 0.01, "source": "DS"},
        ],
    }
    p_qrr = d / "qrr.json"
    p_qrr.write_text(json.dumps(spec_qrr), encoding="utf-8")
    c_qrr, o_qrr, e_qrr = run("board_graph.py", "check", str(p_qrr), str(xml), "--checks", "c2,c3,c6")

    # 1b. Shared thermal group exact check: group_rth=5.0 C/W, local=rth_jc+rth_cs=3.0 C/W, P_pkg=5W -> T_island=50+25=75, T_J=75+15=90.0 C
    spec_grp = json.loads(json.dumps(spec_qrr))
    spec_grp["blocks"][0]["thermal_group_rth_c_per_w"] = 5.0
    p_grp = d / "grp.json"
    p_grp.write_text(json.dumps(spec_grp), encoding="utf-8")
    c_grp, o_grp, e_grp = run("board_graph.py", "check", str(p_grp), str(xml), "--checks", "c6")

    # 2. Resistor high-temperature derating: 10V across 2k 0603 = 50 mW; at T_A=120C, 0603 limit = 100*(155-120)/85 = 41.2 mW -> VIOLATION!
    spec_der = json.loads(json.dumps(spec_qrr))
    spec_der["ambient_c"] = [0, 120]
    spec_der["supplies"]["VIN"]["v_range"] = [10.0, 10.0]
    spec_der["nets"]["VIN"]["v_range"] = [10.0, 10.0]
    spec_der["blocks"] = [{"name": "low_sw", "type": "switch", "low_side": True, "part": "Q1", "in": "VIN", "current_a": 1.0, "overshoot_v": 2.0, "source": "DS"},
                          {"name": "rx", "type": "load", "in": "+3V3", "parts": ["U1", "R1"], "current_a": 0.01, "source": "DS"}]
    p_der = d / "der.json"
    p_der.write_text(json.dumps(spec_der), encoding="utf-8")
    c_der, o_der, e_der = run("board_graph.py", "check", str(p_der), str(xml), "--checks", "c1,c3,c4")

    # 3. Clean PCB with wide trace + 2D KCL pour WITH a stitching via between F.Cu and B.Cu -> rc=0, max via share reported!
    cpcb_xml = d / "clean_pcb.xml"
    cpcb_xml.write_text(
        '<export><components>'
        '<comp ref="J1"><value>IN</value><footprint>X:J</footprint></comp>'
        '<comp ref="F1"><value>5A</value><footprint>X:F</footprint></comp>'
        '<comp ref="U1"><value>BUCK</value><footprint>X:SO8</footprint></comp>'
        '<comp ref="L1"><value>22uH 5A</value><footprint>X:L</footprint></comp>'
        '<comp ref="C1"><value>22uF 50V</value><footprint>X:C</footprint></comp>'
        '<comp ref="U2"><value>LOAD</value><footprint>X:U</footprint></comp>'
        '</components><nets>'
        '<net name="VIN"><node ref="J1" pin="1"/><node ref="F1" pin="1"/></net>'
        '<net name="VBUS"><node ref="F1" pin="2"/><node ref="U1" pin="1" pinfunction="VIN" pintype="power_in"/></net>'
        '<net name="SW"><node ref="U1" pin="2" pinfunction="SW" pintype="power_out"/><node ref="L1" pin="1"/></net>'
        '<net name="+5V"><node ref="L1" pin="2"/><node ref="C1" pin="1"/><node ref="U2" pin="1" pintype="power_in"/></net>'
        '<net name="GND"><node ref="U1" pin="3" pinfunction="GND"/><node ref="C1" pin="2"/><node ref="U2" pin="2"/></net>'
        '</nets></export>',
        encoding="utf-8",
    )
    cpcb = d / "clean_pcb.kicad_pcb"
    cpcb.write_text(
        BOARD4 % (100, 100)
        + '  (net 1 "VIN") (net 2 "VBUS") (net 3 "SW") (net 4 "+5V") (net 5 "GND")\n'
        + '  (footprint "X:J" (layer "F.Cu") (at 10 10) (property "Reference" "J1") (pad "1" smd rect (at 0 0) (size 2 2) (layers "F.Cu") (net 1 "VIN")))\n'
        + '  (footprint "X:F" (layer "F.Cu") (at 20 10) (property "Reference" "F1") (pad "1" smd rect (at 0 0) (size 2 2) (layers "F.Cu") (net 1 "VIN")) (pad "2" smd rect (at 4 0) (size 2 2) (layers "F.Cu") (net 2 "VBUS")))\n'
        + '  (footprint "X:SO8" (layer "F.Cu") (at 20 30) (property "Reference" "U1") (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "VBUS")) (pad "2" smd rect (at 2 0) (size 1 1) (layers "F.Cu") (net 3 "SW")) (pad "3" smd rect (at 0 3) (size 1 1) (layers "F.Cu") (net 5 "GND")))\n'
        + '  (footprint "X:L" (layer "F.Cu") (at 30 30) (property "Reference" "L1") (pad "1" smd rect (at 0 0) (size 1 1) (layers "B.Cu") (net 3 "SW")) (pad "2" smd rect (at 4 0) (size 1 1) (layers "F.Cu") (net 4 "+5V")))\n'
        + '  (footprint "X:C" (layer "F.Cu") (at 40 30) (property "Reference" "C1") (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 4 "+5V")) (pad "2" smd rect (at 0 3) (size 1 1) (layers "F.Cu") (net 5 "GND")))\n'
        + '  (footprint "X:U" (layer "F.Cu") (at 50 30) (property "Reference" "U2") (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 4 "+5V")) (pad "2" smd rect (at 0 3) (size 1 1) (layers "F.Cu") (net 5 "GND")))\n'
        + '  (segment (start 34 30) (end 50 30) (width 1.0) (layer "F.Cu") (net 4))\n'
        + '  (segment (start 24 10) (end 24 20) (width 1.0) (layer "F.Cu") (net 2))\n'
        + '  (segment (start 24 20) (end 20 20) (width 1.0) (layer "F.Cu") (net 2))\n'
        + '  (segment (start 20 20) (end 20 30) (width 1.0) (layer "F.Cu") (net 2))\n'
        + '  (segment (start 10 10) (end 20 10) (width 2.0) (layer "F.Cu") (net 1))\n'
        + '  (via (at 26 30) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 3))\n'
        + '  (zone (net 3) (net_name "SW") (layer "F.Cu") (filled_polygon (layer "F.Cu") (pts (xy 21 28) (xy 28 28) (xy 28 32) (xy 21 32))))\n'
        + '  (zone (net 3) (net_name "SW") (layer "B.Cu") (filled_polygon (layer "B.Cu") (pts (xy 24 28) (xy 32 28) (xy 32 32) (xy 24 32))))\n'
        + ')\n',
        encoding="utf-8",
    )
    cspec = {
        "schema_version": 1, "ambient_c": [0, 50], "copper_oz": [2.0, 1.0],
        "supplies": {"VIN": {"connector": "J1", "v_range": [12.0, 12.0]}},
        "nets": {"VIN": {"class": "supply", "v_range": [12.0, 12.0]}, "VBUS": {"class": "power_rail", "v_range": [11.8, 12.1]}, "+5V": {"class": "power_rail", "v_range": [4.9, 5.1]}},
        "nodes": {
            "F1": {"kind": "fuse", "source": "DS", "limits": {"i_max_a": 5.0, "r_mohm": 10.0, "p_max_w": 1.0}},
            "U1": {"kind": "regulator_buck", "source": "DS", "limits": {"vin_min": 6, "vin_max": 30, "iout_max": 3.0, "ilim_min": 4.0, "fsw_khz": 400, "rds_hs_mohm": 80, "rds_ls_mohm": 60, "tj_max": 150, "rth_ja": 40}},
            "L1": {"kind": "inductor", "source": "DS", "limits": {"isat_a": 5.0, "irms_a": 0.4, "dcr_mohm": 30}},
        },
        "blocks": [
            {"name": "fuse", "type": "series", "part": "F1", "in": "VIN", "out": "VBUS"},
            {"name": "5V buck", "type": "buck", "ic": "U1", "in": "VBUS", "out": "+5V", "parts": ["C1"]},
            {"name": "load", "type": "load", "in": "+5V", "parts": ["U2"], "current_a": 0.5, "source": "DS"},
        ],
    }
    p_cp = d / "clean_pcb.json"
    p_cp.write_text(json.dumps(cspec), encoding="utf-8")
    c_cp7, o_cp7, e_cp7 = run("board_graph.py", "check", str(p_cp), str(cpcb_xml), "--board", str(cpcb), "--checks", "c3,c7")
    c_irms, o_irms, _ = run("board_graph.py", "check", str(p_cp), str(cpcb_xml), "--checks", "c3,c4")
    c_blk, o_blk, _ = run("board_graph.py", "check", str(p_cp), str(cpcb_xml), "--block", "5V buck", "--checks", "c5,c7")
    has_spice_blk = "[spice-unavailable]" not in o_blk

    return [
        ("graph deep: Q_rr=5W * dual-FET once per leg * (rth_jc+cs+sa=10) -> exact T_J=100.0 C + r_source_ohm=1k limits back-feed to 3.00 mA",
         c_qrr == 1 and "Traceback" not in e_qrr and "T_J=100.0 C" in o_qrr and "3.00 mA" in o_qrr and "[clamped-current-limited]" in o_qrr),
        ("graph deep: shared thermal_group_rth=5.0 C/W -> exact T_J=90.0 C",
         c_grp == 0 and "Traceback" not in e_grp and "T_J=90.0 C" in o_grp),
        ("graph deep: low_side switch passes C1 + 120C ambient derates 0603 R1 to 41 mW (< 50 mW VIOLATION)",
         c_der == 1 and "Traceback" not in e_der and "[wiring-mismatch]" not in o_der and "[resistor-stress]" in o_der and "41 mW" in o_der),
        ("graph deep: clean PCB passes C3+C7 with F.Cu->B.Cu pour via share 100%, buck inductor-rms caught, standalone --block C5/C7 runs",
         c_cp7 == 0 and "Traceback" not in e_cp7 and "max via share 100%" in o_cp7
         and c_irms == 1 and "[inductor-rms]" in o_irms and (c_blk == 0 if has_spice_blk else c_blk == 2) and "standalone" not in e_cp7),
    ]


def test_graph_c5_c6(d: Path) -> list[tuple[str, bool]]:
    # 1. C5: LC filter Middlebrook + live ngspice AC & DC/MNA cross-verification
    flt_xml = d / "flt.xml"
    flt_xml.write_text(
        '<export><components>'
        '<comp ref="J1"><value>IN</value><footprint>X:J</footprint></comp>'
        '<comp ref="L1"><value>10uH 5A</value><footprint>X:L</footprint></comp>'
        '<comp ref="C1"><value>10uF 50V</value><footprint>X:C</footprint></comp>'
        '<comp ref="R1"><value>10k</value><footprint>Resistor_SMD:R_0603</footprint></comp>'
        '<comp ref="R2"><value>10k</value><footprint>Resistor_SMD:R_0603</footprint></comp>'
        '<comp ref="U1"><value>LOAD</value><footprint>X:U</footprint></comp>'
        '</components><nets>'
        '<net name="VIN"><node ref="J1" pin="1"/><node ref="L1" pin="1"/></net>'
        '<net name="VF"><node ref="L1" pin="2"/><node ref="C1" pin="1"/><node ref="R1" pin="1"/><node ref="U1" pin="1" pintype="power_in"/></net>'
        '<net name="MID"><node ref="R1" pin="2"/><node ref="R2" pin="1"/></net>'
        '<net name="GND"><node ref="C1" pin="2"/><node ref="R2" pin="2"/><node ref="U1" pin="2"/></net>'
        '</nets></export>',
        encoding="utf-8",
    )
    # Undamped 10uH + 10uF (c_eff=10uF) with DCR=50mOhm -> Q=20, |Z_out| peak ~ 20 ohm >> Z_in = 12V/2A = 6 ohm -> VIOLATION + ngspice AC verified
    flt_bad = {
        "schema_version": 1, "ambient_c": [0, 50],
        "supplies": {"VIN": {"connector": "J1", "v_range": [12.0, 12.0]}},
        "nets": {"VIN": {"class": "supply", "v_range": [12.0, 12.0]}, "VF": {"class": "power_rail", "v_range": [11.5, 12.1]}},
        "nodes": {
            "L1": {"kind": "inductor", "source": "L DS", "limits": {"dcr_mohm": 50, "isat_a": 5.0, "irms_a": 5.0}},
            "C1": {"kind": "capacitor", "source": "C DS", "limits": {"c_eff_uf": 10.0}},
        },
        "blocks": [
            {"name": "lc_in", "type": "filter", "l": "L1", "in": "VIN", "out": "VF"},
            {"name": "load", "type": "load", "in": "VF", "parts": ["U1", "R1", "R2"], "current_a": 2.0, "source": "DS"},
        ],
    }
    flt_ok = json.loads(json.dumps(flt_bad))
    flt_ok["blocks"][0].update({"damping_ohm": 1.0, "damping_c_uf": 47.0})  # damped |Z_out| ~ 1.4 ohm <= 3 ohm (50% of 6 ohm)

    pf_bad, pf_ok = d / "flt_bad.json", d / "flt_ok.json"
    pf_bad.write_text(json.dumps(flt_bad), encoding="utf-8")
    pf_ok.write_text(json.dumps(flt_ok), encoding="utf-8")
    c_fb, o_fb, e_fb = run("board_graph.py", "check", str(pf_bad), str(flt_xml), "--checks", "c3,c5")
    c_fo, o_fo, e_fo = run("board_graph.py", "check", str(pf_ok), str(flt_xml), "--checks", "c3,c5")

    # 2. C6: Coupled electro-thermal fixed point vs thermal runaway
    sw_xml = d / "sw.xml"
    sw_xml.write_text(
        '<export><components>'
        '<comp ref="J1"><value>IN</value><footprint>X:J</footprint></comp>'
        '<comp ref="Q1"><value>FET</value><footprint>X:Q</footprint></comp>'
        '</components><nets>'
        '<net name="VIN"><node ref="J1" pin="1"/><node ref="Q1" pin="1" pinfunction="D"/></net>'
        '<net name="GND"><node ref="Q1" pin="2" pinfunction="S"/></net>'
        '</nets></export>',
        encoding="utf-8",
    )
    # Converging coupled over-temp: T_A=50, R_thJA=100, I=1A, R_DS(25)=500mOhm, alpha=0.006 -> exact closed form T_J = 132.14 C > 125 C!
    th_over = {
        "schema_version": 1, "ambient_c": [0, 50],
        "supplies": {"VIN": {"connector": "J1", "v_range": [12.0, 12.0]}},
        "nets": {"VIN": {"class": "supply", "v_range": [12.0, 12.0]}},
        "nodes": {"Q1": {"kind": "mosfet_n", "source": "FET DS", "limits": {"vds_max": 30, "rds_hot_mohm": 500, "rds_is_hot": False, "rds_alpha": 0.006, "tj_max": 125, "rth_ja": 100}}},
        "blocks": [{"name": "sw", "type": "switch", "part": "Q1", "in": "VIN", "current_a": 1.0, "source": "DS"}],
    }
    # Diverging thermal runaway: I=4A, R_DS(25)=200mOhm, R_thJA=80, alpha=0.008 -> loop gain 2.048 > 1 -> thermal-runaway!
    th_run = json.loads(json.dumps(th_over))
    th_run["nodes"]["Q1"]["limits"].update({"rds_hot_mohm": 200, "rds_alpha": 0.008, "rth_ja": 80})
    th_run["blocks"][0]["current_a"] = 4.0

    pt_ov, pt_rn = d / "th_ov.json", d / "th_rn.json"
    pt_ov.write_text(json.dumps(th_over), encoding="utf-8")
    pt_rn.write_text(json.dumps(th_run), encoding="utf-8")
    c_tov, o_tov, e_tov = run("board_graph.py", "check", str(pt_ov), str(sw_xml), "--checks", "c6")
    c_trn, o_trn, e_trn = run("board_graph.py", "check", str(pt_rn), str(sw_xml), "--checks", "c6")

    has_spice = "[spice-unavailable]" not in o_fo
    return [
        ("graph C5: undamped LC filter caught as Middlebrook violation + ngspice AC/MNA/power verified",
         c_fb == 1 and "Traceback" not in e_fb and "[filter-unstable]" in o_fb
         and (not has_spice or ("[spice-filter-verified]" in o_fb and "[spice-mna-verified]" in o_fb and "[spice-power-consistent]" in o_fb))),
        ("graph C5: damped LC filter passes Middlebrook + ngspice AC verification",
         (c_fo == 0 if has_spice else c_fo == 2) and "Traceback" not in e_fo and "[filter-damping]" in o_fo),
        ("graph C6: coupled R_DS(T_J) catches T_J=132.1 C > 125 C (where uncoupled 100 C would pass)",
         c_tov == 1 and "Traceback" not in e_tov and "[over-temperature]" in o_tov and "132.1 C" in o_tov),
        ("graph C6: positive-feedback thermal runaway detected explicitly",
         c_trn == 1 and "Traceback" not in e_trn and "[thermal-runaway]" in o_trn),
    ]


def test_graph_crystals(d: Path) -> list[tuple[str, bool]]:
    # ST AN2867 crystal tests: good 16 MHz 9 pF (C1=C2=12pF -> CL=9pF) vs bad C_L (33pF -> 19.5pF), bad GM, overdrive
    def mk_crys(cval: str, extra_lim: dict, tag: str):
        xml = d / f"crys_{tag}.xml"
        xml.write_text(
            f'<export><components>'
            f'<comp ref="J1"><value>IN</value><footprint>X:J</footprint></comp>'
            f'<comp ref="Y1"><value>16MHz 9pF</value><footprint>X:Y</footprint></comp>'
            f'<comp ref="C1"><value>{cval}</value><footprint>X:0603</footprint></comp>'
            f'<comp ref="C2"><value>{cval}</value><footprint>X:0603</footprint></comp>'
            f'<comp ref="U1"><value>MCU</value><footprint>X:U</footprint></comp>'
            f'</components><nets>'
            f'<net name="+3V3"><node ref="J1" pin="1"/><node ref="U1" pin="1" pintype="power_in"/></net>'
            f'<net name="XIN"><node ref="Y1" pin="1"/><node ref="C1" pin="1"/><node ref="U1" pin="2"/></net>'
            f'<net name="XOUT"><node ref="Y1" pin="3"/><node ref="C2" pin="1"/><node ref="U1" pin="3"/></net>'
            f'<net name="GND"><node ref="C1" pin="2"/><node ref="C2" pin="2"/><node ref="Y1" pin="2"/><node ref="U1" pin="4"/></net>'
            f'</nets></export>',
            encoding="utf-8",
        )
        spec = {
            "schema_version": 1, "ambient_c": [0, 50],
            "supplies": {"+3V3": {"connector": "J1", "v_range": [3.3, 3.3]}},
            "nets": {"+3V3": {"class": "supply", "v_range": [3.3, 3.3]}},
            "nodes": {"Y1": {"kind": "crystal", "source": "XTAL DS", "limits": {"esr_ohm": 60, "c0_pf": 3, "gm_ma_v": 10, **extra_lim}}},
            "blocks": [{"name": "mcu", "type": "load", "in": "+3V3", "parts": ["U1", "Y1", "C1", "C2"], "current_a": 0.05, "source": "DS"}],
        }
        sp = d / f"crys_{tag}.json"
        sp.write_text(json.dumps(spec), encoding="utf-8")
        return run("board_graph.py", "check", str(sp), str(xml), "--checks", "c3,c5")

    c_ok, o_ok, e_ok = mk_crys("12pF", {}, "ok")
    has_spice_ok = "[spice-unavailable]" not in o_ok
    c_ok_ns, _, e_ok_ns = run("board_graph.py", "check", str(d / "crys_ok.json"), str(d / "crys_ok.xml"), "--checks", "c3,c5", "--allow-no-spice")
    c_bad, o_bad, e_bad = mk_crys("33pF", {"gm_ma_v": 0.5, "vpp": 3.3, "dl_max_uw": 50}, "bad")
    return [
        ("graph C5 crystal: 16MHz 9pF with 12pF/12pF + 3pF stray matches C_L=9.0pF and passes GM",
         (c_ok == 0 if has_spice_ok else c_ok == 2) and c_ok_ns == 0
         and "Traceback" not in e_ok and "Traceback" not in e_ok_ns
         and "[crystal-cl-ok]" in o_ok and "[crystal-gain-ok]" in o_ok),
        ("graph C5 crystal: 33pF caps + low gm + high vpp caught as C_L mismatch, gain margin & overdrive",
         c_bad == 1 and "Traceback" not in e_bad and "[crystal-cl-mismatch]" in o_bad
         and "[crystal-gain-margin]" in o_bad and "[crystal-overdrive]" in o_bad),
    ]


def test_graph_c7(d: Path) -> list[tuple[str, bool]]:
    # 1. Single-fault FMEA: 56V battery sense divider -> MCU 3.3V ADC pin
    #    Case A: R_top=10k, R_bot=560 -> if R_bot opens, I_clamp = (56 - 3.6)/10k = 5.24 mA > 2 mA -> VIOLATION!
    #    Case B: R_top=100k, R_bot=5.6k -> if R_bot opens, I_clamp = (56 - 3.6)/100k = 0.52 mA <= 2 mA -> SAFE!
    def make_sense(r_top: str, r_bot: str, tag: str):
        xml = d / f"fmea_{tag}.xml"
        xml.write_text(
            f'<export><components>'
            f'<comp ref="J1"><value>BAT</value><footprint>X:J</footprint></comp>'
            f'<comp ref="R1"><value>{r_top}</value><footprint>Resistor_SMD:R_0603</footprint></comp>'
            f'<comp ref="R2"><value>{r_bot}</value><footprint>Resistor_SMD:R_0603</footprint></comp>'
            f'<comp ref="U1"><value>MCU</value><footprint>X:QFN</footprint></comp>'
            f'</components><nets>'
            f'<net name="VBAT"><node ref="J1" pin="1"/><node ref="R1" pin="1"/></net>'
            f'<net name="+3V3"><node ref="J1" pin="2"/><node ref="U1" pin="1" pinfunction="VDD" pintype="power_in"/></net>'
            f'<net name="SENSE"><node ref="R1" pin="2"/><node ref="R2" pin="1"/><node ref="U1" pin="2" pinfunction="ADC0" pintype="input"/></net>'
            f'<net name="GND"><node ref="R2" pin="2"/><node ref="U1" pin="3" pinfunction="GND"/></net>'
            f'</nets></export>',
            encoding="utf-8",
        )
        spec = {
            "schema_version": 1, "ambient_c": [0, 50],
            "supplies": {"VBAT": {"connector": "J1", "v_range": [56.0, 56.0]}, "+3V3": {"connector": "J1", "v_range": [3.3, 3.3]}},
            "nets": {"VBAT": {"class": "supply", "v_range": [56.0, 56.0]}, "+3V3": {"class": "supply", "v_range": [3.3, 3.3]}},
            "nodes": {"U1": {"kind": "ic", "source": "MCU DS", "limits": {"tj_max": 125},
                             "pin_specs": {"ADC0": {"role": "analog_in", "domain": "+3V3", "clamp_max_ma": 2.0}}}},
            "blocks": [{"name": "mcu", "type": "load", "in": "+3V3", "parts": ["U1", "R1", "R2"], "current_a": 0.05, "source": "DS"}],
        }
        sp = d / f"fmea_{tag}.json"
        sp.write_text(json.dumps(spec), encoding="utf-8")
        return run("board_graph.py", "check", str(sp), str(xml), "--checks", "c3,c7")

    c_fa, o_fa, e_fa = make_sense("10k", "560", "bad")
    c_fb, o_fb, e_fb = make_sense("100k", "5k6", "safe")

    # 2. PCB back-annotation + loop L*di/dt ringing overvoltage test
    #    4-layer board: 100 mm perimeter hot loop -> ~50 nH; at di/dt = 1.0 A/ns -> 50 V spike; V_in=60 V -> 110 V > 100 V limit!
    #    And a thin 0.1 mm track carrying 3 A -> IPC-2221 copper capacity VIOLATION + resistance back-annotated!
    pcb_xml = d / "pcb_c7.xml"
    pcb_xml.write_text(
        '<export><components>'
        '<comp ref="J1"><value>IN</value><footprint>X:J</footprint></comp>'
        '<comp ref="U1"><value>BUCK</value><footprint>X:SO8</footprint></comp>'
        '<comp ref="L1"><value>22uH 5A</value><footprint>X:L</footprint></comp>'
        '<comp ref="C1"><value>10uF 100V</value><footprint>X:C</footprint></comp>'
        '<comp ref="U2"><value>LOAD</value><footprint>X:U</footprint></comp>'
        '</components><nets>'
        '<net name="VIN"><node ref="J1" pin="1"/><node ref="U1" pin="1" pinfunction="VIN" pintype="power_in"/><node ref="C1" pin="1"/></net>'
        '<net name="SW"><node ref="U1" pin="2" pinfunction="SW" pintype="power_out"/><node ref="L1" pin="1"/></net>'
        '<net name="+15V"><node ref="L1" pin="2"/><node ref="U2" pin="1" pintype="power_in"/></net>'
        '<net name="GND"><node ref="U1" pin="3" pinfunction="GND"/><node ref="C1" pin="2"/><node ref="U2" pin="2"/></net>'
        '</nets></export>',
        encoding="utf-8",
    )
    pcb_file = d / "c7.kicad_pcb"
    pcb_file.write_text(
        BOARD4 % (120, 120)
        + '  (net 1 "VIN") (net 2 "SW") (net 3 "+15V") (net 4 "GND")\n'
        + '  (footprint "X:SO8" (layer "F.Cu") (at 10 10)\n'
        + '    (property "Reference" "U1")\n'
        + '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "VIN"))\n'
        + '    (pad "2" smd rect (at 2 0) (size 1 1) (layers "F.Cu") (net 2 "SW"))\n'
        + '    (pad "3" smd rect (at 0 2) (size 1 1) (layers "F.Cu") (net 4 "GND")))\n'
        + '  (footprint "X:L" (layer "F.Cu") (at 40 10)\n'
        + '    (property "Reference" "L1")\n'
        + '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "SW"))\n'
        + '    (pad "2" smd rect (at 5 0) (size 1 1) (layers "F.Cu") (net 3 "+15V")))\n'
        + '  (footprint "X:C" (layer "F.Cu") (at 60 10)\n'
        + '    (property "Reference" "C1")\n'
        + '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "VIN"))\n'
        + '    (pad "2" smd rect (at 0 2) (size 1 1) (layers "F.Cu") (net 4 "GND")))\n'
        + '  (segment (start 12 10) (end 40 10) (width 0.1) (layer "F.Cu") (net 2))\n'
        + ')\n',
        encoding="utf-8",
    )
    pcb_spec = {
        "schema_version": 1, "ambient_c": [0, 50], "copper_oz": [1.0, 0.5],
        "supplies": {"VIN": {"connector": "J1", "v_range": [60.0, 60.0]}},
        "nets": {"VIN": {"class": "supply", "v_range": [60.0, 60.0]}, "+15V": {"class": "power_rail", "v_range": [14.5, 15.5]}},
        "nodes": {
            "U1": {"kind": "regulator_buck", "source": "TI DS", "limits": {"vin_min": 6, "vin_max": 100, "iout_max": 5, "ilim_min": 6, "fsw_khz": 400, "rds_hs_mohm": 100, "rds_ls_mohm": 100, "tj_max": 150, "rth_ja": 40}},
            "L1": {"kind": "inductor", "source": "L DS", "limits": {"isat_a": 5, "irms_a": 5, "dcr_mohm": 30}},
        },
        "blocks": [
            {"name": "15V buck", "type": "buck", "stage": "layout_locked", "ic": "U1", "in": "VIN", "out": "+15V",
             "critical_loops": [{"name": "hot", "pins": ["C1.1", "U1.1", "U1.2", "C1.2"], "max_l_nh": 20.0, "di_dt_a_ns": 1.0}]},
            {"name": "load", "type": "load", "in": "+15V", "parts": ["U2"], "current_a": 3.0, "source": "DS"},
        ],
    }
    p_pcb = d / "pcb_c7.json"
    p_pcb.write_text(json.dumps(pcb_spec), encoding="utf-8")
    c_p7, o_p7, e_p7 = run("board_graph.py", "check", str(p_pcb), str(pcb_xml), "--board", str(pcb_file), "--checks", "c3,c7")

    return [
        ("graph C7 FMEA: 56V divider R_bot open with 10k R_top kills MCU clamp (5.24 mA > 2 mA)",
         c_fa == 1 and "Traceback" not in e_fa and "[fmea-divider-open-clamp]" in o_fa and "5.24 mA" in o_fa),
        ("graph C7 FMEA: 56V divider R_bot open with 100k R_top is single-fault safe (0.52 mA <= 2 mA)",
         c_fb == 0 and "Traceback" not in e_fb and "[fmea-divider-open-safe]" in o_fb and "0.52 mA" in o_fb),
        ("graph C7 PCB: thin SW track capacity + back-annotated R + hot-loop L*di/dt overvoltage caught",
         c_p7 == 1 and "Traceback" not in e_p7 and "[pcb-copper-capacity]" in o_p7
         and "[pcb-copper-backannotate]" in o_p7 and "[loop-inductance]" in o_p7 and "~51.0 nH" in o_p7 and "[pcb-ringing-overvoltage]" in o_p7),
    ]


def test_graph_c7_extra(d: Path) -> list[tuple[str, bool]]:
    # 1. HV clearance (< 0.5 mm for 60 V) + multi-segment via path + copper R causing rail-drift + 2D pour back-annotation + buck FB FMEA
    xml = d / "c7_ex.xml"
    xml.write_text(
        '<export><components>'
        '<comp ref="J1"><value>IN</value><footprint>X:J</footprint></comp>'
        '<comp ref="F1"><value>5A</value><footprint>X:F</footprint></comp>'
        '<comp ref="U1"><value>BUCK</value><footprint>X:SO8</footprint></comp>'
        '<comp ref="L1"><value>22uH 5A</value><footprint>X:L</footprint></comp>'
        '<comp ref="R1"><value>100k</value><footprint>X:0603</footprint></comp>'
        '<comp ref="R2"><value>10k</value><footprint>X:0603</footprint></comp>'
        '<comp ref="C1"><value>10uF 25V</value><footprint>X:C</footprint></comp>'
        '<comp ref="U2"><value>LOAD</value><footprint>X:U</footprint></comp>'
        '</components><nets>'
        '<net name="VIN"><node ref="J1" pin="1"/><node ref="F1" pin="1"/></net>'
        '<net name="VBUS"><node ref="F1" pin="2"/><node ref="U1" pin="1" pinfunction="VIN" pintype="power_in"/></net>'
        '<net name="SW"><node ref="U1" pin="2" pinfunction="SW" pintype="power_out"/><node ref="L1" pin="1"/></net>'
        '<net name="FB"><node ref="U1" pin="3" pinfunction="FB" pintype="input"/><node ref="R1" pin="2"/><node ref="R2" pin="1"/></net>'
        '<net name="+15V"><node ref="L1" pin="2"/><node ref="R1" pin="1"/><node ref="C1" pin="1"/><node ref="U2" pin="1" pintype="power_in"/></net>'
        '<net name="GND"><node ref="U1" pin="4" pinfunction="GND"/><node ref="R2" pin="2"/><node ref="C1" pin="2"/><node ref="U2" pin="2"/></net>'
        '</nets></export>',
        encoding="utf-8",
    )
    # VIN: 160V segment passes 0.90 mm edge-to-edge from U2.2 (GND) pad -> hv-clearance VIOLATION (< 1.25 mm for >=150 V)!
    # VIN also runs 100 mm on 0.1 mm F.Cu + via to B.Cu -> R_cu ~ 545 mOhm drops > 240 mV and triggers pcb-rail-drift-after-copper!
    # SW uses a filled copper zone pour -> 2D KCL pour solver runs live!
    pcb = d / "c7_ex.kicad_pcb"
    pcb.write_text(
        BOARD4 % (150, 120)
        + '  (net 1 "VIN") (net 2 "VBUS") (net 3 "SW") (net 4 "+15V") (net 5 "GND")\n'
        + '  (footprint "X:J" (layer "F.Cu") (at 10 10) (property "Reference" "J1") (pad "1" smd rect (at 0 0) (size 2 2) (layers "F.Cu") (net 1 "VIN")))\n'
        + '  (footprint "X:F" (layer "F.Cu") (at 110 10) (property "Reference" "F1") (pad "1" smd rect (at 0 0) (size 2 2) (layers "B.Cu") (net 1 "VIN")) (pad "2" smd rect (at 4 0) (size 2 2) (layers "F.Cu") (net 2 "VBUS")))\n'
        + '  (footprint "X:SO8" (layer "F.Cu") (at 20 40) (property "Reference" "U1") (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "VBUS")) (pad "2" smd rect (at 2 0) (size 1 1) (layers "F.Cu") (net 3 "SW")))\n'
        + '  (footprint "X:L" (layer "F.Cu") (at 30 40) (property "Reference" "L1") (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 3 "SW")) (pad "2" smd rect (at 4 0) (size 1 1) (layers "F.Cu") (net 4 "+15V")))\n'
        + '  (footprint "X:U" (layer "F.Cu") (at 50 11.45) (property "Reference" "U2") (pad "2" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 5 "GND")))\n'
        + '  (segment (start 10 10) (end 60 10) (width 0.1) (layer "F.Cu") (net 1))\n'
        + '  (via (at 60 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))\n'
        + '  (segment (start 60 10) (end 110 10) (width 0.1) (layer "B.Cu") (net 1))\n'
        + '  (zone (net 3) (net_name "SW") (layer "F.Cu") (filled_polygon (layer "F.Cu") (pts (xy 21 38) (xy 32 38) (xy 32 42) (xy 21 42))))\n'
        + ')\n',
        encoding="utf-8",
    )
    spec = {
        "schema_version": 1, "ambient_c": [0, 50], "copper_oz": [1.0, 0.5],
        "supplies": {"VIN": {"connector": "J1", "v_range": [160.0, 160.0]}},
        "nets": {"VIN": {"class": "supply", "v_range": [160.0, 160.0]}, "VBUS": {"class": "power_rail", "v_range": [159.95, 160.0]}, "+15V": {"class": "power_rail", "v_range": [14.5, 15.5]}},
        "nodes": {
            "F1": {"kind": "fuse", "source": "DS", "limits": {"i_max_a": 5.0, "r_mohm": 10.0, "p_max_w": 1.0}},
            "U1": {"kind": "regulator_buck", "source": "DS", "limits": {"vin_min": 6, "vin_max": 200, "iout_max": 5, "ilim_min": 6, "fsw_khz": 400, "rds_hs_mohm": 100, "rds_ls_mohm": 100, "tj_max": 150, "rth_ja": 40, "vref": 1.2}},
            "L1": {"kind": "inductor", "source": "DS", "limits": {"isat_a": 5, "irms_a": 5, "dcr_mohm": 30}},
        },
        "blocks": [
            {"name": "fuse", "type": "series", "part": "F1", "in": "VIN", "out": "VBUS"},
            {"name": "15V buck", "type": "buck", "ic": "U1", "in": "VBUS", "out": "+15V", "parts": ["R1", "R2", "C1"]},
            {"name": "load", "type": "load", "in": "+15V", "parts": ["U2"], "current_a": 4.0, "source": "DS"},
        ],
        "fmea_targets": ["R1"],
    }
    sp = d / "c7_ex.json"
    sp.write_text(json.dumps(spec), encoding="utf-8")
    c, o, e = run("board_graph.py", "check", str(sp), str(xml), "--board", str(pcb), "--checks", "c3,c7")

    # Clamped output protects C1 (25V) when TVS V_C = 18 V < 25 V
    xml_cl = d / "c7_cl.xml"
    xml_cl.write_text(xml.read_text(encoding="utf-8").replace(
        '<comp ref="U2">', '<comp ref="D1"><value>TVS18</value><footprint>X:D</footprint></comp><comp ref="U2">'
    ).replace(
        '<net name="+15V">', '<net name="+15V"><node ref="D1" pin="1"/>'
    ).replace(
        '<net name="GND">', '<net name="GND"><node ref="D1" pin="2"/>'
    ), encoding="utf-8")
    spec_cl = json.loads(json.dumps(spec))
    spec_cl["nodes"]["D1"] = {"kind": "tvs", "source": "DS", "limits": {"vrwm": 16.0, "vc_max": 18.0}}
    spec_cl["blocks"].append({"name": "tvs15", "type": "clamp", "part": "D1", "in": "+15V", "protects": ["U1"]})
    sp_cl = d / "c7_cl.json"
    sp_cl.write_text(json.dumps(spec_cl), encoding="utf-8")
    c_cl, o_cl, _ = run("board_graph.py", "check", str(sp_cl), str(xml_cl), "--checks", "c3,c7")
    spec_cl["nodes"]["D1"]["limits"]["p_max_w"] = 120.0  # 18 V * 6 A = 108 W for as long as the fault lasts
    sp_cl.write_text(json.dumps(spec_cl), encoding="utf-8")
    _, o_cw, _ = run("board_graph.py", "check", str(sp_cl), str(xml_cl), "--checks", "c3,c7")

    return [
        ("graph C7 extra: 160V HV clearance (0.90 mm < 1.25 mm), R_cu=545 mOhm via path (98 mm track less pads, one via), rail-drift after copper, 2D KCL pour & FB open FMEA",
         c == 1 and "Traceback" not in e and "VIOLATION   [hv-clearance]" in o and "1.25 mm" in o
         and "[pcb-pour-backannotate]" in o and "R_cu=545." in o and "[pcb-rail-drift-after-copper]" in o and "[fmea-fb-open-overvoltage]" in o),
        ("graph C7 FMEA: a pulse-rated TVS is not credited against a lasting FB fault (108 W), a clamp that can take it is",
         c_cl == 1 and "[fmea-fb-open-overvoltage]" in o_cl and "108 W" in o_cl and "[fmea-fb-open-overvoltage]" not in o_cw),
    ]


def test_graph_gaps(d: Path) -> list[tuple[str, bool]]:
    """Inputs the first version of the graph engine called clean. Each must now raise the named rule, and the base design must stay clean."""
    import board_graph as bg
    import bg_checks as checks
    import bg_physics as phys
    import bg_postlayout as post
    from pcb_audit import _pad_outline
    comp = {"J1": "CONN", "J2": "OUT", "U1": "BUCK", "L1": "68uH 2A", "C1": "22uF 25V", "C2": "2.2uF 100V", "R1": "45.3k", "R2": "10k", "U2": "MCU"}
    nets = {"VIN": "J1.1 U1.1:VIN:power_in C2.1", "SW": "U1.2:SW:power_out L1.1", "+5V": "L1.2 C1.1 R1.1 U2.1:VDD:power_in", "FB": "U1.5:FB:input R1.2 R2.1",
            "GND": "J1.2 U1.3:GND:power_in C1.2 C2.2 R2.2 U2.2:GND:power_in J2.2"}
    count = [0]

    def design(change=None, parts: dict | None = None, wires: dict | None = None, sizes: dict | None = None):
        """wires adds pins to a net ('+5V': 'U3.1') or creates it."""
        c = {**comp, **(parts or {})}
        n = {k: v + (" " + wires[k] if wires and k in wires else "") for k, v in nets.items()}
        n.update({k: v for k, v in (wires or {}).items() if k not in nets})
        text = "<export><components>" + "".join(f'<comp ref="{r}"><value>{v}</value><footprint>{(sizes or {}).get(r, "R_0603")}</footprint></comp>' for r, v in c.items()) + "</components><nets>"
        for name, pins in n.items():
            text += f'<net name="{name}">'
            for tok in pins.split():
                a = (tok.split(":") + ["", "passive"])[:3] if tok.count(":") < 2 else tok.split(":")
                ref, pin = a[0].split(".")
                text += f'<node ref="{ref}" pin="{pin}" pinfunction="{a[1]}" pintype="{a[2] or "passive"}"/>'
            text += "</net>"
        spec = {
            "schema_version": 1, "ambient_c": [-10, 50], "copper_oz": [1, 0.5], "supplies": {"VIN": {"connector": "J1", "v_range": [12, 24], "i_max_a": 1}},
            "nets": {"VIN": {"v_range": [12, 24]}, "+5V": {"v_range": [4.5, 6.9]}},
            "nodes": {
                "U1": {"kind": "regulator_buck", "source": "DS", "limits": {"vin_min": 6, "vin_max": 100, "iout_max": 1, "ilim_min": 1.25, "fsw_khz": [380, 420], "rds_hs_mohm": 725, "rds_ls_mohm": 330, "tj_max": 150, "rth_ja": 43.4, "vref": [1.18, 1.22], "t_ss_ms": 5}},
                "L1": {"kind": "inductor", "source": "DS", "limits": {"isat_a": 2, "irms_a": 2, "dcr_mohm": 90}},
                "C1": {"kind": "capacitor", "source": "DS", "limits": {"c_eff_uf": 18}},
                "U2": {"kind": "ic", "source": "DS", "limits": {"v_abs_max": 30}, "pin_specs": {"VDD": {"role": "power_in", "v_abs_max": 30}}}},
            "evidence": {k: "NA: bench prototype, used under supervision" for k in ("fault", "startup", "protection")},
            "blocks": [{"name": "buck", "type": "buck", "ic": "U1", "in": "VIN", "out": "+5V", "evidence": {"stability": "NA: internally compensated part"}},
                       {"name": "mcu", "type": "load", "in": "+5V", "parts": ["U2"], "current_a": 0.3, "source": "DS"}]}
        if change:
            change(spec)
        count[0] += 1
        x = d / f"g{count[0]}.xml"
        x.write_text(text + "</nets></export>", encoding="utf-8")
        return bg.BoardGraph(x, spec=spec, root=d)

    def found(*a, **k) -> dict[str, str]:
        """{rule: 'LEVEL text'} of a full run without a board and without SPICE, as the command would print it."""
        try:
            g = design(*a, **k)
        except bg.Uncheckable as exc:
            return {"rejected": f"UNCHECKABLE {exc}"}
        runs = [bg.check_c1_integrity(g), bg.check_c2_interface(g), bg.check_c3_kcl_solver(g), bg.check_c4_stress(g),
                bg.check_c5_dynamics_spice(g, allow_no_spice=True), bg.check_c6_electro_thermal(g), bg.check_c7_pcb_and_fmea(g), bg.check_open_questions(g)]
        out: dict[str, str] = {}
        for s in runs:
            for f in s.findings:
                out[f.rule] = out.get(f.rule, "") + f"{f.level} {f.text}\n"
        return out

    def hit(rule: str, level: str, needle: str = "", *a, **k) -> bool:
        text = found(*a, **k).get(rule, "")
        return any(ln.startswith(level) and needle in ln for ln in text.splitlines())

    def node(ref: str, **limits):
        return lambda s: s["nodes"].setdefault(ref, {"source": "DS", "limits": {}})["limits"].update(limits)

    def pins(s: dict, ref: str, **specs) -> None:
        s["nodes"].setdefault(ref, {"source": "DS", "limits": {}})["pin_specs"] = specs

    def add_block(*blocks: dict, **limits: dict):
        def change(s: dict) -> None:
            s["blocks"].extend(blocks)
            for ref, lim in limits.items():
                s["nodes"].setdefault(ref, {"source": "DS"})["limits"] = lim
        return change

    clean = found()
    bad = [f"{r}: {t}" for r, t in clean.items() if t.startswith(("VIOLATION", "UNCHECKABLE", "MISSING"))]
    u3 = {"wires": {"+5V": "U3.1:VDD:power_in", "GND": "U3.2:GND:power_in"}, "parts": {"U3": "CHIP"}}
    od = {"parts": {"U3": "LOGIC", "R3": "4.7k"}}
    od_spec = lambda s: (pins(s, "U2", OD={"role": "open_drain", "logic": "I2C_3V3"}), pins(s, "U3", IN={"role": "cmos_in", "logic": "CMOS_3V3"}))
    tvs = {"parts": {"D1": "TVS"}, "wires": {"+5V": "D1.1", "GND": "D1.2"}}
    flt = {"parts": {"L2": "10uH", "C3": "10uF 50V", "U3": "LOAD"}, "wires": {"VIN": "L2.1", "VF": "L2.2 C3.1 U3.1:VDD:power_in", "GND": "C3.2 U3.2:GND:power_in"}}

    def flt_spec(amps: float, **c3):
        def change(s: dict) -> None:
            add_block({"name": "f", "type": "filter", "l": "L2", "in": "VIN", "out": "VF"}, {"name": "fl", "type": "load", "in": "VF", "parts": ["U3"], "current_a": amps, "source": "DS"},
                      L2={"dcr_mohm": 30, "isat_a": 3, "irms_a": 3}, C3={"c_eff_uf": 10, **c3})(s)
            s["nets"]["VF"] = {"v_range": [11, 24.1]}
        return change

    bst = {"parts": {"U3": "BOOST", "L2": "47uH 6A", "C3": "47uF 50V"}, "wires": {"+5V": "U3.1:VIN:power_in L2.1", "LX": "U3.2:SW:power_out L2.2", "+24V": "U3.3:VOUT:power_out J2.1 C3.1", "GND": "U3.4:GND:power_in C3.2"}}

    def bst_spec(**lim):
        def change(s: dict) -> None:
            add_block({"name": "b", "type": "boost", "ic": "U3", "in": "+5V", "out": "+24V"}, {"name": "bl", "type": "load", "in": "+24V", "current_a": 0.1, "source": "DS"},
                      U3={"vin_min": 3, "vin_max": 12, "iout_max": 1, "ilim_min": 4, "fsw_khz": 500, "rds_ls_mohm": 50, "tj_max": 150, "rth_ja": 40, **lim},
                      L2={"isat_a": 6, "irms_a": 5, "dcr_mohm": 40}, C3={"c_eff_uf": 30, "esr_mohm": 5})(s)
            s["nets"]["+24V"] = {"v_range": [23.5, 24.5]}
        return change

    def pad(x, y, sx, sy, deg=0.0, kind="rect", ratio=0.0):
        t = math.radians(deg)
        return _pad_outline(["pad", "1", "smd", kind, ["roundrect_rratio", str(ratio)]], sx, sy, lambda u, v: (x + u * math.cos(t) + v * math.sin(t), y - u * math.sin(t) + v * math.cos(t)))

    def line(x1, y1, x2, y2, r):
        return [([(x1, y1), (x2, y2)], r)]
    gap = post._shape_gap
    near = lambda a, b: abs(a - b) < 1e-3
    clear = post._min_hv_clearance_mm
    rds = lambda lim: found(node("U1", **lim)).get("thermal-ok", "")
    bridge = {"parts": {"Q1": "FET", "Q2": "FET"}, "wires": {"VIN": "Q1.3:D", "PH": "Q1.2:S Q2.3:D J2.1", "GND": "Q2.2:S"}}
    fet = {"vds_max": 60, "rds_hot_mohm": 10, "t_on_ns": 20, "t_off_ns": 20, "qg_nc": 50, "tj_max": 150, "rth_ja": 30}

    def pull(family: str, domain: str | None):
        return lambda s: (pins(s, "U2", OD={"role": "open_drain", "logic": family}), pins(s, "U3", IN={"role": "cmos_in", "logic": "CMOS_3V3", "internal_pull_up": True, **({"domain": domain} if domain else {})}))

    def loss(kind: str, **b) -> float:
        """Conduction loss of a bridge at 20 A with 10 mOhm dies and no switching loss."""
        die = {"vds_max": 60, "rds_hot_mohm": 10, "t_on_ns": 0, "t_off_ns": 0, "qg_nc": 1, "tj_max": 150, "rth_ja": 30}
        refs = {f"Q{k}": "FET" for k in range(1, 7)}
        g = design(add_block({"name": "h", "type": kind, "in": "VIN", "current_a": 20, "bus_current_a": 5, "fsw_khz": 10, "source": "DS", **b}, **{r: dict(die) for r in refs}),
                   parts=refs, wires={"PH": " ".join(f"{r}.1" for r in refs)})
        g.nets["VIN"].v_range = (24.0, 24.0)
        return bg.solve_power_network(g)["corners"][1]["loss_by_block"]["h"]

    def copper_case(kind: str) -> dict:
        blk = {"name": "x", "type": kind, "in": "VIN", "out": "VX", "ic" if kind == "linear" else "part": "U3"}
        g = design(add_block(blk, {"name": "xl", "type": "load", "in": "VX", "current_a": 10 if kind == "switch" else 1, "source": "DS"},
                             U3={"vin_max": 60, "vdo_v": 0.5, "iout_max": 2, "tj_max": 150, "rth_ja": 50, "vds_max": 60, "rds_hot_mohm": 5}), parts={"U3": "X"}, wires={"VIN": "U3.1", "VX": "U3.2"})
        g.blocks = [b for b in g.blocks if b["name"].startswith("x")]
        g.nets["VIN"].v_range = (5.0, 5.0)
        g.nets["VX"].v_range = (3.3, 3.3) if kind == "linear" else (4.0, 5.0)
        g.nets["VIN"].parasitics["r_mohm_total"] = 1500.0 if kind == "linear" else 50.0
        return bg.solve_power_network(g, include_copper_parasitics=True)["corners"][0]

    kelvin = {"parts": {"R3": "50m"}, "wires": {"PH": "R3.1 J2.1", "GND": "R3.2", "SNP": "R3.3 U2.8", "SNN": "R3.4 J2.2"}, "sizes": {"R3": "SHUNT"}}
    rail_behind_copper = copper_case("linear")["volts"]["VX"]  # 5 V - 1 A * 1.5 ohm - 0.5 V drop-out
    fet_heat = copper_case("switch")["ic_loss_by_ref"]["U3"]  # 10 A through 5 mOhm, not through 50 mOhm of copper

    lg = {"parts": {"U3": "LOGIC"}, "wires": {"SIG": "U2.3:O:output U3.3:O:input"}}
    fam = lambda low, high: {"vil_max": low, "vih_min": high, "vol_max": low, "voh_min": high, "vdd": 3.3}

    def margins(vil: float, voh: float) -> list[str]:
        """Driver V_OL 0.4 V and V_OH voh into an input with V_IH 2.0 V and V_IL vil."""
        got = found(lambda s: (pins(s, "U2", O={"role": "cmos_out", "logic": {**fam(0.4, voh), "vol_max": 0.4}}), pins(s, "U3", O={"role": "cmos_in", "logic": {**fam(vil, 2.0)}})), **lg)
        return sorted(f"{lv} {side}" for rule, text in got.items() if rule.startswith("logic-") for ln in text.splitlines() for lv in [ln.split()[0]] for side in ("HIGH", "LOW") if f"{side} margin" in ln)

    def alone(block: str) -> tuple[bool, bool]:
        """(the buck's overload is reported, its current is known) when only one block is audited."""
        g = design(lambda s: s["nodes"]["U1"]["limits"].update(iout_max=0.1))
        bg.check_c3_kcl_solver(g, target_block=block)
        got = bg.check_c4_stress(g, target_block=block).findings
        return any(f.rule == "iout-max" for f in got), g.solution["amps_cont"].get("+5V") == 0.3

    ls = {"parts": {"Q1": "PFET", "U3": "LOAD"}, "wires": {"+5V": "Q1.1:S", "VSW": "Q1.2:D U3.1:VDD:power_in", "GND": "U3.2"}}

    def ls_spec(amps: float):
        def change(s: dict) -> None:
            add_block({"name": "ls", "type": "switch", "part": "Q1", "in": "+5V", "out": "VSW", "overshoot_v": 1}, {"name": "lsl", "type": "load", "in": "VSW", "parts": ["U3"], "current_a": amps, "source": "DS"},
                      Q1={"vds_max": 20, "rds_hot_mohm": 50, "tj_max": 150, "rth_ja": 60})(s)
            s["nets"]["VSW"] = {"v_range": [4.4, 6.9]}
        return change

    def hb(**over):
        return add_block({"name": "h", "type": "half_bridge", "high": "Q1", "low": "Q2", "in": "VIN", "current_a": 5, "bus_current_a": 0.5, "fsw_khz": 100, "overshoot_v": 5, "source": "DS",
                          "evidence": {"turn-off": "NA: covered by bench capture"}, **over}, Q1=dict(fet), Q2=dict(fet))

    def gate(ohm: str) -> tuple[float, float]:
        g = design(lambda s: s["nodes"].update(Q8={"source": "DS", "limits": {"qg_nc": 100, "t_on_ns": 30, "t_off_ns": 30}}), parts={"Q8": "FET", "R8": ohm}, wires={"DRV8": "R8.1 J2.6", "G8": "R8.2 Q8.1:G", "SW": "Q8.3:S", "VIN": "Q8.2:D"})
        return checks.gate_times_ns(g, {"vgs_drive_v": 10}, "Q8")

    fused = lambda value: {"parts": {"F1": value}, "wires": {"VIN": "F1.1", "VF1": "F1.2 J2.3"}}
    def fuse(limit: float, amps: float, top: float | None = None):
        def change(s: dict) -> None:
            s["nets"]["VF1"] = {"v_range": [11, 24]}
            add_block({"name": "f", "type": "series", "part": "F1", "in": "VIN", "out": "VF1"},
                      {"name": "fl", "type": "load", "in": "VF1", "current_a": amps, **({"peak_a": top} if top else {}), "source": "DS"}, F1={"i_max_a": limit, "r_mohm": 50, "p_max_w": 1})(s)
            s["supplies"]["VIN"]["i_max_a"] = 5
        return change

    lit = {"parts": {"D9": "LED", "R9": "100"}, "wires": {"+5V": "R9.1", "LA": "R9.2 D9.2", "GND": "D9.1"}, "sizes": {"R9": "R_0603"}}
    led = lambda top, **k: add_block({"name": "led", "type": "led", "in": "+5V", "r": "R9", "parts": ["R9", "D9"], "source": "DS", **k}, D9={"vf_v": [2.0, 2.2], "i_max_a": top})
    levels = lambda text: [ln.split()[0] for ln in text.splitlines()]
    trip = lambda wanted, hyst=False: levels(found(lambda s: pins(s, "U2", CMP={"role": "analog_in", "trip_v": [1.2, 1.2], "trips": {"net": "VIN", "range": wanted}}), parts={"R8": "90k", "R9": "10k", **({"R7": "1M"} if hyst else {})},
                                                   wires={"VIN": "R8.1", "CM": "R8.2 R9.1 U2.7:CMP:input" + (" R7.1" if hyst else ""), "GND": "R9.2", **({"+5V": "R7.2"} if hyst else {})}).get("trip-point", ""))
    strap = lambda want, to, parts={}, wires={}: (levels(found(lambda s: pins(s, "U2", BOOT={"role": "cmos_in", "strap": want, "logic": "CMOS_5V"}), parts={"R8": "10k", **parts}, wires={"BT": "R8.1 U2.7:BOOT:input", **wires, to: "R8.2"}).get("strap", "")) + [""])[0]
    pmos = lambda drain, source: {"+5V": "Q1.1:" + ("D" if drain == "+5V" else "S"), "VSW": "Q1.2:" + ("D" if drain == "VSW" else "S") + " U3.1:VDD:power_in"}
    boot = {"C8": "100nF 16V"}
    drv = {"U7": "DRIVER"}
    drv_w = lambda to: {"VCPN": "U7.1:VCP C8.1", "VIN": "U7.2:VM:power_in", **{k: v for k, v in {"GND": "U7.3:GND:power_in"}.items()}, to: ("U7.3:GND:power_in " if to == "GND" else "U7.2:VM:power_in ") + "C8.2"}
    gated = lambda up, ser: {"parts": {"Q7": "AO3401", "Q8": "2N7002", "R7": up, "R8": ser}, "wires": {"+5V": "Q7.2:S R7.1", "G7": "Q7.1:G R7.2 R8.1", "D8": "R8.2 Q8.3:D", "GND": "Q8.2:S", "G8": "Q8.1:G J2.1", "SWO": "Q7.3:D J2.2"}}
    bst_fb = {"parts": {**bst["parts"], "R8": "190k", "R9": "10k"}, "wires": {**bst["wires"], "+24V": bst["wires"]["+24V"] + " R8.1", "FB2": "R8.2 R9.1 U3.5:FB:input", "GND": bst["wires"]["GND"] + " R9.2"}}
    wired = lambda base, parts, wires: {"parts": {**base["parts"], **parts}, "wires": {k: " ".join(x for x in (base["wires"].get(k), wires.get(k)) if x) for k in {**base["wires"], **wires}}}
    dom33 = lambda **lim: lambda s: (s["nets"].update(V33={"v_range": [3.2, 3.4]}), pins(s, "U2", IO={"role": "cmos_in", "domain": "V33"}), s["nodes"]["U2"]["limits"].update(lim))
    dom33w = {"wires": {"SIG": "U2.3:IO:input J2.1", "V33": "J2.5"}}
    serw = lambda ref: {"parts": {ref: "x"}, "wires": {"VIN": f"{ref}.1", "VF1": f"{ref}.2 J2.3"}}

    def ser(ref: str, limit: float, amps: float, top: float, **lim):
        def change(s: dict) -> None:
            fuse(limit, amps, top)(s)
            s["nodes"][ref] = {"source": "DS", "limits": {**s["nodes"].pop("F1")["limits"], "p_max_w": 5, **lim}}
            next(b for b in s["blocks"] if b["name"] == "f")["part"] = ref
        return change

    mod = lambda **lim: lambda s: (s["nets"].update(V33={"v_range": [3.2, 3.4]}), s["nodes"]["U2"]["limits"].update(lim), pins(s, "U2", TX={"role": "cmos_out", "domain": "+5V", "logic": "CMOS_3V3"}), pins(s, "U3", RX={"role": "cmos_in", "domain": "V33"}))
    modw = {"parts": {"U3": "MCU33"}, "wires": {"V33": "J2.5 U3.1:VDD:power_in", "TXN": "U2.3:TX:output U3.3:RX:input", "GND": "U3.2:GND:power_in"}}
    def example_board() -> bool:
        folder = Path(bg.__file__).resolve().parents[3] / "examples" / "load-switch"
        if not folder.is_dir():  # an installed skill comes without the examples of the repository
            return True
        text = (folder / "netlist.xml").read_text(encoding="utf-8")
        for ref, old, new in (("R3", "10k", "100k"), ("R4", "100k", "10k"), ("R6", "4.7", "15")):
            text = text.replace(f'<comp ref="{ref}"><value>{old}<', f'<comp ref="{ref}"><value>{new}<')
        (d / "fixed.xml").write_text(text, encoding="utf-8")
        bad, good = (run("board_graph.py", "check", str(folder / "board-graph.json"), str(x), "--allow-no-spice") for x in (folder / "netlist.xml", d / "fixed.xml"))
        return bad[0] == 1 and "violations=3" in bad[1] and all(r in bad[1] for r in ("gate-drive", "led-peak", "resistor-heat")) and good[0] == 0

    schema_doc = (Path(bg.__file__).parent.parent / "assets" / "board-graph-schema.md").read_text(encoding="utf-8")
    example = json.loads(re.search(r"```json\n(.*?)```", schema_doc, re.S)[1])

    return [
        ("graph gaps: the base design is clean, and its assumptions are collected", not bad and len(design().blocks) == 2),
        ("graph gaps: source current is compared with supplies.i_max_a", hit("supply-overload", "VIOLATION", "", lambda s: s["supplies"]["VIN"].update(i_max_a=0.05))),
        ("graph gaps: a logic block draws its current like a load", hit("iout-max", "VIOLATION", "1.2 A", add_block({"name": "m", "type": "mcu", "in": "+5V", "parts": ["U3"], "current_a": 0.9, "source": "DS"}), **u3)),
        ("graph gaps: a part parked in 'other' needs a written reason",
         hit("uncalculated-parts", "MISSING", "U3", add_block({"name": "x", "type": "other", "parts": ["U3"]}), **u3)
         and hit("uncalculated-parts", "REVIEW", "U3", add_block({"name": "x", "type": "other", "parts": ["U3"], "reason": "test socket, never fitted"}), **u3)),
        ("graph gaps: misspelled fields are named with the nearest real one",
         hit("unknown-field", "UNCHECKABLE", "did you mean v_abs_max", node("U2", v_abs_mx=3)) and hit("unknown-field", "UNCHECKABLE", "peak_a", lambda s: s["blocks"][1].update(peek_a=5))
         and hit("unknown-field", "UNCHECKABLE", "v_abs_mx", lambda s: pins(s, "U2", VDD={"v_abs_mx": 3}))),
        ("graph gaps: negative limits and a 90 instead of 0.9 efficiency are rejected",
         "efficiency" in found(node("U1", efficiency=90)).get("rejected", "") and "negative" in found(node("U1", t_sw_ns=-5)).get("rejected", "")),
        ("graph gaps: a pin limit without a known voltage is not a pass", hit("pin-voltage-unknown", "MISSING", "", lambda s: pins(s, "U2", IN={"v_abs_max": 3.6}), wires={"SIG": "J2.1 U2.3:IN:input"})),
        ("graph gaps: open drain needs a pull-up, on this board or stated",
         hit("open-drain-no-pull-up", "VIOLATION", "", od_spec, **od, wires={"SIG": "U2.3:OD:open_collector U3.3:IN:input"})
         and hit("open-drain-no-pull-up", "MISSING", "", od_spec, **od, wires={"SIG": "U2.3:OD:open_collector U3.3:IN:input J2.1"})
         and "open-drain-no-pull-up" not in found(od_spec, **od, wires={"SIG": "U2.3:OD:open_collector U3.3:IN:input R3.1", "+5V": "R3.2"})),
        ("graph gaps: a net called I_SENSE is no proof of a ground return",
         hit("low-side-return", "REVIEW", "", add_block({"name": "sw", "type": "switch", "part": "Q1", "in": "VIN", "low_side": True, "current_a": 0.1, "source": "DS", "overshoot_v": 5}, Q1=dict(fet)),
             parts={"Q1": "NMOS"}, wires={"DR": "J2.1 Q1.3:D", "I_SENSE": "Q1.2:S J2.3"})),
        ("graph gaps: port ranges and port currents are held against the net",
         hit("port-net-mismatch", "VIOLATION", "input contract", lambda s: s["blocks"][1].update(ports=[{"net": "+5V", "dir": "in", "v_range": [5, 8]}]))
         and hit("port-net-mismatch", "VIOLATION", "output contract", lambda s: s["blocks"][0].update(ports=[{"net": "+5V", "dir": "out", "v_range": [4.5, 7.5]}]))
         and hit("port-current", "VIOLATION", "", lambda s: s["blocks"][0].update(ports=[{"net": "+5V", "dir": "out", "v_range": [4.5, 6.9], "i_max_a": 0.1}]))),
        ("graph gaps: a check that saw nothing asks why, and accepts a reason",
         hit("nothing-checked", "MISSING", "not_applicable.c2", lambda s: s["nodes"]["U2"].pop("pin_specs"))
         and hit("not-applicable", "INFO", "", lambda s: (s["nodes"]["U2"].pop("pin_specs"), s.update(not_applicable={"c2": "no logic signals on this board"})))),
        ("graph gaps: unanswered stability and start-up questions stay open; an evidence file is only REVIEW",
         hit("stability", "MISSING", "", lambda s: s["blocks"][0].pop("evidence")) and hit("startup", "MISSING", "not found", lambda s: s["evidence"].update(startup="nowhere.md"))
         and hit("startup", "REVIEW", "g1.xml", lambda s: s["evidence"].update(startup="g1.xml"))),
        ("graph gaps: a feedback fault asks for v_abs_max of the chips on the rail; a project-wide rule makes it a violation",
         hit("fmea-victim-unknown", "MISSING", "U2", lambda s: (s["nodes"]["U2"]["limits"].clear(), s.update(fmea_targets=["R1"])))
         and hit("fmea-fb-open-overvoltage", "VIOLATION", "U2", lambda s: (s["nodes"]["U2"]["limits"].update(v_abs_max=14), s.update(single_fault_required=True)))
         and hit("fmea-fb-open-overvoltage", "REVIEW", "U2", node("U2", v_abs_max=14))),
        ("graph gaps: a pulse-rated TVS does not survive a lasting feedback fault",
         hit("fmea-clamp-not-credited", "INFO", "15 W", lambda s: (add_block({"name": "t", "type": "clamp", "part": "D1", "in": "+5V", "protects": ["U2"]}, D1={"vrwm": 7.5, "vc_max": 12})(s)), **tvs)),
        ("graph gaps: filter inductor current is judged", hit("inductor-rms", "VIOLATION", "L2", flt_spec(4.0), **flt) and not hit("inductor-rms", "VIOLATION", "L2", flt_spec(2.0), **flt)),
        ("graph gaps: capacitor ESR damps the input filter",
         hit("filter-unstable", "VIOLATION", "", flt_spec(2.0), **flt) and "filter-unstable" not in found(flt_spec(2.0, esr_mohm=1000), **flt)),
        ("graph gaps: boost coil current includes the losses, and the switch pin must survive V_out",
         hit("missing-vsw", "MISSING", "", bst_spec(), **bst) and hit("switch-voltage", "VIOLATION", "24.5 V", bst_spec(vsw_max=20), **bst)
         and hit("inductor-rms", "VIOLATION", "L2", lambda s: (bst_spec(vsw_max=40, efficiency=0.5)(s), s["nodes"]["L2"]["limits"].update(irms_a=0.9)), **bst)
         and not hit("inductor-rms", "VIOLATION", "L2", lambda s: (bst_spec(vsw_max=40, efficiency=0.95)(s), s["nodes"]["L2"]["limits"].update(irms_a=0.9)), **bst)),
        ("graph gaps: a bulk capacitor without ESR leaves the ripple unanswered",
         hit("dynamics-input", "UNCHECKABLE", "esr_mohm of C3", parts={"C3": "100uF 10V"}, wires={"+5V": "C3.1", "GND": "C3.2"})),
        ("graph gaps: 100 nF with 5 mOhm does not short out the ESR of the bulk capacitor",
         hit("ripple-exceeded", "VIOLATION", "", lambda s: (add_block(C1={"c_eff_uf": 100, "esr_mohm": 2000}, C3={"c_eff_uf": 0.1, "esr_mohm": 5})(s), s["blocks"][0].update(parts=["C1", "C3"], ripple_max_mv=60)),
             parts={"C3": "100nF 50V"}, wires={"+5V": "C3.1", "GND": "C3.2"})),
        ("graph gaps: a shunt between two rails needs a series block", hit("shunt-not-judged", "MISSING", "R3", lambda s: s["nets"].update({"VX": {"v_range": [12, 24]}}), parts={"R3": "0.01"}, wires={"VIN": "R3.1", "VX": "R3.2 J2.3"})),
        ("graph gaps: an unreadable feedback network is reported, resistors in parallel are read",
         hit("fb-not-read", "MISSING", "", parts={"R2": "DNP"}) and "fb-not-read" not in found(parts={"R3": "1M"}, wires={"FB": "R3.1", "GND": "R3.2"})),
        ("graph gaps: resistor tolerance given for the board reaches the divider", hit("fb-divider", "VIOLATION", "", lambda s: (s.update(r_tol=0.2)))),
        ("graph gaps: a divider to GND is not mistaken for back-feed",
         not hit("back-feed", "VIOLATION", "", lambda s: pins(s, "U2", ADC={"role": "analog_in", "domain": "+5V", "clamp_max_ma": 0.1}), parts={"R3": "100k", "R4": "10k"}, wires={"VIN": "R3.1", "DIV": "R3.2 R4.1 U2.7:ADC:input", "GND": "R4.2"})),
        ("graph gaps: an open lower divider leg reaches a pin behind a series resistor, with the real source resistance",
         hit("fmea-divider-open-clamp", "VIOLATION", "R_th=2000 ohm", lambda s: pins(s, "U2", ADC={"role": "analog_in", "domain": "+5V"}), parts={"R3": "1k", "R4": "100", "R5": "1k"},
             wires={"VIN": "R3.1", "MID": "R3.2 R4.1 R5.1", "ADC_NET": "R5.2 U2.7:ADC:input", "GND": "R4.2"})),
        ("graph gaps: capacitor ratings are read in lower case, and unrated ones are listed",
         hit("cap-overvoltage", "VIOLATION", "C2", parts={"C2": "10uF 6.3v"}) and hit("cap-unrated", "REVIEW", "C2", parts={"C2": "10uF"})),
        ("graph gaps: bridge loss above its input power is a contradiction, not a balance", hit("power-solve", "UNCHECKABLE", "operating-point", hb(current_a=50), **bridge)),
        ("graph gaps: gate current of a bridge counts each FET once", hit("gate-drive-current", "INFO", "10.0 mA", hb(), **bridge)),
        ("graph gaps: a bridge counts every die: 6 dies, 3 dual FETs, and a half bridge with a sine give the hand values",
         near(loss("three_phase_bridge", high_fets=["Q1", "Q2", "Q3"], low_fets=["Q4", "Q5", "Q6"]), 12.0) and near(loss("three_phase_bridge", high_fets=["Q1", "Q2", "Q3"], low_fets=["Q1", "Q2", "Q3"]), 12.0)
         and near(loss("three_phase_bridge", high_fets=["Q1", "Q2", "Q3"], low_fets=["Q4", "Q5", "Q6"], stall_worst_case=False), 12.0) and near(loss("half_bridge", high="Q1", low="Q2", stall_worst_case=False), 4.0)),
        ("graph gaps: copper in front of a regulator costs headroom, and its heat is not put on the FET",
         near(rail_behind_copper, 3.0) and near(fet_heat, 0.5)),
        ("graph gaps: a shunt or power resistor without a rating is asked for, a stated current is turned into heat",
         hit("shunt-not-judged", "MISSING", "R3", parts={"R3": "0.01"}, wires={"SHUNT": "R3.1 J2.1", "GND": "R3.2"})
         and hit("resistor-heat", "VIOLATION", "R3", node("R3", i_rms_a=5, p_max_w=0.1), parts={"R3": "0.01"}, wires={"SHUNT": "R3.1 J2.1", "GND": "R3.2"}) and hit("shunt-not-judged", "MISSING", "R3", node("R3", i_rms_a=5), parts={"R3": "0.01"}, wires={"SHUNT": "R3.1 J2.1", "GND": "R3.2"})
         and "shunt-not-judged" not in found(parts={"R3": "0.5"}, wires={"DRV": "R3.1 U2.8", "GATE": "R3.2 J2.1"})
         and hit("resistor-heat", "VIOLATION", "R3", node("R3", i_rms_a=2.3, p_max_w=0.125), **kelvin) and "resistor-heat" not in found(node("R3", i_rms_a=2.3, p_max_w=1), **kelvin)
         and hit("shunt-not-judged", "MISSING", "R3", node("R3", i_rms_a=2.3), **kelvin) and hit("shunt-not-judged", "MISSING", "R3", **kelvin)
         and hit("resistor-heat", "VIOLATION", "R3", node("R3", i_rms_a=2.3, p_max_w=0.125), **{**kelvin, "wires": {"PH": "R3.1 J2.1", "GND": "R3.2 R3.4", "SNP": "R3.3 U2.8"}}) and hit("resistor-heat", "VIOLATION", "R3", node("R3", i_rms_a=1.5, p_max_w=0.25), **{**kelvin, "parts": {"R3": "1R"}})
         and hit("shunt-not-judged", "MISSING", "R3", node("R3", i_rms_a=12), **{**kelvin, "parts": {"R3": "10m"}, "sizes": {"R3": "WSL2512_4Pin"}})
         and hit("resistor-unrated", "MISSING", "R3", parts={"R3": "470"}, wires={"VIN": "R3.1", "GND": "R3.2"}, sizes={"R3": "AXIAL"})),
        ("graph gaps: a capacitor between two independent sources sees opposite corners, one across a filter does not",
         hit("cap-overvoltage", "VIOLATION", "C3", lambda s: (s["supplies"].update(VB={"v_range": [5, 9]}), s["nets"].update(VB={"v_range": [5, 9]})), parts={"C3": "1uF 16V"}, wires={"VIN": "C3.1", "VB": "C3.2 J2.1"})
         and not hit("cap-overvoltage", "VIOLATION", "C9", flt_spec(1.0), parts={**flt["parts"], "C9": "1uF 6V"}, wires={**flt["wires"], "VIN": "L2.1 C9.1", "VF": flt["wires"]["VF"] + " C9.2"})),
        ("graph gaps: a misspelled port net is not skipped", hit("port-net", "UNCHECKABLE", "", lambda s: s["blocks"][1].update(ports=[{"net": "+5V_TYPO", "dir": "in", "v_range": [4, 6]}]))),
        ("graph gaps: a divider behind a filter resistor is no back-feed, with the real voltage",
         not hit("back-feed", "VIOLATION", "", lambda s: pins(s, "U2", ADC={"role": "analog_in", "domain": "+5V", "clamp_max_ma": 0.1}), parts={"R3": "100k", "R4": "10k", "R5": "1k"},
                 wires={"VIN": "R3.1", "DIV": "R3.2 R4.1 R5.1", "ADC_N": "R5.2 U2.7:ADC:input", "GND": "R4.2"})
         and hit("back-feed", "VIOLATION", "6", lambda s: pins(s, "U2", ADC={"role": "analog_in", "domain": "+5V", "clamp_max_ma": 0.1}), parts={"R3": "10k", "R4": "10k", "R5": "1k"},
                 wires={"VIN": "R3.1", "DIV": "R3.2 R4.1 R5.1", "ADC_N": "R5.2 U2.7:ADC:input", "GND": "R4.2"})),
        ("graph gaps: an internal pull-up lifts the line to that pin's own supply",
         not hit("logic-high-margin", "VIOLATION", "", pull("CMOS_1V8", "+5V"), **{**od, "wires": {"SIG": "U2.3:OD:open_collector U3.3:IN:input"}}) and hit("pull-up-voltage", "MISSING", "", pull("CMOS_1V8", None), **{**od, "wires": {"SIG": "U2.3:OD:open_collector U3.3:IN:input"}})),
        ("graph gaps: owning a part is not calculating it, neither through 'parts' nor through a whole sheet",
         hit("uncalculated-parts", "MISSING", "Q9", lambda s: s["blocks"][0].update(parts=["Q*"]), parts={"Q9": "FET"}, wires={"VIN": "Q9.1", "GATE9": "Q9.2 J2.1"})
         and hit("uncalculated-parts", "MISSING", "Q9", lambda s: s["blocks"][0].update(sheet="/"), parts={"Q9": "FET"}, wires={"VIN": "Q9.1", "GATE9": "Q9.2 J2.1"})
         and hit("uncalculated-signal-parts", "REVIEW", "Q9", lambda s: s["blocks"][1].update(parts=["U2", "Q9"]), parts={"Q9": "FET"}, wires={"SIG9": "Q9.1 J2.1", "GATE9": "Q9.2 U2.9"})),
        ("graph gaps: evidence that a named person read counts, a bare file is a request to read it",
         hit("startup", "INFO", "read by T. Ester", lambda s: s["evidence"].update(startup={"file": "g1.xml", "reviewed_by": "T. Ester"}))),
        ("graph gaps: capital and unprefixed values are read", near(1e6 * bg.parse_si("10UF 25V", "F"), 10) and near(1e6 * bg.parse_si("X7R 10uF", "F"), 10) and near(bg.parse_si("1F 5.5V", "F"), 1)
         and near(1e9 * bg.parse_si("4n7", "F"), 4.7) and near(1e6 * bg.parse_si("4.7UH 3A", "H"), 4.7) and bg.parse_si("10MF", "F") is None and bg.parse_si("DNP", "F") is None and near(1e9 * bg.parse_si("100n", "F"), 100)),
        ("graph gaps: several wrong limits are reported in one go", found(lambda s: (node("U1", efficiency=90)(s), node("U2", t_sw_ns=-1)(s))).get("rejected", "").count(";") == 1),
        ("graph gaps: a boost coil from the wrong rail and a misspelled logic family are caught",
         hit("inductor-input", "VIOLATION", "L2", bst_spec(vsw_max=40), **{**bst, "wires": {**bst["wires"], "+5V": "U3.1:VIN:power_in", "VIN": "L2.1"}})
         and hit("unknown-field", "UNCHECKABLE", "vih_min", lambda s: s.update(logic_families={"X": {"vdd": 3, "vil_max": 1, "vih_mn": 2, "vol_max": 0.4, "voh_min": 2.6}}))),
        ("graph gaps: ripple of capacitor and ESR is added the way the waveform does (ngspice: 11.66, 3.45 mV)",
         near(phys.ripple_pp(2.41, 11.55), 11.55) and near(phys.ripple_pp(3.31, 1.33), 3.4436) and near(phys.ripple_pp(30, 30), 37.5)),
        ("graph gaps: a series diode without a power limit is not a pass",
         hit("thermal-data", "MISSING", "D1", add_block({"name": "d", "type": "series", "part": "D1", "in": "VIN", "out": "VD"}, {"name": "dl", "type": "load", "in": "VD", "current_a": 1, "source": "DS"}, D1={"i_max_a": 3, "vf_v": 0.5}), parts={"D1": "SS34"}, wires={"VIN": "D1.1", "VD": "D1.2 J2.1"})),
        ("graph gaps: logic margins: only inputs are judged, 0.15 V is tight on either side, 0.25 V is not",
         not margins(0.9, 2.6) and margins(0.55, 2.6) == ["REVIEW LOW"] and margins(0.9, 2.15) == ["REVIEW HIGH"] and margins(0.3, 1.9) == ["VIOLATION HIGH", "VIOLATION LOW"]
         and "logic-tight-margin" not in found(lambda s: (pins(s, "U2", O={"role": "cmos_out", "logic": fam(0.4, 2.4)}), pins(s, "U3", O={"role": "cmos_out", "logic": fam(0.4, 2.4)})), **lg)),
        ("graph gaps: a port range is broken from below as well as from above",
         all(hit("port-voltage-mismatch", "VIOLATION", "", lambda s, v=v: (s["blocks"][0].update(ports=[{"net": "+5V", "dir": "out", "v_range": [4.6, 6.8]}]), s["blocks"][1].update(ports=[{"net": "+5V", "dir": "in", "v_range": v}]), s["nets"].pop("+5V") and None,
             s["nets"].update({"+5V": {"v_range": [4.5, 6.9]}}))) for v in ([4.7, 7.0], [4.4, 6.7]))),
        ("graph gaps: gate drive above V_GS,max, FET current, and ringing above V_DS,max", hit("vgs-overvoltage", "VIOLATION", "", lambda s: (hb(vgs_drive_v=22)(s), s["nodes"]["Q1"]["limits"].update(vgs_max=20)), **bridge)
         and "vgs-overvoltage" not in found(lambda s: (hb(vgs_drive_v=12)(s), s["nodes"]["Q1"]["limits"].update(vgs_max=20)), **bridge) and "vgs-overvoltage" not in found(lambda s: (hb()(s), s["nodes"]["Q1"]["limits"].update(vgs_max=20)), **bridge)
         and hit("fet-current", "VIOLATION", "Q1", lambda s: (hb()(s), s["nodes"]["Q1"]["limits"].update(i_max_a=4)), **bridge) and hit("vds-max", "VIOLATION", "", hb(overshoot_v=40), **bridge)),
        ("graph gaps: auditing one block alone ignores the faults of the others, and still knows its current",
         alone("mcu") == (False, True) and alone("buck") == (True, True)),
        ("graph gaps: a load switch hands its load current up the tree and heats with it",
         hit("iout-max", "VIOLATION", "1.3 A", ls_spec(1.0), **ls) and hit("fet-current", "VIOLATION", "Q1", lambda s: (ls_spec(0.5)(s), s["nodes"]["Q1"]["limits"].update(i_max_a=0.4)), **ls) and hit("rail-voltage-drift", "VIOLATION", "VSW", lambda s: (ls_spec(0.5)(s), s["nodes"]["Q1"]["limits"].update(rds_hot_mohm=4000)), **ls)),
        ("graph gaps: a boost input above its output, and start-up current of a large output capacitor",
         hit("boost-vin-above-vout", "VIOLATION", "", lambda s: (bst_spec(vsw_max=40)(s), s["nets"].update({"+24V": {"v_range": [6.5, 7.2]}})), **bst)
         and hit("startup-inrush", "VIOLATION", "", lambda s: s["nodes"]["U1"]["limits"].update(t_ss_ms=0.05)) and hit("startup-unknown", "REVIEW", "", lambda s: s["nodes"]["U1"]["limits"].pop("t_ss_ms"))),
        ("graph gaps: a crystal without data or with one load capacitor is not a pass",
         hit("crystal-data", "MISSING", "freq_mhz", lambda s: s["blocks"][1].update(parts=["U2", "Y1"]), parts={"Y1": "XTAL"}, wires={"XI": "Y1.1 U2.5:XI:input", "XO": "Y1.2 U2.6:XO:output"})
         and hit("crystal-caps-missing", "VIOLATION", "1/2", lambda s: s["blocks"][1].update(parts=["U2", "Y1"]), parts={"Y1": "8MHz 18pF", "C5": "22pF"}, wires={"XI": "Y1.1 U2.5:XI:input C5.1", "XO": "Y1.2 U2.6:XO:output", "GND": "C5.2"})),
        ("graph gaps: a hot R_DS(on) is scaled from 125 C with the slope defined at 25 C and a part without a slope stays put",
         near(float(re.search(r"T_J=([\d.]+)", rds({"rds_is_hot": True, "rds_alpha": 0.0})[:200])[1]), float(re.search(r"T_J=([\d.]+)", rds({"rds_is_hot": False, "rds_alpha": 0.0})[:200])[1]))
         and float(re.search(r"T_J=([\d.]+)", rds({"rds_is_hot": True}))[1]) < float(re.search(r"T_J=([\d.]+)", rds({"rds_is_hot": False}))[1])),
        ("graph gaps: copper distance, track to the corner of a long pad (0.097 mm), pad to pad, rotated pad",
         near(gap(line(0, 2, 3.5, 0.5, 0.1), pad(0, 0, 6, 1)), 0.0970) and near(gap(pad(0, 0, 1, 1), pad(1.4, 0, 1, 1)), 0.4) and near(gap(pad(0, 0, 1, 1, 45), pad(2, 0, 1, 1)), 0.7929)
         and gap(line(-5, 0, 5, 0, 0.1), pad(0, 0, 1, 1)) < 0 and near(gap(line(0, 0, 9, 0, 0.1), line(0, 1, 9, 1, 0.2)), 0.7)
         and near(gap(pad(0, 0, 2, 2, 0, "circle"), pad(2.1213, 2.1213, 2, 2, 0, "circle")), 1.0) and near(gap(pad(0, 0, 2, 1, 0, "oval"), pad(0, 2, 1, 1, 0, "roundrect", 0.5)), 1.0)),
        ("graph gaps: a fitted gate resistor slows the FET: 22 ohm, 35 nC, 10 V drive, 4.5 V plateau is 140 ns on and 171 ns off",
         [round(x) for x in gate("22")] == [140, 171] and gate("1") == (30.0, 30.0)),
        ("graph gaps: a resettable fuse holds less when warm (1 A is 0.78 A at 50 C), and a short peak above the rating is reported",
         hit("series-current", "VIOLATION", "0.784 A at 50", fuse(1.0, 0.9), **fused("PTC 1A")) and "series-current" not in found(fuse(1.0, 0.7), **fused("1A"))
         and hit("series-peak", "REVIEW", "time-current", fuse(1.0, 0.7, 1.5), **fused("1A")) and "series-peak" not in found(fuse(1.0, 0.7, 0.9), **fused("1A"))),
        ("graph gaps: the current limit set by a resistor (820 V / 1.2k = 0.683 A) replaces the part's own maximum",
         hit("series-current", "VIOLATION", "limit set by R9", lambda s: (fuse(5.0, 0.9)(s), s["nodes"]["F1"]["limits"].update(i_max_from_r={"ref": "R9", "amp_ohm": 820})), **{**fused("EFUSE"), "parts": {"F1": "EFUSE", "R9": "1.2k"}})
         and hit("series-peak", "VIOLATION", "0.683", lambda s: (fuse(5.0, 0.6, 0.8)(s), s["nodes"]["F1"]["limits"].update(i_max_from_r={"ref": "R9", "amp_ohm": 820})), parts={"F1": "x", "R9": "1.2k"}, wires={**fused("x")["wires"], "ILIM": "R9.1 J2.4"})),
        ("graph gaps: an LED string counts in the rail current and in the ngspice copy of it alike", "VIOLATION" not in found(led(0.1, duty=0.5), **lit).get("spice-power-divergence", "")
         and near(1e3 * checks.led_amps(design(led(0.1), **lit), {"name": "led", "r": "R9", "parts": ["R9", "D9"]}, 6.9), 49)),
        ("graph gaps: LED string current is worked out from its resistor ((6.9 - 2.0) / 100 = 49 mA)",
         hit("led-current", "VIOLATION", "0.049", led(0.03), **lit) and "led-current" not in {r for r, t in found(led(0.1), **lit).items() if "VIOLATION" in t} and hit("resistor-heat", "VIOLATION", "R9", led(0.1), **lit)
         and "resistor-heat" not in {r for r, t in found(led(0.1, duty=0.1), **lit).items() if "VIOLATION" in t}),
        ("graph gaps: a comparator threshold is compared with the wanted trip voltage (1.2 V behind 10:1 is 12 V +/- 1.8 %)",
         trip([11, 13]) == ["INFO"] and trip([12.5, 13]) == ["VIOLATION"] and trip([11, 11.9]) == ["VIOLATION"]),
        ("graph gaps: a boot strap must sit at its level at power-up, and one without a resistor is asked for",
         strap("high", "+5V") == "" and strap("low", "+5V") == "VIOLATION" and strap("high", "GND") == "VIOLATION" and strap("low", "GND") == "" and strap("high", "J2X") == "MISSING"
         and strap("high", "+5V", parts={"R7": "1k", "SW1": "BTN"}, wires={"BT": "R8.1 R7.1 U2.7:BOOT:input", "KEY": "R7.2 SW1.1", "GND": "SW1.2"}) == ""),
        ("graph gaps: a pin domain other than the supply is wrong, unless the part makes its own I/O voltage below it",
         hit("domain-supply", "VIOLATION", "VIN", lambda s: pins(s, "U2", IO={"role": "cmos_in", "domain": "VIN"}), wires={"SIG": "U2.3:IO:input J2.1"})
         and hit("domain-supply", "VIOLATION", "io_v", dom33(), **dom33w) and "domain-supply" not in found(dom33(io_v=3.3), **dom33w)
         and hit("domain-supply", "VIOLATION", "VIN", lambda s: (pins(s, "U2", IO={"role": "cmos_in", "domain": "VIN"}), s["nodes"]["U2"]["limits"].update(io_v=3.3)), wires={"SIG": "U2.3:IO:input J2.1"})),
        ("graph gaps: a P-channel switch fitted the wrong way round conducts through its body diode",
         hit("body-diode-bypass", "VIOLATION", "Q1", ls_spec(0.5), **{**ls, "parts": {**ls["parts"], "Q1": "PMOS"}, "wires": {**ls["wires"], **pmos("+5V", "VSW")}})
         and "body-diode-bypass" not in found(ls_spec(0.5), **{**ls, "parts": {**ls["parts"], "Q1": "PMOS"}, "wires": {**ls["wires"], **pmos("VSW", "+5V")}})),
        ("graph gaps: all capacitors of a rail count, and a regulator gets the output capacitance its datasheet asks for",
         hit("min-output-cap", "VIOLATION", "", node("U1", c_out_min_uf=30)) and hit("min-output-cap", "REVIEW", "marked or effective", node("U1", c_out_min_uf=20))
         and hit("min-output-cap", "REVIEW", "6.6 uF effective", lambda s: (node("U1", c_out_min_uf=20)(s), s["nodes"]["C1"]["limits"].pop("c_eff_uf"))) and hit("min-output-cap", "INFO", "", lambda s: (node("U1", c_out_min_uf=30)(s), node("C7", c_eff_uf=15)(s)), parts={"C7": "22uF 25V"}, wires={"+5V": "C7.1", "GND": "C7.2"})),
        ("graph gaps: a rated capacitor on a net without a known voltage is listed", hit("cap-net-unknown", "REVIEW", "C8", parts={"C8": "100nF 16V"}, wires={"CPH": "C8.1 U1.9:CPH:passive", "CPL": "C8.2 U1.10:CPL:passive"})
         and "cap-net-unknown" not in found(parts={"C8": "100nF 16V"}, wires={"BOOT": "C8.1 U1.9:BOOT:passive", "SW": "C8.2"}) and "cap-net-unknown" not in found()),
        ("graph gaps: a 3.3 V output of a module fed from a higher rail does not count as driving that rail's voltage",
         "VIOLATION" not in found(mod(io_v=3.3), **modw).get("back-feed", "") and hit("back-feed", "VIOLATION", "", mod(), **modw)),
        ("graph gaps: the bootstrap capacitor must reach the switch node, also behind a 10 ohm resistor, and BOOT0 of a controller is something else",
         hit("sch-bootstrap", "VIOLATION", "C8 goes to GND", parts=boot, wires={"BST": "U1.9:BST C8.1", "GND": "C8.2"}) and "sch-bootstrap" not in found(parts=boot, wires={"BST": "U1.9:BST C8.1", "SW": "C8.2"})
         and "sch-bootstrap" not in found(parts={**boot, "R8": "10"}, wires={"BST": "U1.9:BST R8.1", "BSTR": "R8.2 C8.1", "SW": "C8.2"}) and "sch-bootstrap" not in found(wires={"B0": "U2.9:BOOT0:input J2.1"})),
        ("graph gaps: a charge-pump capacitor to ground sees the motor supply plus 10 V (34 V), one to the supply does not",
         hit("charge-pump-cap", "VIOLATION", "34 V", parts={**drv, "C8": "1uF 25V"}, wires=drv_w("GND")) and "charge-pump-cap" not in found(parts={**drv, "C8": "1uF 50V"}, wires=drv_w("GND"))
         and hit("charge-pump-cap", "REVIEW", "unknown", parts={**drv, "C8": "1uF"}, wires=drv_w("GND")) and "charge-pump-cap" not in found(parts={**drv, "C8": "1uF 25V"}, wires=drv_w("VIN"))
         and hit("charge-pump-cap", "VIOLATION", "34 V", parts={**drv, "C8": "1uF 25V"}, wires={**drv_w("GND"), "+5V": "U7.2:VM:power_in", "VIN": "U7.4:VDRAIN:passive"})),
        ("graph gaps: a gate divider must turn the FET on: 100k over 10k leaves 4.1 of 4.5 V, swapped 0.41 V",
         "gate-drive" not in found(**gated("100k", "10k")) and hit("gate-drive", "VIOLATION", "0.41 to", **gated("10k", "100k")) and hit("gate-drive", "REVIEW", "2.25 to", **gated("10k", "10k"))
         and hit("gate-drive", "VIOLATION", "below its 2.4 V", node("Q7", vgs_th=[1.0, 2.4]), **gated("10k", "10k")) and hit("gate-drive", "VIOLATION", "limit 5 V", node("Q7", vgs_max=5), **gated("100k", "10k"))
         and hit("gate-drive", "VIOLATION", "0.41 to", lambda s: pins(s, "U2", IO={"role": "cmos_out", "domain": "+5V"}), parts={"Q8": "NFET", "R7": "100k", "R8": "10k"}, wires={"IOX": "U2.3:IO:output R7.1", "G8": "R7.2 R8.1 Q8.1:G", "GND": "R8.2 Q8.2:S", "OUT8": "Q8.3:D J2.1"})),
        ("graph gaps: gate drive: a clamp diode turns too much voltage into a question, an N-channel high side is not judged as a P-channel, and a module drives with its own I/O voltage",
         hit("gate-drive", "REVIEW", "must clamp", node("Q7", vgs_max=4), **wired(gated("100k", "10k"), {"D9": "10V"}, {"+5V": "D9.1", "G7": "D9.2"}))
         and "gate-drive" not in found(lambda s: s["nodes"].update(Q7={"kind": "mosfet_n", "source": "DS", "limits": {"vgs_max": 1}}), **gated("10k", "100k"))
         and all(hit("gate-drive", "VIOLATION", "limit 4 V", lambda s: (pins(s, "U2", IO={"role": "cmos_out", "domain": "+5V"}), node("Q8", vgs_max=4)(s), s["nodes"]["U2"]["limits"].update(lim)), parts={"Q8": "NFET", "R7": "100"}, wires={"IOX": "U2.3:IO:output R7.1", "G8": "R7.2 Q8.1:G", "GND": "Q8.2:S", "OUT8": "Q8.3:D J2.1"}) is bad for lim, bad in (({}, True), ({"io_v": 3.3}, False)))),
        ("graph gaps: overshoot adds to the switch voltage (24.5 + 5 V), ripple adds to the RMS current of 0.3 A",
         hit("switch-voltage", "VIOLATION", "29.5 V", lambda s: (bst_spec(vsw_max=27)(s), next(b for b in s["blocks"] if b["name"] == "b").update(overshoot_v=5)), **bst) and "switch-voltage" not in found(bst_spec(vsw_max=27), **bst)
         and hit("inductor-rms", "VIOLATION", "L1", node("L1", irms_a=0.302)) and not hit("inductor-rms", "VIOLATION", "L1", node("L1", irms_a=0.31))),
        ("graph gaps: divider faults are injected only into the audited block, and a boost without over-voltage protection is a question or, where one fault must be survived, a gap",
         [post._run_single_fault_fmea(design(), b, lambda *a: None) for b in ("mcu", "buck", None)] == [0, 1, 1]
         and hit("fmea-boost-runaway", "REVIEW", "R8 open", bst_spec(vsw_max=40), **bst_fb) and all(hit("fmea-boost-runaway", "MISSING", "", lambda s, k=k, v=v: (bst_spec(vsw_max=40)(s), s.update({k: v})), **bst_fb) for k, v in (("single_fault_required", True), ("fmea_targets", ["R8"])))),
        ("graph gaps: right-half-plane zero of a boost: 235 ohm x (4.5/24.5)^2 / (2 pi 47 uH) = 26.8 kHz", hit("boost-rhp-zero", "INFO", "26.8 kHz", bst_spec(vsw_max=40), **bst)),
        ("graph gaps: a part with two supplies is not judged by one limit", "supply-overvoltage" not in found(node("U2", v_abs_max=3.6), wires={"VIN": "U2.4:VBAT:power_in"})),
        ("graph gaps: air above a part's own limit, and a chip on a rail above its rating", hit("ambient-max", "VIOLATION", "40 C", node("U2", ta_max=40)) and "ambient-max" not in found(node("U2", ta_max=85))
         and hit("supply-overvoltage", "VIOLATION", "3.6 V", node("U2", v_abs_max=3.6))),
        ("graph gaps: a pulsed LED is judged by its average and by its pulse rating, an impossible duty is refused",
         hit("led-peak", "MISSING", "i_peak_max_a", led(0.03, duty=0.2), **lit) and hit("led-peak", "VIOLATION", "D9", lambda s: (led(0.03, duty=0.2)(s), node("D9", i_peak_max_a=0.04)(s)), **lit)
         and "VIOLATION" not in found(lambda s: (led(0.03, duty=0.2)(s), node("D9", i_peak_max_a=0.1)(s)), **lit).get("led-peak", "") and any("UNCHECKABLE" in t for t in found(led(0.1, duty=20), **lit).values())
         and any("UNCHECKABLE" in t for t in found(led(0.1, parts=["R9", "D9", "D99"]), **lit).values())),
        ("graph gaps: a short pulse through a diode is a question, through an electronic switch a violation, and i_peak_max_a answers it",
         hit("series-peak", "REVIEW", "D7", ser("D7", 1.0, 0.5, 1.2), **serw("D7")) and hit("series-peak", "VIOLATION", "U7", ser("U7", 1.0, 0.5, 1.2), **serw("U7"))
         and "series-peak" not in found(ser("D7", 1.0, 0.5, 1.2, i_peak_max_a=25), **serw("D7"))),
        ("graph gaps: a trip point counts the offset a second rail adds, and a misspelled strap level or limit rule is refused",
         trip([11, 12], hyst=True) == ["INFO"] and trip([11, 12]) == ["VIOLATION"] and strap("HIGH", "+5V") == "UNCHECKABLE"
         and any("amp_ohm" in t for t in found(lambda s: (fuse(5.0, 0.9)(s), s["nodes"]["F1"]["limits"].update(i_max_from_r=25200)), **fused("x")).values())),
        ("graph gaps: the public example fails on its three planted faults and passes once the resistors are right", example_board()),
        ("graph gaps: the schema document names every field the engine reads, and its example has no unknown one",
         not [k for v in bg.KNOWN_FIELDS.values() for k in v if not re.search(rf"(?<![\w]){k}(?![\w])", schema_doc)] and not [u for b in example["blocks"] for u in bg.unknown_fields("b", b, "block")] and not [u for n in example["nodes"].values() for u in bg.unknown_fields("n", n, "node") + bg.unknown_fields("n", n["limits"], "limits")]),
        ("graph gaps: spacing keeps growing above 500 V, and inner layers, masked tracks, and soldered pads have their own rows",
         near(clear(1000, False, "TP")[0], 5.0) and clear(48, False, "PP") == (0.40, 0.60) and clear(120, False, "TT")[0] == 0.40 and clear(48, False, "TT") == (0.13, 0.30) and clear(48, True, "TT")[0] == 0.10),
    ]


def test_graph_power_path(d: Path) -> list[tuple[str, bool]]:
    """What a real 16-cell battery board taught: parallel and opposed switches, cell stacks, shunts, ratings in symbol fields."""
    import bg_checks as checks
    import bg_postlayout as post
    import board_graph as bg
    import pcb_audit as pa
    from netlist_rules import ohms

    def graph(parts: dict, nets: dict, blocks: list[dict], volts: dict, limits: dict | None = None, **top):
        """parts: ref -> value or (value, footprint, {field: text}); nets: name -> 'ref.pin[:function[:type]] ...'"""
        text = "<export><components>"
        for ref, v in parts.items():
            value, fp, fields = v if isinstance(v, tuple) else (v, "F", {})
            text += f'<comp ref="{ref}"><value>{value}</value><footprint>{fp}</footprint><fields>' + "".join(f'<field name="{k}">{t}</field>' for k, t in fields.items()) + "</fields></comp>"
        text += "</components><nets>"
        for n, pins in nets.items():
            rows = [(tok.split(":") + ["", ""])[:3] for tok in pins.split()]
            text += f'<net name="{n}">' + "".join(f'<node ref="{a.split(".")[0]}" pin="{a.split(".")[1]}" pinfunction="{fn}" pintype="{ty}"/>' for a, fn, ty in rows) + "</net>"
        x = d / f"p{abs(hash((text, str(blocks), str(volts), str(limits), str(top))))}.xml"
        x.write_text(text + "</nets></export>", encoding="utf-8")
        return bg.BoardGraph(x, spec={"schema_version": 1, "ambient_c": [0, 45], "copper_oz": [1, 1], "supplies": {next(iter(nets)) if "VB" not in nets else "VB": {"connector": "J1", "i_max_a": 200}},
                                      "nets": {n: v if isinstance(v, dict) else {"v_range": v} for n, v in volts.items()}, "nodes": {r: {"source": "DS", "limits": v} for r, v in (limits or {}).items()}, "blocks": blocks, **top})

    def lines(g, *which) -> list[str]:
        return [f"{f.level} {f.rule} {f.text}" for c in which for f in c(g).findings]

    fet = {"vds_max": 80, "rds_hot_mohm": 2, "tj_max": 175, "rth_ja": 40, "i_max_a": 50}
    sw = lambda name, part, a, b, *more: {"name": name, "type": "switch", "in": a, "out": b, "part": part, "overshoot_v": 1, **({"parallel": list(more)} if more else {})}
    load = lambda net, amps: {"name": "load", "type": "load", "in": net, "parts": ["J2"], "current_a": amps, "source": "x"}
    rails = {"VB": [60, 60], "MID": [59, 60], "VP": [58, 60]}

    def pair(second: str = "VP", extra: tuple = (), n: int = 1, unbalance: float | None = None, amps: float = 100, overshoot: float = 1):
        """Q1.. from VB to MID and Q9 from MID to VP. Q1 has its source on VB: its body diode conducts forward."""
        firsts = [f"Q{k + 1}" for k in range(n)]
        nets = {"VB": "J1.1 " + " ".join(f"{q}.2:S" for q in firsts), "MID": " ".join(f"{q}.3:D" for q in firsts) + (" Q9.3:D" if second == "VP" else " Q9.2:S"),
                "VP": "J2.1 " + ("Q9.2:S" if second == "VP" else "Q9.3:D"), "G": " ".join(f"{q}.1:G" for q in firsts) + " Q9.1:G D5.1", "GND": "J1.2 J2.2"}
        nets["VB"] += " D5.2"
        first = {**sw("a", "Q1", "VB", "MID", *firsts[1:]), "overshoot_v": overshoot, **({"unbalance": unbalance} if unbalance else {})}
        return graph({**{q: "NFET" for q in (*firsts, "Q9")}, "J1": "IN", "J2": "OUT", "D5": "16V"}, nets, [first, sw("b", "Q9", "MID", "VP"), load("VP", amps), *extra], rails, {q: fet for q in (*firsts, "Q9")})

    opposed, same_way, tapped = (lines(g, bg.check_c1_integrity) for g in (pair(), pair("MID"), pair(extra=({"name": "tap", "type": "load", "in": "MID", "parts": ["J1"], "current_a": 1, "source": "x"},))))

    beside_each_other = lines(graph({"Q1": "NFET", "Q9": "NFET", "J1": "IN", "J2": "OUT"}, {"VB": "J1.1 Q1.2:S Q9.3:D", "VP": "J2.1 Q1.3:D Q9.2:S", "G": "Q1.1:G Q9.1:G", "GND": "J1.2 J2.2"}, [sw("a", "Q1", "VB", "VP"), sw("b", "Q9", "VB", "VP"), load("VP", 1)], rails, {"Q1": fet, "Q9": fet}), bg.check_c1_integrity)
    one_reversed = graph({"Q1": "NFET", "Q2": "NFET", "J1": "IN", "J2": "OUT"}, {"VB": "J1.1 Q1.3:D Q2.2:S", "VP": "J2.1 Q1.2:S Q2.3:D", "G": "Q1.1:G Q2.1:G", "GND": "J1.2 J2.2"}, [sw("a", "Q1", "VB", "VP", "Q2"), load("VP", 1)], rails, {"Q1": fet, "Q2": fet})
    mixed = lines(graph({"Q1": "NFET", "Q2": "NFET", "Q9": "NFET", "J1": "IN", "J2": "OUT"}, {"VB": "J1.1 Q1.3:D Q2.2:S", "MID": "Q1.2:S Q2.3:D Q9.2:S", "VP": "J2.1 Q9.3:D", "G": "Q1.1:G Q2.1:G Q9.1:G", "GND": "J1.2 J2.2"},
                        [sw("a", "Q1", "VB", "MID", "Q2"), sw("b", "Q9", "MID", "VP"), load("VP", 1)], rails, {q: fet for q in ("Q1", "Q2", "Q9")}), bg.check_c1_integrity)

    def chan(about: str) -> bool | None:
        """True when a part with this description conducts from its drain (VB) to its source, as a P-channel part does."""
        g = graph({"Q1": about, "J1": "IN", "J2": "OUT"}, {"VB": "J1.1 Q1.3:D", "VP": "J2.1 Q1.2:S", "G": "Q1.1:G", "GND": "J1.2 J2.2"}, [sw("a", "Q1", "VB", "VP"), load("VP", 1)], rails, {"Q1": fet})
        return g.body_diode_forward(g.blocks[0])

    apart = graph({"J1": "IN", "J2": "x"}, {"VB": "J1.1", "A": "J2.1", "B": "J2.2", "G1": "J2.3", "G2": "J2.4", "G3": "J2.5", "GND": "J1.2"}, [{"name": "o", "type": "other", "reason": "x"}],
                  {"VB": [20, 60], "A": {"rides": {"on": "GND", "v": [0, 5]}}, "B": {"rides": {"on": "GND", "v": [0, 9]}}, **{g: {"rides": {"on": "VB", "v": [10, 12]}} for g in ("G1", "G2")}, "G3": {"rides": {"on": "VB", "v": [10, 12]}, "powered_when": "other"}})

    def fet_amps(n: int, unbalance: float | None = None) -> list[str]:
        g = pair(n=n, unbalance=unbalance)
        return [t for t in lines(g, checks.check_c3_kcl_solver, checks.check_c4_stress) if "fet-current" in t and "Q9" not in t]

    hot = (lambda g: g.split_heat(g.blocks[0], 8.0))(pair(n=4))

    taps = {f"T{k}": {"rides": {"on": f"T{k - 1}", "v": [2.5, 4.2]}} for k in range(1, 17)}
    stack = graph({"J1": "IN", "J2": "x", "C1": "220nF 10V", "C2": "220nF 10V"}, {"VB": "J1.1", **{f"T{k}": f"J2.{k + 1}" + (" C1.1" if k == 16 else " C1.2 C2.1" if k == 15 else " C2.2" if k == 3 else "") for k in range(17)}, "GND": "J1.2"},
                  [{"name": "o", "type": "other", "reason": "x"}], {"VB": [60, 60], "T0": [0, 0], **taps})
    gate = graph({"J1": "IN", "J2": "x"}, {"VB": "J1.1", "GATE": "J2.1", "SENSE": "J2.2", "GND": "J1.2"}, [{"name": "o", "type": "other", "reason": "x"}],
                 {"VB": [20, 60], "GATE": {"rides": {"on": "VB", "v": [-0.5, 12]}}, "SENSE": {"rides": {"on": "VB", "v": [-1, 0]}}})

    def refused(nets: dict) -> bool:
        try:
            graph({"J1": "IN", "J2": "x"}, {"VB": "J1.1", "A": "J2.1", "B": "J2.2"}, [{"name": "o", "type": "other"}], {"VB": [5, 5], **nets})
        except bg.Uncheckable:
            return True
        return False

    shunt = graph({"J1": "IN", "R1": "1m", "R2": "30", "R3": "10"}, {"VB": "J1.1 R2.1", "RET": "J1.2 R1.1", "SP": "R1.2", "SN": "R1.3", "GND": "J1.3 R1.4 R3.2", "X": "R2.2 R2.3 R3.1"}, [{"name": "o", "type": "other"}], {"VB": [40, 40], "RET": [0.1, 0.1]})
    volts = checks.solve_linear_mna(shunt, {"VB": 40.0, "RET": 0.1})[0]

    def buck_ic(**lim):
        g = graph({"J1": "IN", "U1": "BUCK", "L1": "10uH", "U2": "LOAD", "C1": "47uF 10V", "C2": ("100nF 16V", "F", {}), "D1": "SS34"},
                  {"VB": "J1.1 U1.1:VIN:power_in", "SW": "U1.2:SW:output L1.1 C2.1 D1.1", "V3": "L1.2 U2.1:VDD:power_in C1.1", "BOOT": "U1.3:BOOT:input C2.2", "SIG": "U2.3:IN:input C1.3", "GND": "J1.2 U1.4:GND:power_in U2.2:GND:power_in C1.2 D1.2"},
                  [{"name": "buck", "type": "buck", "ic": "U1", "in": "VB", "out": "V3"}, {"name": "l", "type": "load", "in": "V3", "parts": ["U2"], "current_a": 0.5, "source": "x"}], {"VB": [60, 66], "V3": [3.3, 3.3]},
                  {"U1": {"vin_min": 4, "vin_max": 80, "iout_max": 1, "ilim_min": 2, "fsw_khz": [450, 500], "rds_hs_mohm": 300, "rds_ls_mohm": 130, "tj_max": 150, "rth_ja": 40, "ton_min_ns": 125, **lim}, "L1": {"isat_a": 3, "irms_a": 3, "dcr_mohm": 50}})
        return lines(g, bg.check_c1_integrity, checks.check_c2_interface, checks.check_c3_kcl_solver, checks.check_c4_stress)

    plain, folding = buck_ic(), buck_ic(f_foldback=True)

    def fp(ref: str, pads: list[tuple]):
        square = lambda x, y, w: [([(x - w / 2, y - w / 2), (x + w / 2, y - w / 2), (x + w / 2, y + w / 2), (x - w / 2, y + w / 2)], 0.0)]
        out = pa.Footprint(ref, "", "F.Cu", 0, 0, 0.0)
        for num, x, y, net in pads:
            out.pads.append(pa.Pad(ref, num, x, y, 0.2, 0.2, 0.0, {"F.Cu"}, net, "smd", outline=square(x, y, 0.2)))
        return out

    def near_chip(track_gap: float, x: float = 0.0) -> list[str]:
        """Pins of U1 are 0.2 mm apart; a track on net VB ends at its pin and passes the GND pin at track_gap."""
        g = graph({"J1": "IN", "U1": "x"}, {"VB": "J1.1 U1.1", "GND": "J1.2 U1.2", "N": "U1.3"}, [{"name": "o", "type": "other"}], {"VB": [60, 60]})
        y = 0.1 + track_gap + 0.05
        b = pa.Board(["F.Cu", "B.Cu"], {}, {"U1": fp("U1", [("1", 0, 0, "VB"), ("2", 0.4, 0, "GND"), ("3", 9, 0, "N")])}, [pa.Segment("F.Cu", 0, y, 0.4, y, 0.1, "VB")] if not x else [], [], [], [], [])
        if x:  # the same distance, between two other parts
            b.footprints |= {"R8": fp("R8", [("1", x, 0, "VB")]), "R9": fp("R9", [("1", x + 0.2 + track_gap, 0, "GND")])}
        got: list[str] = []
        post._check_hv_clearance(g, b, lambda lv, sc, rule, text: got.append(f"{lv} {rule} {text}"))
        return got

    def parallel_tracks(length: float) -> list[str]:
        g = graph({"J1": "IN", "U1": "x"}, {"VB": "J1.1 U1.1", "GND": "J1.2 U1.2", "N": "U1.3"}, [{"name": "o", "type": "other"}], {"VB": [60, 60]})
        b = pa.Board(["F.Cu", "B.Cu"], {}, {"U1": fp("U1", [("1", 0, 0, "VB"), ("2", 0, 0.3, "GND"), ("3", 9, 9, "N")])}, [pa.Segment("F.Cu", 0, 0, length, 0, 0.2, "VB"), pa.Segment("F.Cu", 0, 0.3, length, 0.3, 0.2, "GND")], [], [], [], [])
        got: list[str] = []
        post._check_hv_clearance(g, b, lambda lv, sc, rule, text: got.append(f"{lv} {rule} {text}"))
        return got

    def parity(sch: dict, pads: list[tuple], other: str = "J1") -> list[str]:
        g = graph({"U1": "x", other: "y"}, sch, [{"name": "o", "type": "other"}], {})
        b = pa.Board(["F.Cu", "B.Cu"], {}, {r: fp(r, [(n, 3 * k, 0, net) for k, (ref, n, net) in enumerate(pads) if ref == r]) for r in ("U1", other)}, [], [], [], [], [])
        got: list[str] = []
        post._check_board_matches_netlist(g, b, lambda lv, sc, rule, text: got.append(f"{lv} {rule} {text}"))
        return [t for t in got if any(k in t for k in ("mismatch", "renamed", "missing", "extra"))]

    def hss(supply: str, supply_type: str, in_type: str) -> list[str]:
        g = graph({"J1": "x", "U7": "SWITCH", "J2": "y"}, {"VB": f"J1.1 U7.1:{supply}:{supply_type}", "CTL": f"U7.2:IN:{in_type}", "O1": "U7.3:OUT:output J2.1", "GND": "J1.2 J2.2"}, [sw("s", "U7", "VB", "O1"), load("O1", 1)], {"VB": [24, 24]}, {"U7": fet})
        return lines(g, bg.check_c1_integrity)

    pack = graph({"J1": "x", "RN1": "10k"}, {"V5": "J1.1 RN1.1:R1.1", "MID": "RN1.8:R1.2 RN1.2:R2.1", "GND": "RN1.7:R2.2"}, [{"name": "o", "type": "other"}], {"V5": [5, 5]})
    def pack_heat(used: int, value: str = "556") -> list[str]:
        """A 4 x 0603 pack of 556 ohm across 5 V: 45 mW in each element that is connected to both rails."""
        pads = [(k, 9 - k) for k in range(1, 5)]
        nets = {"V5": "J1.1 " + " ".join(f"RN1.{a}:R{a}.1" for a, _ in pads), "GND": "J1.2 " + " ".join(f"RN1.{b}:R{a}.2" for a, b in pads[:used]), **{f"N{a}": f"RN1.{b}:R{a}.2 J1.{a + 2}" for a, b in pads[used:]}}
        return lines(graph({"J1": "x", "RN1": (value, "R_Array_Convex_4x0603", {})}, nets, [{"name": "o", "type": "other"}], {"V5": [5, 5]}), checks.check_c4_stress)

    power_in = ":power_in"
    tree = graph({"J1": "x", "J3": "u", "F1": "2A", "F2": "1A", "U1": "BUCK", "L1": "10uH", "D1": "SS34", "D2": "SS34", "U2": "LDO", "J2": "y"},
                 {"VIN": "J1.1 F1.1", "VF": f"F1.2 U1.1:VIN{power_in} F2.2", "AUX": "F2.1 J2.1", "SW": "U1.2:SW L1.1", "V5": "L1.2 D1.2:A U1.3:FB", "VBUS": "J3.1 D2.2:A", "VSYS": f"D1.1:K D2.1:K U2.1:VDD{power_in}", "GND": "J1.2 J2.2 J3.2"}, [{"name": "o", "type": "other"}], {})
    run("board_graph.py", "draft", str(tree.netlist_path), "--out", str(d / "tree.json"))
    drafted = json.loads((d / "tree.json").read_text(encoding="utf-8"))["blocks"]
    sch = {"VB": "J1.1", "unconnected-(U1-A)": "U1.1 U1.2", "N1": "U1.3 J1.2"}
    rated = lambda value, **fields: bg.ComponentNode(ref="C1", value=value, footprint="", sheet="", about="", fields=fields).rated_v()
    any_of = lambda got, *needles: any(all(n in t for n in needles) for t in got)
    near = lambda a, b, tol=0.02: abs(a - b) <= tol * abs(b)
    return [
        ("graph path: shunt values 300u, 0.3m, R001, 2R2 and 4k7 are read as ohms, a part number is not",
         [ohms(x) for x in ("300µ", "300u", "0.3m", "R001", "2R2", "4k7")] == [0.0003, 0.0003, 0.0003, 0.001, 2.2, 4700.0] and ohms("WSL2512") is None),
        ("graph path: two opposed switches in series can open; the same way round, or with a load between them, they cannot",
         any_of(opposed, "INFO back-to-back-switch") and not any_of(opposed, "body-diode-bypass") and any_of(same_way, "VIOLATION body-diode-bypass") and any_of(tapped, "VIOLATION body-diode-bypass")),
        ("graph path: two opposed switches side by side do not block each other, and one reversed FET among parallel ones opens the way",
         any_of(beside_each_other, "VIOLATION body-diode-bypass") and not any_of(beside_each_other, "INFO back-to-back-switch") and one_reversed.body_diode_forward(one_reversed.blocks[0]) is True and pair(n=4).body_diode_forward(pair(n=4).blocks[0]) is True),
        ("graph path: parallel FETs that point both ways block nothing, also with a third one in series", any_of(mixed, "VIOLATION body-diode-bypass") and not any_of(mixed, "INFO back-to-back-switch")),
        ("graph path: 'top-channel' and 'on-chip' say nothing about the channel of a transistor", [chan(t) for t in ("top-channel switch", "on-chip load switch", "N-channel FET", "P-CH 30V", "Q_PMOS_GDS")] == [None, None, False, True, True]),
        ("graph path: tracks that stay close to each other beyond the pins of a chip are a layout fault", any_of(parallel_tracks(6.0), "VIOLATION hv-clearance") and not any_of(parallel_tracks(1.0), "VIOLATION")),
        ("graph path: a via that ends in a small island is cooled from one end only", post.via_rise_between_pours(2.7, 0.4, 0, [], 314.16, 0.035, one_end=True) > 1.8 * post.via_rise_between_pours(2.7, 0.4, 0, [], 314.16)),
        ("graph path: two nets that only meet at ground, or are powered at different times, have no common ride; two gates on one rail may each be off",
         apart.ride_dv("A", "B") is None and near(apart.ride_dv("G1", "G2"), 12) and apart.ride_dv("G1", "G3") is None),
        ("graph path: 100 A over four FETs is 30 A in the busiest one at 1.2 times its share, 27.5 A at 1.1; over two it is 60 A and too much for 50 A",
         not any("VIOLATION" in t for t in fet_amps(4)) and any_of(fet_amps(2), "VIOLATION", "60 A") and any_of(fet_amps(2, 1.1), "VIOLATION", "55 A") and not any("VIOLATION" in t for t in fet_amps(3))),
        ("graph path: heat of four equal FETs, 8 W together: 2 W each and 2 x 1.2^2 = 2.88 W in the busiest", near(hot["Q1"], 2.88) and all(near(hot[q], 2.0) for q in ("Q2", "Q3", "Q4"))),
        ("graph path: parallel FETs count as calculated, a gate clamp belongs to its switch, and lines that differ only in the part are one",
         not any_of(lines(pair(n=4), bg.check_c1_integrity), "uncalculated-parts") and not any_of(lines(pair(n=4), bg.check_c1_integrity), "unowned-parts")
         and any_of(lines(pair(n=4, overshoot=10), checks.check_c3_kcl_solver, checks.check_c4_stress), "Q1, Q2, Q3, Q4 V_DS")),
        ("graph path: cell 16 of a stack is 40 to 67.2 V above ground, 4.2 V above cell 15, and 50.4 V above cell 3 + 12 cells",
         near(stack.nets["T16"].v_range[1], 67.2) and near(stack.nets["T16"].v_range[0], 40.0) and near(stack.ride_dv("T16", "T15"), 4.2) and near(stack.ride_dv("T3", "T15"), 50.4) and stack.ride_dv("T3", "VB") is None),
        ("graph path: a 10 V capacitor across one cell is fine, across twelve it is not",
         any_of(got := lines(stack, checks.check_c4_stress), "VIOLATION", "C2") and not any_of(got, "C1 ")),
        ("graph path: a gate that rides 12 V above its rail is 72 V from ground and 13 V from a sense line on that rail",
         near(gate.nets["GATE"].v_range[1], 72) and near(gate.ride_dv("GATE", "VB"), 12) and near(gate.ride_dv("GATE", "SENSE"), 13)),
        ("graph path: a ride in a circle or without a range is refused", refused({"A": {"rides": {"on": "B", "v": [0, 1]}}, "B": {"rides": {"on": "A", "v": [0, 1]}}}) and refused({"A": {"rides": {"on": "VB"}}})),
        ("graph path: a power resistor with three pads is a resistor (40 V over 30 and 10 ohm is 10 V), and the sense pins of a four-pin shunt follow its current pins",
         near(volts["X"], 10.0) and near(volts["SP"], 0.1) and abs(volts["SN"]) < 1e-6),
        ("graph path: 3.3 V from 66 V at 500 kHz needs 100 ns; below a minimum of 125 ns a chip that lowers its frequency runs at 400 kHz",
         any_of(plain, "VIOLATION ton-min", "100 ns") and any_of(folding, "REVIEW ton-min-foldback", "400 kHz") and not any_of(folding, "VIOLATION ton-min")),
        ("graph path: a bootstrap pin needs only its capacitor, a logic input with only a capacitor is not driven; the diode at the switch node belongs to the buck",
         not any_of(plain, "undriven-input", "BOOT") and any_of(plain, "VIOLATION undriven-input", "U2.3") and not any_of(plain, "unowned-parts", "D1")),
        ("graph path: 0.15 mm beside pins that are 0.2 mm apart is a layout fault, 0.25 mm is what the chip allows",
         any_of(near_chip(0.15), "VIOLATION hv-clearance") and any_of(near_chip(0.25), "REVIEW hv-pin-pitch", "0.200 mm apart") and not any_of(near_chip(0.25), "VIOLATION")),
        ("graph path: the pitch of a chip excuses nothing that lies 20 mm away from it", any_of(near_chip(0.25, 20.0), "VIOLATION hv-clearance")),
        ("graph path: the same pins under another net name are a renamed net, one pin more or less is a wrong board",
         parity(sch, [("J1", "1", "VB"), ("J1", "2", "N1"), ("U1", "1", "Net-(U1-A)"), ("U1", "2", "Net-(U1-A)"), ("U1", "3", "N1")]) == ["REVIEW net-renamed 1 net(s) join the same pins under another name than in the schematic (run Update PCB from Schematic): Net-(U1-A)"]
         and any_of(parity(sch, [("J1", "1", "VB"), ("J1", "2", "N1"), ("U1", "1", "Net-(U1-A)"), ("U1", "2", "Net-(U1-A)"), ("U1", "3", "Net-(U1-A)")]), "VIOLATION board-netlist-mismatch")
         and any_of(parity(sch, [("J1", "1", "N1"), ("J1", "2", "VB"), ("U1", "1", "Net-(U1-A)"), ("U1", "2", "Net-(U1-A)"), ("U1", "3", "VB")]), "VIOLATION board-netlist-mismatch", "3 pad")),
        ("graph path: a lone via of 0.4 mm with 2.7 A between two 20 mm pours warms by about 3 C and four times that at twice the current; nine hot neighbours make a small pour useless",
         near(post.via_rise_between_pours(2.7, 0.4, 0, [], 314.16), 3.27, 0.02) and near(post.via_rise_between_pours(5.4, 0.4, 0, [], 314.16) / post.via_rise_between_pours(2.7, 0.4, 0, [], 314.16), 4.0)
          and post.via_rise_between_pours(6.5, 0.3, 1.0, [1.5, 1.5, 2, 2, 3, 3, 4, 4, 5], 314.16) > 100 and near(post.via_rise_between_pours(2.7, 0.4, 0.9, [2] * 60, 3000, 0.14), 21.6, 0.02)),
        ("graph path: on a high-side switch VCC is the supply and IN a logic pin; on a regulator IN stays the supply", not any_of(hss("VCC", "power_in", "input"), "wiring-pin-role") and any_of(hss("EN", "input", "power_in"), "wiring-pin-role")),
        ("graph path: a resistor pack divides and pulls like single resistors (10k over 10k of 5 V is 2.5 V), and the board still knows the whole part",
         near(checks.solve_linear_mna(pack, {"V5": 5.0})[0]["MID"], 2.5) and "RN1" in pack.arrays and "R1@RN1" in pack.nodes and parity({"V5": "U1.1 RN1.1:R1.1", "MID": "RN1.8:R1.2 RN1.2:R2.1", "GND": "RN1.7:R2.2"}, [("U1", "1", "V5"), ("RN1", "1", "V5"), ("RN1", "8", "MID"), ("RN1", "2", "MID"), ("RN1", "7", "GND")], "RN1") == []
         and any_of(parity({"V5": "U1.1 RN1.1:R1.1", "MID": "RN1.8:R1.2 RN1.2:R2.1", "GND": "RN1.7:R2.2"}, [("U1", "1", "V5"), ("RN1", "1", "V5"), ("RN1", "8", "GND"), ("RN1", "2", "MID"), ("RN1", "7", "GND")], "RN1"), "mismatch", "RN1.8")),
        ("graph path: four elements of a pack at 45 mW each are 180 mW in one small body, one alone is not", any_of(pack_heat(4), "REVIEW pack-heat", "RN1", "180 mW") and not any_of(pack_heat(1), "pack-heat") and not any_of(pack_heat(1, "100"), "pack-heat") and any_of(pack_heat(1, "100"), "VIOLATION resistor-stress")),
        ("graph path: more copper never makes a via hotter", all(post.via_rise_between_pours(2.0, 0.3, 0.01, [], a * 4) <= post.via_rise_between_pours(2.0, 0.3, 0.01, [], a) + 1e-9 for a in (50, 500, 5000, 50000, 500000))),
        ("graph path: a draft runs away from the input through fuse, diode, and regulator, and finds both diodes of an OR",
         {(b.get("part"), b["in"], b.get("out")) for b in drafted if b["type"] == "series"} == {("F1", "VIN", "VF"), ("F2", "VF", "AUX"), ("D1", "V5", "VSYS"), ("D2", "VBUS", "VSYS")}),
        ("graph path: a capacitor rating is found in the value or in a symbol field, a plain number only in a field named for it",
         rated("10uF 50V") == 50 and rated("10uF", Remarks="min. 100V") == 100 and rated("10uF", Remarks="24V bus decoupling") is None and rated("10uF", Note="100V") == 100 and rated("10uF", Note="100V rail, min. 16V") == 16 and rated("10uF", Voltage="25") == 25 and rated("10uF", Height="25") is None and rated("10uF") is None),
    ]


def test_graph_design(d: Path) -> list[tuple[str, bool]]:
    """C8: hand calculations that are repeated, chip supplies, I2C addresses, reset levels, and limits nobody tied to a part."""
    import bg_checks as checks
    import bg_design as design
    import board_graph as bg

    parts = {"J1": "IN", "J2": "OUT", "U1": "STM32", "U2": "XCVR", "U3": "TMP1075", "U4": "ADS1115", "U5": "TPS2553", "Q1": "PMOS", "D2": "BZT52C12", "R1": "47k", "R2": "4.7k", "R3": "4.7k", "R4": "68k 1%", "R5": "10k",
             "R6": "100k", "R7": "10k", "R8": "1k", "C1": "100nF", "L1": "33uH", "Q5": None, "D7": None}
    nets = {"VB": "J1.1 Q1.2:D", "V24": "Q1.3:S J2.1 R6.1 D2.1:K L1.1", "GND": "J1.2 J2.2 U1.9:VSS:power_in U2.9:GND:power_in U3.9:GND:power_in U4.9:GND:power_in U5.9:GND:power_in R1.2 R4.2 R5.2 R7.2 U4.4:ADDR C1.2 U3.6:A1",
            "V3": "U1.1:VDD:power_in U2.1:VCC:power_in U3.1:VCC:power_in U4.1:VDD:power_in R2.1 R3.1 U3.5:A0", "G": "Q1.1:G R1.1 D2.2:A", "SDA": "U1.2:PB7 U3.2:SDA U4.2:SDA R2.2", "SCL": "U1.3:PB6 U3.3:SCL U4.3:SCL R3.2",
            "DE": "U1.4:PA1:bidirectional U2.2:DE:input R5.1", "ADC": "U1.5:PA2:bidirectional R6.2 R7.1 R8.1", "V5": "U5.1:IN:power_in J2.3", "SENS": "U5.6:OUT:power_out J2.4", "LIM": "U5.5:ILIM R4.1", "X": "C1.1 R8.2", "Y": "L1.2"}

    def board(change: dict | None = None, rewire: dict | None = None, **top):
        """A 24 V input FET, a controller, two I2C chips, and a load switch; `change` replaces values, None removes a part."""
        p = {**parts, **(change or {})}
        text = "<export><components>" + "".join(f'<comp ref="{k}"><value>{v}</value><footprint>F</footprint></comp>' for k, v in p.items() if v is not None) + "</components><nets>"
        for n, pins in {**nets, **(rewire or {})}.items():
            rows = [(tok.split(":") + ["", ""])[:3] for tok in pins.split() if p.get(tok.split(".")[0], "") is not None]
            text += f'<net name="{n}">' + "".join(f'<node ref="{a.split(".")[0]}" pin="{a.split(".")[1]}" pinfunction="{fn}" pintype="{ty}"/>' for a, fn, ty in rows) + "</net>"
        x = d / f"d{abs(hash((text, json.dumps(top, sort_keys=True))))}.xml"
        x.write_text(text + "</nets></export>", encoding="utf-8")
        more = top.pop("nodes", {})
        nodes = {"Q1": {"source": "DS", "kind": "mosfet_p", "limits": {"i_max_a": 50, "r_mohm": 17, "vgs_max": 20, "tj_max": 175, "rth_ja": 40}}, "U5": {"source": "DS", "limits": {"i_max_a": 0.34, "r_mohm": 135}}}
        spec = {"schema_version": 1, "ambient_c": [0, 50], "copper_oz": [1, 1], "supplies": {"VB": {"connector": "J1", "v_range": [18, 30]}}, "nets": {"VB": [18, 30], "V24": [18, 30], "V3": [3.2, 3.4], "V5": [4.8, 5.2], "SENS": [4.7, 5.2], **top.pop("nets", {})},
                "nodes": {k: {**nodes.get(k, {"source": "DS"}), **more.get(k, {})} for k in {**nodes, **more}},
                "blocks": [{"name": "in", "type": "series", "part": "Q1", "in": "VB", "out": "V24"}, {"name": "sens", "type": "series", "part": "U5", "in": "V5", "out": "SENS"}, {"name": "l", "type": "load", "in": "V24", "parts": ["J2"], "current_a": 4, "source": "x"}, *top.pop("blocks_extra", [])], **top}
        return bg.BoardGraph(x, spec=spec)

    def c8(**kw) -> list[str]:
        g = board(**kw)
        checks.check_c3_kcl_solver(g)
        return [f"{f.level} {f.rule} {f.scope}: {f.text}" for f in design.check_c8_design(g).findings]

    any_of = lambda got, *needles: any(all(n in t for n in needles) for t in got)
    form = lambda expr, change=None, rewire=None, nodes=None, **lim: c8(change=change, rewire=rewire, nodes=nodes or {}, formulas=[{"name": "f", "expr": expr, "source": "eq. 3", **(lim or {"max": 1e9})}])
    span = lambda expr, **kw: design.Formula(expr, board(**kw)).span()
    near = lambda a, b, tol=1e-3: abs(a - b) <= tol * abs(b)

    def refused(expr: str) -> bool:
        try:
            design.Formula(expr, board()).span()
        except bg.Uncheckable:
            return True
        return False

    def whole(**kw) -> list[str]:
        g = board(**kw)
        return [f"{f.level} {f.rule} {f.text}" for f in checks.check_c2_interface(g).findings]

    limit = "25230 / (R4 / 1000) ** 1.016"
    addr = {"U3": {"i2c_addr": {"base": "0x48", "pins": {"A0": 1, "A1": 2}}}, "U4": {"i2c_addr": {"pin": "ADDR", "map": {"GND": "0x48", "V3": "0x49", "SDA": "0x4A"}}}}
    behind = {"DE": "U1.4:PA1:bidirectional R8.1", "GT": "R8.2 R5.1 Q5.1:G", "GND": nets["GND"] + " Q5.2:S", "ADC": "U1.5:PA2:bidirectional R6.2 R7.1", "X": "C1.1", "QD": "Q5.3:D J2.8"}
    gate_line = {"GT": {"reset": {"level": "low", "boot": "pull-up"}}, "V3": [4.9, 5.0]}
    gate_parts = {"R8": "100", "R5": "6.8k", "Q5": "NFET"}
    wheel = lambda first, second, net="V24": {net: nets[net] + f" D7.{first}", "GND": nets["GND"] + f" D7.{second}"}
    tvs = lambda vrwm, volts: c8(rewire={"BUS": "J2.9 D7.1:K", "GND": nets["GND"] + " D7.2:A"}, change={"D7": "PESD"}, nets={"BUS": volts} if volts else {}, nodes={"D7": {"limits": {"vrwm": vrwm}}})
    p_gate = lambda rail: {rail: nets[rail] + " R8.1", "PG": "R8.2 Q1.4:G2 J2.11", "ADC": "U1.5:PA2:bidirectional R6.2 R7.1", "X": "C1.1"}
    two_rails = {"V5": nets["V5"] + " U1.8:VBUS:power_in", "V3": nets["V3"] + " U1.10:VDD:power_in"}
    up = {"GND": nets["GND"].replace(" R5.2", ""), "V3": nets["V3"] + " R5.2"}
    a0 = {"V3": nets["V3"].replace(" U3.5:A0", ""), "GND": nets["GND"] + " U3.5:A0"}
    return [
        ("graph design: a stored formula gives the limit of a load switch with 1 % of its resistor (68k: 343 to 350 mA)", (lambda s: near(s[0], 25230 / 68.68 ** 1.016) and near(s[1], 25230 / 67.32 ** 1.016))(span(limit)) and any_of(form(limit, min=300), "INFO formula-ok", "343", "350")),
        ("graph design: the same formula fails when the resistor becomes 120k, and when it is taken out", any_of(form(limit, {"R4": "120k"}, min=300), "VIOLATION formula f:", "wanted at least 300") and any_of(form(limit, {"R4": None}, min=300), "VIOLATION formula-part-gone f:", "R4")),
        ("graph design: a result above its maximum fails, one exactly on it does not", any_of(form("R1", max=47000), "VIOLATION formula f:", "wanted at most 47000") and any_of(form("R1", nodes={}, max=47470), "INFO formula-ok") and any_of(form("lim('Q1', 'vgs_max')", max=20, min=20), "INFO formula-ok")
         and any_of(form("lim('Q1', 'vgs_max')", max=19.99), "VIOLATION") and any_of(c8(formulas=["R1"]), "UNCHECKABLE", "needs 'expr'") and refused("log(R1 - R1)") and refused("(0 - R1) ** 0.5")),
        ("graph design: a line that must be high needs a pull-up that reaches 2 V, and the boot ROM may pull it down",
         any_of(c8(nets={"DE": {"reset": "high"}}), "VIOLATION reset-state", "0.00 to 0.00") and any_of(c8(nets={"DE": {"reset": "high"}}, rewire=up), "INFO reset-state-ok", "3.20 to 3.40")
         and any_of(c8(nets={"DE": {"reset": {"level": "high", "boot": "pull-down"}}}, rewire=up, change={"R5": "100k"}), "VIOLATION reset-state") and any_of(c8(nets={"DE": {"reset": {"level": "high", "boots": "low"}}}), "UNCHECKABLE reset-state")),
        ("graph design: a regulator is judged by its block, a chip with two supplies is only counted, one chip on a bus has no conflict",
         not any("U5" in t for t in c8(blocks_extra=[{"name": "reg", "type": "linear", "ic": "U5", "in": "V5", "out": "SENS"}]) if "supply" in t) and any("U2" in t for t in c8(nodes={"U2": {"limits": {"vin_min": 4.5}}}, rewire={"V5": nets["V5"] + " U2.7:VIO:power_in"}) if "supply-not-judged" in t)
         and not any_of(c8(nodes={"U2": {"limits": {"vin_min": 4.5}}}, rewire={"V5": nets["V5"] + " U2.7:VIO:power_in"}), "VIOLATION supply-range") and not any_of(c8(change={"U4": None}), "i2c-address")),
        ("graph design: parallel resistors, capacitors, coils, nets, limits, and Zener diodes can be used (1 / (2 pi sqrt(33u x 100n)) = 87.6 kHz)",
         near(sum(span("par(R7, R5)")) / 2, 5000, 0.001) and near(sorted(span("1 / (2 * 3.14159265 * sqrt(L1 * C1))"))[0], 87612 / (1.2 * 1.1) ** 0.5, 0.001) and span('v("V24") - v("GND")') == (18, 30) and span('lim("Q1", "vgs_max")') == (20, 20) and near(span("D2")[1], 12.6)),
        ("graph design: a tolerance comes from the value, the limits, or the board", near(span("R4")[1], 68680) and near(span("R1", r_tol=0.05)[1], 49350) and near(span("R1", nodes={"R1": {"limits": {"tol": 0.001}}})[1], 47047)),
        ("graph design: code, unknown names, huge powers, pure numbers, and division by zero are refused", all(refused(x) for x in ("__import__('os')", "R1.real", "R1 ** 99", "2 ** R1", "1 + 2", "R1 / (R5 - R5 * 1) * 0 + 1 / 0", "open('x')", "R1 if 1 else 2", "J1 + 1", 'v("G")', 'lim("Q1", "nothing")', "max()", "R1, R2", "R1 +", "2 ** -R1", "R1 ** (~1)", "R1 ** (+(1/0))", "R1 ** (+exp(1000))", "exp(R1)", "R1 @ R5", "[R1]", "lambda: R1", "R1 < 2", "(" * 400 + "R1" + ")" * 400))),
        ("graph design: a formula without limits, source, or known fields is named", any_of(c8(formulas=[{"name": "a", "expr": "R1"}]), "UNCHECKABLE formula a:", "needs 'min'") and any_of(c8(formulas=[{"expr": "R1", "max": 1e6}]), "MISSING formula-source formula 1:")
         and any_of(c8(formulas=[{"expr": "R1", "maxi": 1, "max": 1e9}]), "UNCHECKABLE", "maxi") and any_of(c8(), "REVIEW no-formulas") and not any_of(form("R1"), "no-formulas") and any_of(c8(formulas={"a": 1}), "UNCHECKABLE", "must be a list")),
        ("graph design: a 5 V transceiver on 3.3 V is a violation, a 3.3 V one is not, and chips without limits are counted",
         any_of(c8(nodes={"U2": {"limits": {"vin_min": 4.5, "vin_max": 5.5}}}), "VIOLATION supply-range", "U2", "falls to 3.2 V") and any_of(c8(nodes={"U2": {"limits": {"vin_min": 1.8, "vin_max": 3.3}}}), "VIOLATION supply-range", "reaches 3.4 V")
         and not any_of(c8(nodes={"U2": {"limits": {"vin_min": 3.0, "vin_max": 3.6}}}), "supply-range") and any_of(c8(), "REVIEW supply-not-judged", "U2")),
        ("graph design: an address pin moved to ground gives two chips one address (0x48)", not any_of(c8(nodes=addr), "VIOLATION") and any_of(c8(nodes=addr, rewire=a0), "VIOLATION i2c-address", "U3 and U4", "0x48")
         and any_of(c8(nodes={"U3": {"i2c_addr": "0x48"}, "U4": {"i2c_addr": 72}}), "VIOLATION i2c-address") and any_of(c8(nodes={"U3": addr["U3"]}), "REVIEW i2c-address-unknown", "U4")
         and any_of(c8(nodes={**addr, "U3": {"i2c_addr": {"base": "0x48", "pins": {"A7": 1}}}}), "UNCHECKABLE i2c-address", "no pin A7")),
        ("graph design: an address pin behind a resistor counts, one on a signal is refused", not any_of(c8(nodes=addr, rewire={"V3": nets["V3"].replace("U3.5:A0", "R8.2"), "AD": "U3.5:A0 R8.1", "ADC": "U1.5:PA2:bidirectional R6.2 R7.1", "X": "C1.1"}), "i2c-address") and any_of(c8(nodes=addr, rewire={"V3": nets["V3"].replace(" U3.5:A0", ""), "DE": nets["DE"] + " U3.5:A0"}), "UNCHECKABLE i2c-address", "A0")),
        ("graph design: a line that must be low in reset is held by 10k to ground, not by 10k to the supply, and not by nothing",
         any_of(c8(nets={"DE": {"reset": "low"}}), "INFO reset-state-ok", "0.00") and any_of(c8(nets={"DE": {"reset": "low"}}, rewire={"GND": nets["GND"].replace(" R5.2", ""), "V3": nets["V3"] + " R5.2"}), "VIOLATION reset-state", "3.40 V")
         and any_of(c8(nets={"DE": {"reset": "low"}}, change={"R5": None}), "VIOLATION reset-state", "no resistor") and any_of(c8(nets={"DE": {"reset": {"level": "low", "by": "pull-down in U2"}}}, change={"R5": None}), "REVIEW reset-state", "pull-down in U2")),
        ("graph design: a series resistor to a signal with a range of 0 to 3.4 V is no pull", any_of(c8(nets={"DE": {"reset": "low"}, "X": [0, 3.4]}, rewire={"DE": nets["DE"] + " R8.1", "ADC": "U1.5:PA2:bidirectional R6.2 R7.1"}), "INFO reset-state-ok", "0.00 to 0.00")),
        ("graph design: an internal pull-up of 25k against 10k to ground leaves 0.97 V, which is not low; 2.2k leaves 0.28 V; a driven pin cannot be held",
         any_of(c8(nets={"DE": {"reset": {"level": "low", "boot": "pull-up"}}}), "VIOLATION reset-state", "0.97 V") and any_of(c8(nets={"DE": {"reset": {"level": "low", "boot": "pull-up"}}}, change={"R5": "2.2k"}), "INFO reset-state-ok", "0.2")
         and any_of(c8(nets={"DE": {"reset": {"level": "low", "boot": "high"}}}), "VIOLATION reset-state", "drives it high") and any_of(c8(nets={"DE": {"reset": "off"}}), "UNCHECKABLE reset-state")),
        ("graph design: a declared reset level takes the pin off the boot list", any_of(whole(), "sch-boot-pins", "PA1") and not any_of(whole(nets={"DE": {"reset": "low"}}), "sch-boot-pins")),
        ("graph design: a typed current limit beside an ILIM resistor is an open point, until a formula or i_max_from_r uses it",
         any_of(c8(), "MISSING limit-resistor", "R4 (68k 1%)") and not any_of(form(limit, min=300), "limit-resistor") and not any_of(c8(nodes={"U5": {"limits": {"i_max_from_r": {"ref": "R4", "amp_ohm": 23000}}}}), "limit-resistor")),
        ("graph design: a divider that lifts a port pin to 5.25 V on a 3.4 V chip is a violation, 2.7 V is not", any_of(c8(change={"R6": "47k"}), "VIOLATION pin-above-supply", "U1.5 (PA2)", "5.25 V") and not any_of(c8(), "pin-above-supply") and not any_of(c8(change={"R6": "47k"}, nodes={"U1": {"pin_specs": {"PA2": {"role": "analog_in"}}}}), "pin-above-supply")),
        ("graph design: the input FET needs a gate limit; its Zener diode holds 12 V, and without it the gate sees 30 V",
         any_of(c8(nodes={"Q1": {"limits": {"i_max_a": 50, "r_mohm": 17}}}), "MISSING gate-limit", "Q1") and not any_of(whole(), "sch-gate-drive") and not any_of(whole(), "VIOLATION gate-drive") and any_of(whole(change={"D2": None}), "VIOLATION gate-drive", "30.00 V", "limit 20 V")
         and any_of(whole(change={"D2": "BZT52C24"}), "VIOLATION gate-drive", "25.20 V") and any_of(whole(change={"D2": "SS14"}), "REVIEW gate-drive", "must clamp")),
        ("graph design: a draft leaves blanks for supplies, addresses, reset levels, and the resistor that sets a limit",
         (lambda g: run("board_graph.py", "draft", str(g.netlist_path), "--out", str(d / "dd.json"))[0] == 0 and (lambda s: s["nodes"]["U2"]["limits"] == {"vin_min": None, "vin_max": None} and {r for r, n in s["nodes"].items() if "i2c_addr" in n} == {"U3", "U4"}
          and [n for n, v in s["nets"].items() if "reset" in v] == ["DE"] and s["formulas"][0]["expr"] == "R4")(json.loads((d / "dd.json").read_text(encoding="utf-8"))))(board(rewire={"SDB": "U1.6:PB0 J2.5", "SDC": "U1.7:PB1 J2.6"}))),
        ("graph design: a formula of 120 operations over 4096 corners takes no more than a few seconds",
         (lambda t0, f: near(f.span()[1], 1.01 * 4000 * 122, 0.001) and time.monotonic() - t0 < 20)(time.monotonic(), design.Formula("+".join(f"R{k}" for k in range(20, 32)) + "+R20" * 110, board(change={f"R{k}": "4k" for k in range(20, 32)}, rewire={"Z": " ".join(f"R{k}.1" for k in range(20, 32))})))),
        ("graph design: limits that are no numbers are refused, a limit of zero is not missed by rounding", any_of(c8(formulas=[{"expr": "R1", "max": float("nan")}]), "UNCHECKABLE", "finite") and any_of(form("R1 - R1", max=0), "INFO formula-ok") and any_of(form("0.1 + 0.2 - 0.3 + 0 * R1", max=0), "INFO formula-ok") and any_of(form("C1 * 1e-5", max=0), "VIOLATION formula") and any_of(form("R1 / 1e9", max=0), "VIOLATION formula")),
        ("graph design: on a 1.8 V controller 1.71 V is high, on a 5 V one 2.66 V is not, and 0.75 V is not low at 1.8 V",
         any_of(c8(nets={"V3": [1.71, 1.89], "DE": {"reset": "high"}}, rewire=up), "INFO reset-state-ok") and any_of(c8(nets={"V3": [4.9, 5.1], "DE": {"reset": {"level": "high", "boot": "pull-down"}}}, rewire=up, change={"R5": "22k"}), "VIOLATION reset-state", "70 % of 5.1 V")
         and any_of(c8(nets={"V3": [1.8, 1.8], "DE": {"reset": {"level": "low", "boot": "pull-up"}}}, change={"R5": "18k"}), "VIOLATION reset-state", "30 % of 1.8 V")),
        ("graph design: a ROM that drives the wanted level does not help while the controller is still in reset", any_of(c8(nets={"DE": {"reset": {"level": "low", "boot": "low"}}}, change={"R5": None}), "VIOLATION reset-state", "no resistor") and any_of(c8(nets={"DE": {"reset": {"level": "low", "boot": "low"}}}, rewire=up), "VIOLATION reset-state", "its resistors put it at")),
        ("graph design: a 0 ohm link holds a line, and a series resistor to the gate is followed (5 V and 25k against 100 + 6.8k: 1.07 V)",
         any_of(c8(nets={"DE": {"reset": "low"}}, change={"R5": "0R"}), "INFO reset-state-ok", "0.00") and any_of(c8(nets=gate_line, rewire=behind, change=gate_parts), "VIOLATION reset-state", "1.07") and any_of(c8(nets={"DE": {"reset": "low"}}, rewire=behind, change=gate_parts), "INFO reset-state-ok", "0.00")),
        ("graph design: a level given at the gate also settles the port pin behind the series resistor, and only on its own sheet",
         "PA1" not in " ".join(x for x in whole(nets={"GT": {"reset": "low"}}, rewire=behind, change=gate_parts) if "boot-pins" in x) and any_of(whole(nets={}, rewire=behind, change=gate_parts), "sch-boot-pins", "PA1")
         and any_of(whole(nets={"/a/EN": {"reset": "low"}}, rewire={"DE": "R5.1", "/a/EN": "U1.4:PA1:bidirectional U2.2:DE:input", "/b/EN": "U1.6:PB0:bidirectional U2.3:STB:input"}), "sch-reset-level", "STB") and not any_of(whole(nets={"/a/EN": {"reset": "low"}}, rewire={"DE": "R5.1", "/a/EN": "U1.4:PA1:bidirectional U2.2:STB:input"}), "sch-reset-level")),
        ("graph design: a reversed Zener diode holds the gate at 0.7 V, and a gate straight on ground sees the whole supply",
         any_of(whole(rewire={"V24": nets["V24"].replace("D2.1:K", "D2.2:A"), "G": nets["G"].replace("D2.2:A", "D2.1:K")}), "VIOLATION gate-clamp-reversed", "D2") and any_of(whole(change={"D2": None}, rewire={"G": "R1.1", "GND": nets["GND"] + " Q1.1:G"}), "VIOLATION gate-drive", "gate on ground", "30 V")
         and any_of(whole(nodes={"D2": {"limits": {"tol": 0.7}}}), "VIOLATION gate-drive", "20.40 V")),
        ("graph design: a second supply does not raise the limit of a port pin, a direct wire to 5 V counts, and -1 V does too",
         any_of(c8(change={"R6": "47k"}, rewire=two_rails), "VIOLATION pin-above-supply", "3.4 V supply") and any_of(c8(rewire={"V5": nets["V5"] + " U1.6:PB0"}), "VIOLATION pin-above-supply", "U1.6 (PB0)", "5.20 V") and any_of(c8(nets={"NEG": [-1, 0]}, rewire={"NEG": "U4.5:AIN0 J2.7"}), "VIOLATION pin-above-supply", "below ground")
         and all(any_of(c8(rewire={"V5": nets["V5"] + f" U4.5:{fn}"}), "VIOLATION pin-above-supply") for fn in ("AIN0", "ADC1_IN0", "AN0", "CH0"))),
        ("graph design: names of rails that are not on the board do not stop an address map, AGND is ground, misspelt fields are refused",
         any_of(c8(nodes={"U3": {"i2c_addr": "0x48"}, "U4": {"i2c_addr": {"pin": "ADDR", "map": {"VDD": "0x49", "AGND": "0x48"}}}}), "VIOLATION i2c-address", "0x48") and any_of(c8(nodes={"U3": {"i2c_addr": {"base": "0x48", "pin": {"A0": 1}}}}), "UNCHECKABLE i2c-address")
         and any_of(c8(nodes={"U3": {"i2c_addr": {"base": "0x48", "pins": {"A0": "0x01"}}}, "U4": {"i2c_addr": "0x49"}}), "VIOLATION i2c-address", "0x49") and any_of(c8(nodes={"U3": {"i2c_addr": {"base": "0x48", "pins": {"AD0": 1}}}, "U4": {"i2c_addr": "0x49"}}, rewire={"V3": nets["V3"].replace("U3.5:A0", "U3.5:AD0/SDO")}), "VIOLATION i2c-address", "0x49")),
        ("graph design: limits of a chip whose supply pin is not seen, or only one of two limits, stay open",
         any_of(c8(nodes={"U2": {"limits": {"vin_min": 4.5, "vin_max": 5.5}}}, rewire={"V3": nets["V3"].replace("U2.1:VCC:power_in", "U2.1:VCC:passive")}), "REVIEW supply-not-judged", "U2 (no power pin") and any_of(c8(nodes={"U2": {"limits": {"vin_max": 5.5}}}), "REVIEW supply-not-judged", "U2 (no vin_min)")),
        ("graph design: hot below cold is impossible, a broken formula settles no limit, and a dual FET needs its gate limit too",
         any_of(c8(nodes={"Q1": {"limits": {"i_max_a": 50, "r_mohm": 315, "rds_hot_mohm": 17, "vgs_max": 20}}}), "MISSING two-resistances") and any_of(c8(formulas=[{"expr": "R4"}]), "MISSING limit-resistor")
         and any_of(c8(nodes={"Q1": {"limits": {"i_max_a": 50}}}, rewire={"G": nets["G"].replace("Q1.1:G", "Q1.1:G1")}), "MISSING gate-limit")),
        ("graph design: a diode from a driven output to ground the wrong way round is a short, the right way round it is not",
         any_of(c8(rewire=wheel("2:A", "1:K"), change={"D7": "S310"}), "VIOLATION diode-to-ground", "D7", "V24") and not any_of(c8(rewire=wheel("1:K", "2:A"), change={"D7": "S310"}), "diode-to-ground") and not any_of(c8(rewire=wheel("2:A", "1:K", "DE"), change={"D7": "S310"}), "diode-to-ground")),
        ("graph design: a 5 V protection diode on a line that reaches 12 V is a violation, on a line of unknown voltage an open point, inside a clamp block it is judged there",
         any_of(tvs(5.0, [-7, 12]), "VIOLATION line-clamp", "D7", "12 V") and not any_of(tvs(24.0, [-7, 12]), "line-clamp") and any_of(tvs(5.0, None), "MISSING line-clamp", "v_range") and any_of(tvs(5.0, [-7, 3]), "VIOLATION line-clamp", "7 V")),
        ("graph design: an address pin tied to SDA or to another rail picks its own line of the map",
         any_of(c8(nodes={"U3": {"i2c_addr": "0x4A"}, "U4": addr["U4"]}, rewire={"GND": nets["GND"].replace(" U4.4:ADDR", ""), "SDA": nets["SDA"] + " U4.4:ADDR"}), "VIOLATION i2c-address", "0x4A") and any_of(c8(nodes={"U3": {"i2c_addr": "0x49"}, "U4": addr["U4"]}, rewire={"GND": nets["GND"].replace(" U4.4:ADDR", ""), "V3": nets["V3"] + " U4.4:ADDR"}), "VIOLATION i2c-address", "0x49")),
        ("graph design: a P-channel gate is off only near its source, and the logic levels of a receiver replace the rule of thumb",
         any_of(c8(nets={"PG": {"reset": "high"}}, rewire=p_gate("V3")), "VIOLATION reset-state", "near its source") and any_of(c8(nets={"PG": {"reset": "high"}}, rewire=p_gate("V24")), "INFO reset-state-ok", "18.00 to 30.00")
         and any_of(c8(nets={"PG": {"reset": "high"}}, rewire={**p_gate("V24"), "GND": nets["GND"] + " R5.1", "DE": "U1.4:PA1:bidirectional U2.2:DE:input", "PG": "R8.2 Q1.4:G2 R5.2"}, change={"R5": "3k"}), "VIOLATION reset-state", "13.50 to 22.50")
         and any_of(c8(nets={"DE": {"reset": {"level": "low", "boot": "pull-up"}}}, change={"R5": "9.1k"}, nodes={"U2": {"pin_specs": {"DE": {"role": "cmos_in", "logic": {"vdd": 3.3, "vil_max": 0.99, "vih_min": 2.31, "vol_max": 0.4, "voh_min": 2.9}}}}}), "INFO reset-state-ok")
         and any_of(c8(nets={"DE": {"reset": {"level": "low", "boot": "pull-up"}}}, change={"R5": "9.1k"}), "VIOLATION reset-state")),
        ("graph design: with one pin on each of two supplies the lower one counts for a port pin, and the analogue one for an analogue pin",
         any_of(c8(change={"R6": "47k"}, rewire={"V5": nets["V5"] + " U1.8:VBUS:power_in"}), "VIOLATION pin-above-supply", "3.4 V supply") and not any_of(c8(rewire={"V5": nets["V5"] + " U4.8:AVDD:power_in U4.5:AIN0"}), "pin-above-supply")),
        ("graph design: a strap pin of the chip itself, also a two-way one, does not hide its pull-down", any_of(c8(nodes={"U3": {"i2c_addr": {"base": "0x68", "pins": {"AD0": 1}}}, "U4": {"i2c_addr": "0x68"}}, rewire={"V3": nets["V3"].replace(" U3.5:A0", ""), "AD": "U3.5:AD0/SDO:bidirectional R8.1", "GND": nets["GND"] + " R8.2", "ADC": "U1.5:PA2:bidirectional R6.2 R7.1", "X": "C1.1"}), "VIOLATION i2c-address", "0x68")),
        ("graph design: an address rule of the wrong shape is refused and stops nothing else", all(any_of(c8(nodes={"U3": {"i2c_addr": x}}), "UNCHECKABLE i2c-address") and any_of(c8(nodes={"U3": {"i2c_addr": x}}), "no-formulas") for x in ({"pin": "ADDR", "map": None}, {"pin": "A0", "map": ["0x48"]}, {"base": "0x48", "pins": ["A0"]}, [1], "x"))),
        ("graph design: a reversed diode is found although its forward voltage is given; an LED and a two-way protection diode are none",
         any_of(c8(rewire=wheel("2:A", "1:K"), change={"D7": "S310"}, nodes={"D7": {"limits": {"vf_v": 0.55}}}), "VIOLATION diode-to-ground") and not any(any_of(c8(rewire=wheel("2:A", "1:K"), change={"D7": v}), "diode-to-ground") for v in ("SMBJ33CA", "LED green", "LED_0805", "red"))
         and all(any_of(c8(rewire=wheel("2:A", "1:K"), change={"D7": v}), "VIOLATION diode-to-ground") for v in ("S310 Molded", "S310 hermetically sealed", "S310 controlled avalanche", "S310 powered rail"))
         and not any_of(c8(rewire=wheel("2:A", "1:K"), change={"D7": "PESD"}, nodes={"D7": {"limits": {"vrwm": 33}}}), "diode-to-ground")),
        ("graph design: the outside FETs of a converter need their gate limit, FETs in no block are listed once",
         any_of(c8(change={"Q5": "NFET"}, rewire={"QG": "Q5.1:G J2.12", "QS": "Q5.2:S J2.13"}), "REVIEW gate-limit-unknown", "Q5") and any_of(c8(change={"Q5": "NFET"}, rewire={"QG": "Q5.1:G J2.12", "QS": "Q5.2:S J2.13"}, blocks_extra=[{"name": "bk", "type": "buck", "ic": "U5", "in": "V24", "out": "V5", "high": "Q5"}]), "MISSING gate-limit bk", "Q5")),
        ("graph design: a chip with one of two limits is counted once", "supplies judged=1 of 5" in design.check_c8_design(board(nodes={"U2": {"limits": {"vin_min": 2.7}}})).coverage),
        ("graph design: a gate on a declared second ground sees the whole supply too", any_of(whole(change={"D2": None, "R1": None}, rewire={"RET": "Q1.1:G J2.14"}, grounds=["RET"]), "VIOLATION gate-drive", "gate on ground")),
        ("graph design: Zener voltages are read from common part numbers", [design.zener_volts(bg.ComponentNode(ref="D1", value=v, footprint="", sheet="", about="")) for v in ("BZT52C12", "BZT52C5V1", "BZX84C15", "MMSZ5", "SS34", "1N4148W", "BZT52C6 2%", "BZT52C12 5%", "BZT52C5V1 5%", "BZT52-C12 0.35W")] == [12.0, 5.1, 15.0, 5.0, None, None, 6.0, 12.0, 5.1, 12.0]),
        ("graph design: a FET in a series block may name its resistance either way, and the larger one heats it",
         (lambda g: g.nodes["Q1"].limits["r_mohm"] == 315 and any("two-resistances" in f.rule and "17" in f.text for f in design.check_c8_design(g).findings))(board(nodes={"Q1": {"limits": {"i_max_a": 50, "r_mohm": 17, "rds_hot_mohm": 315, "vgs_max": 20}}}))
         and not any_of(c8(nodes={"Q1": {"limits": {"i_max_a": 50, "rds_hot_mohm": 315, "vgs_max": 20}}}), "two-resistances")
         and board(nodes={"Q1": {"limits": {"i_max_a": 50, "rds_hot_mohm": 315, "vgs_max": 20}}}).nodes["Q1"].limits["r_mohm"] == 315
         and (lambda g: g.nodes["Q1"].limits["r_mohm"] == 1.2 and not any("two-resistances" in f.rule for f in design.check_c8_design(g).findings))(board(nodes={"Q1": {"limits": {"i_max_a": 50, "r_mohm": 1.2, "rds_hot_mohm": 2.8, "vgs_max": 20}}}))),
    ]


def test_graph_converter_bridge(d: Path) -> list[tuple[str, bool]]:
    """Four-switch buck-boost, loads that need a freewheel path, double references, and a regulator on the wrong rail."""
    import bg_buckboost as bb
    import bg_checks as checks
    import bg_design as design
    import bg_postlayout as post
    import board_graph as bg
    import pcb_audit as pa
    from netlist_rules import ohms, part_kind

    fet = {"vds_max": 60, "rds_hot_mohm": 5.3, "t_on_ns": 20, "t_off_ns": 20, "qg_nc": 24, "tj_max": 175, "rth_ja": 40, "vsd_v": 0.8}
    chip = {"vin_min": 4.5, "vin_max": 80, "ilim_min": 20, "fsw_khz": 200, "tj_max": 125, "rth_ja": 29, "iq_ma": 1, "t_ss_ms": 20}
    inside = {**chip, "iout_max": 12, "vsw_max": 25, "rds_hs_mohm": 5, "rds_ls_mohm": 5, "rds_is_hot": True}
    parts = {"J1": "IN", "J2": "OUT", "U1": "CTRL", "L1": "10uH", "C1": "100uF 50V", "C2": "100uF 50V", **{f"Q{k}": "NFET" for k in range(1, 7)}}
    nets = {"VIN": "J1.1 C1.1 Q1.5:D Q2.5:D U1.1:VIN:power_in", "PH1": "Q1.1:S Q2.1:S Q3.5:D L1.1 U1.2:PHASE1", "PH2": "Q4.1:S Q5.1:S Q6.5:D L1.2 U1.3:PHASE2", "VOUT": "J2.1 C2.1 Q4.5:D Q5.5:D",
            "GND": "J1.2 J2.2 C1.2 C2.2 L1.3 Q3.1:S Q6.1:S U1.4:GND:power_in", **{f"G{k}": f"Q{k}.4:G U1.{10 + k}:G{k}" for k in range(1, 7)}}
    bare = {k: re.sub(r"Q\d\.\S+", "", v) + (" U1.5:VOUT:power_out" if k == "VOUT" else "") for k, v in nets.items() if k[0] != "G" or k == "GND"}
    count = [0]

    def graph(wires: dict | None = None, values: dict | None = None, blocks: list[dict] | None = None, limits: dict | None = None, volts: dict | None = None, amps: float = 10.0, base: dict | None = None, **conv):
        n, p = {**(base or nets), **(wires or {})}, {**parts, **(values or {})}
        used = {t.split(".")[0] for pins in n.values() for t in pins.split()}
        text = "<export><components>" + "".join(f'<comp ref="{r}"><value>{v}</value><footprint>F</footprint></comp>' for r, v in p.items() if r in used) + "</components><nets>"
        for name, pins in n.items():
            rows = [(t.split(":") + ["", ""])[:3] for t in pins.split()]
            text += f'<net name="{name}">' + "".join(f'<node ref="{a.split(".")[0]}" pin="{a.split(".")[1]}" pinfunction="{fn}" pintype="{ty or "passive"}"/>' for a, fn, ty in rows) + "</net>"
        count[0] += 1
        x = d / f"b{count[0]}.xml"
        x.write_text(text + "</nets></export>", encoding="utf-8")
        lim = {"U1": chip, "L1": {"isat_a": 30, "irms_a": 20, "dcr_mohm": 2}, "C2": {"c_eff_uf": 60, "esr_mohm": 3}, **{f"Q{k}": fet for k in range(1, 7)}}
        for r, extra in (limits or {}).items():
            lim[r] = {**lim.get(r, {}), **extra}
        spec = {"schema_version": 1, "ambient_c": [0, 50], "copper_oz": [1, 1], "supplies": {"VIN": {"connector": "J1", "i_max_a": 30}},
                "nets": {k: {"v_range": v} for k, v in {"VIN": [11, 14.6], "VOUT": [12, 12], **(volts or {})}.items()}, "nodes": {r: {"source": "DS", "limits": v} for r, v in lim.items() if r in used},
                "blocks": blocks if blocks is not None else [{"name": "bb", "type": "buck_boost", "ic": "U1", "in": "VIN", "out": "VOUT", "overshoot_v": 5, **conv}, {"name": "l", "type": "load", "in": "VOUT", "parts": ["J2"], "current_a": amps, "source": "x"}]}
        return bg.BoardGraph(x, spec=spec)

    def found(*a, **k) -> list[str]:
        g = graph(*a, **k)
        return [f"{f.level} {f.rule} {f.text}" for c in (bg.check_c1_integrity, bg.check_c3_kcl_solver, bg.check_c4_stress, lambda x: bg.check_c5_dynamics_spice(x, allow_no_spice=True), bg.check_c6_electro_thermal, bg.check_c7_pcb_and_fmea, bg.check_c8_design) for f in c(g).findings]

    def refused(**k) -> bool:
        try:
            graph(**k)
        except bg.Uncheckable:
            return True
        return False

    has = lambda got, *words: any(all(w in t for w in words) for t in got)
    near = lambda a, b, tol=0.02: abs(a - b) <= tol * abs(b)
    clean, g0 = found(), graph()
    leg = bb.buck_boost_legs(g0, g0.blocks[0])
    lossless = {**{f"Q{k}": {"qg_nc": 1e-6} for k in range(1, 7)}, "L1": {"dcr_mohm": 1e-6}, "U1": {"iq_ma": 1e-6}}
    gp = graph(limits=lossless, t_dead_ns=1e-9)
    buck, both = bb.buck_boost_point(gp, gp.blocks[0], 10.0, 14.6, 12.0), bb.buck_boost_point(gp, gp.blocks[0], 10.0, 11.0, 12.0, None, True)
    boost = bb.buck_boost_point(gp, gp.blocks[0], 10.0, 11.0, 12.0)
    g48 = graph(limits={**lossless, **{f"Q{k}": {"qg_nc": 1e-6, "qrr_nc": 50, "coss_pf": 500} for k in range(1, 7)}}, t_dead_ns=1e-9)
    hard = bb.buck_boost_point(g48, g48.blocks[0], 10.0, 48.0, 12.0)["parts"]
    hard0 = bb.buck_boost_point(gp, gp.blocks[0], 10.0, 48.0, 12.0)["parts"]
    gc = graph(base=bare, limits={"U1": inside})
    net_of = lambda **w: {**nets, **w}
    shunted = net_of(VOUT="C2.1 Q4.5:D Q5.5:D RSENSE_1.1", OUT2="RSENSE_1.2 J2.1 C3.1 R1.1", FB="R1.2 R2.1 U1.20:FB", GND=nets["GND"] + " C3.2 R2.2")

    def coil_wire(extra: str) -> dict:
        return net_of(PH2="Q4.1:S Q5.1:S Q6.5:D R9.2 U1.3:PHASE2", MIDL=f"L1.2 R9.1 {extra}".strip())

    jobs_g = graph()
    checks_sol = bg.check_c3_kcl_solver(jobs_g)
    jobs = post._copper_jobs(jobs_g, jobs_g.blocks, lambda *a: None)
    by_net = {(n, src[0].split(".")[0]): (len(src), sum(a for _, a in use)) for _, n, src, use, _ in jobs}

    # Loads that a switch turns off
    def pump(extra: str = "", part: str = "", value: str = "", switch: dict | None = None, load: dict | None = None, sw_ref: str = "Q1", more: dict | None = None, limits: dict | None = None, extra_blocks: list | None = None) -> list[str]:
        wires = {"VB": f"J1.1 {sw_ref}.5:D", "VPUMP": f"{sw_ref}.1:S J2.1 C1.1 {extra}", "GND": "J1.2 J2.2 C1.2 " + part, "G1": f"{sw_ref}.4:G J1.3", **(more or {})}
        g = graph(base=wires, values={"D1": value, "D2": value, "R1": "10m", "U7": "SMART", "RV1": "MOV", "F1": "5A"}, volts={"VB": [11, 14], "VPUMP": [11, 14]}, limits=limits,
                  blocks=[{"name": "sw", "type": "switch", "part": sw_ref, "in": "VB", "out": "VPUMP", **(switch or {})}, {"name": "load", "type": "load", "in": "VPUMP", "parts": ["J2"], "current_a": 3, "peak_a": 5, "source": "x", **(load or {})}, *(extra_blocks or [])])
        got: list[str] = []
        design.check_inductive_loads(g, lambda lv, sc, rule, text: got.append(f"{lv} {rule} {text}"))
        return got

    yes = {"load": {"inductive": True}}
    schottky = dict(extra="D1.1:K", part="D1.2:A", value="SS54")

    chain = lambda a, b, c, e, value="1N4007": pump(extra=f"D1.1:{a}", part=f"D2.2:{e}", value=value, more={"MIDD": f"D1.2:{b} D2.1:{c}"}, **yes)
    fused = {"FAR": "F1.2 J2.5", "VPUMP": "Q1.1:S F1.1 D1.1:K C1.1", "GND": "J1.2 J2.2 C1.2 D1.2:A"}
    fuse_yes = {"value": "SS54", "load": {"in": "FAR", "inductive": True}, "extra_blocks": [{"name": "fuse", "type": "series", "part": "F1", "in": "VPUMP", "out": "FAR"}]}

    def low_side(wires: dict, value: str = "SS54", second: str = "SS54", blocks: list | None = None, zener: str = "BZX84C33", varistor: str = "MOV", **switch) -> list[str]:
        g = graph(base={"VB": "J1.1 J2.1 " + wires.get("VB", ""), "DR": "J2.2 Q1.5:D " + wires.get("DR", ""), "GND": "J1.2 Q1.1:S " + wires.get("GND", ""), "G1": "Q1.4:G J1.3", **({"M": wires["M"]} if "M" in wires else {})}, values={"D1": value, "D2": second, "TVS1": "SMAJ24A", "ZD1": zener, "RV1": varistor}, volts={"VB": [11, 14]},
                  blocks=blocks or [{"name": "valve", "type": "switch", "low_side": True, "part": "Q1", "in": "VB", "current_a": 1, "source": "x", **switch}])
        got: list[str] = []
        design.check_inductive_loads(g, lambda lv, sc, rule, text: got.append(f"{lv} {rule}"))
        return got

    def drafted(base: dict | None = None) -> tuple:
        g = graph(base=base)
        c, o, e = run("board_graph.py", "draft", str(g.netlist_path), "--out", str(d / "drafted.json"), "--force")
        spec = json.loads((d / "drafted.json").read_text(encoding="utf-8")) if c == 0 else {"blocks": []}
        b = next((b for b in spec["blocks"] if b.get("ic") == "U1"), {})
        return b.get("type"), b.get("in"), b.get("out"), "qg_nc" in spec["nodes"].get("Q3", {}).get("limits", {})

    def at_drain(wires: dict) -> list[str]:
        return low_side(wires, blocks=[{"name": "s", "type": "switch", "low_side": True, "part": "Q1", "in": "VB"}, {"name": "valve", "type": "load", "in": "DR", "inductive": True, "current_a": 1, "source": "x"}])

    # Two footprints with one reference
    def same_ref(ref: str, pads: list[tuple[str, str]], schematic: dict[str, str]) -> list[str]:
        g = graph(base={**schematic, "VIN": "J1.1", "GND": "J1.2"}, values={ref: "X"}, blocks=[{"name": "o", "type": "other"}])
        made = [pa.Footprint(ref, "", "F.Cu", 0, 0, 0.0, pads=[pa.Pad(ref, "1", 0, 0, 1, 1, 0.0, {"F.Cu"}, a, "smd"), pa.Pad(ref, "2", 1, 0, 1, 1, 0.0, {"F.Cu"}, z, "smd")]) for a, z in pads]
        got: list[str] = []
        post._check_board_matches_netlist(g, pa.Board(["F.Cu", "B.Cu"], {}, {ref: made[-1]}, [], [], [], [], duplicate_refs=[ref], twins={ref: made[:-1]}), lambda lv, sc, rule, text: got.append(f"{lv} {rule} {text}"))
        return got

    drawn = {"A": "U3.1", "B": "U3.2"}

    def parity(name: str, ref: str, *pads: tuple[str, str]) -> tuple[int, str]:
        pcb = d / f"{name}.kicad_pcb"
        foot = lambda a, z: f'(footprint "X:F" (layer "F.Cu") (at 0 0) (property "Reference" "{ref}" (at 0 0)) (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "{a}")) (pad "2" smd rect (at 2 0) (size 1 1) (layers "F.Cu") (net "{z}")))'
        other = '(footprint "X:F" (layer "F.Cu") (at 9 0) (property "Reference" "J9" (at 0 0)) (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "A")))'
        pcb.write_text('(kicad_pcb (version 20241229) (generator "pcbnew") (general (thickness 1.6)) (layers (0 "F.Cu" signal) (2 "B.Cu" signal)) (gr_rect (start -5 -5) (end 20 20) (layer "Edge.Cuts"))\n' + "\n".join([foot(*p) for p in pads] + [other]) + "\n)", encoding="utf-8")
        x = d / f"{name}.xml"
        x.write_text(f'<export><components><comp ref="{ref}"><value>X</value></comp><comp ref="J9"><value>X</value></comp></components><nets><net name="A"><node ref="{ref}" pin="1"/><node ref="J9" pin="1"/></net><net name="B"><node ref="{ref}" pin="2"/></net></nets></export>', encoding="utf-8")
        c, o, e = run("pcb_audit.py", "parity", str(pcb), str(x))
        return c, o + e

    ldo = lambda net, span: found(base={"VIN": "J1.1", "+5V": "J1.3", "WRONG": "J1.4", net: {"VIN": "J1.1", "+5V": "J1.3", "WRONG": "J1.4"}[net] + " U1.3:VI:power_in", "+3V3": "U1.2:VO:power_out J2.1", "GND": "J1.2 J2.2 U1.1:GND:power_in"}, volts={"+5V": [4.9, 5.1], "+3V3": [3.2, 3.4], "WRONG": span},
                                  limits={"U1": {"vin_max": 6, "vin_min": 1.8, "vdo_v": 0.3, "iout_max": 0.2}}, blocks=[{"name": "ldo", "type": "linear", "ic": "U1", "in": "+5V", "out": "+3V3"}, {"name": "l", "type": "load", "in": "+3V3", "parts": ["J2"], "current_a": 0.05, "source": "x"}])
    c1 = lambda g: [f"{f.level} {f.rule} {f.text}" for f in bg.check_c1_integrity(g).findings]
    high_side = lambda net: c1(graph(base={"VB": "J1.1" + (" U1.1:VCC:power_in" if net == "VB" else ""), "VB24": "J1.3" + (" U1.1:VCC:power_in" if net == "VB24" else ""), "CTL": "J1.4 U1.2:IN:input", "OUT1": "U1.3:OUT:power_out J2.1", "GND": "J1.2 J2.2 U1.4:GND:power_in"},
                                     volts={"VB": [11, 14], "VB24": [22, 26], "CTL": [0, 3.3]}, limits={"U1": {"vin_max": 18}}, blocks=[{"name": "s", "type": "switch", "part": "U1", "in": "VB", "out": "OUT1"}]))
    second_pin = lambda top: c1(graph(base={"+5V": "J1.1 U1.1:PVIN:power_in", "AUX": "J1.3 U1.2:VIN:power_in", "OUT1": "U1.3:VOUT:power_out J2.1", "GND": "J1.2 J2.2 U1.4:GND:power_in"}, volts={"+5V": [4.9, 5.1], "AUX": [top, top]}, limits={"U1": {"vin_max": 6}}, blocks=[{"name": "r", "type": "linear", "ic": "U1", "in": "+5V", "out": "OUT1"}]))
    negative = lambda: c1(graph(base={"-12V": "J1.1 R1.1", "-12F": "R1.2 U1.1:VI:power_in", "-5V": "U1.3:VO:power_out J2.1", "GND": "J1.2 J2.2 U1.4:GND:power_in"}, values={"R1": "1"}, volts={"-12V": [-13, -11], "-12F": [-13, -11]}, limits={"U1": {"vin_max": 30}}, blocks=[{"name": "n", "type": "linear", "ic": "U1", "in": "-12V", "out": "-5V"}]))
    shunt2 = net_of(VOUT="C2.1 Q4.5:D Q5.5:D R7.1 R8.1", OUT2="R7.2 R8.2 J2.1 C3.1", GND=nets["GND"] + " C3.2")
    gk = graph(wires=shunt2, values={"R7": "10m", "R8": "10m", "C3": "100uF 25V"}, limits={"C3": {"c_eff_uf": 60, "esr_mohm": 3}})
    from bg_physics import _output_capacitance_f
    step = graph(volts={"VIN": [44, 48]}, limits={**{f"Q{k}": {"vds_max": 80} for k in (1, 2, 3)}, **{f"Q{k}": {"vds_max": 30} for k in (4, 5, 6)}}, critical_loops=[{"name": "in", "pins": ["C1.1", "Q1.5", "Q3.1", "C1.2"], "di_dt_a_ns": 1}, {"name": "out", "pins": ["C2.1", "Q4.5", "Q6.1", "C2.2"], "di_dt_a_ns": 20}])

    def spikes() -> list[str]:
        spots = {"C1": (0, 0), "Q1": (4, 0), "Q3": (4, 4), "C2": (20, 0), "Q4": (24, 0), "Q6": (24, 4)}
        made = {r: pa.Footprint(r, "", "F.Cu", x, y, 0.0, pads=[pa.Pad(r, p.pin, x + int(p.pin) / 10, y, 1, 1, 0.0, {"F.Cu"}, p.net, "smd") for p in step.nodes[r].pins.values()]) for r, (x, y) in spots.items()}
        got: list[str] = []
        real, pa._load_checked = pa._load_checked, lambda *a, **k: pa.Board(["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"], {}, made, [], [], [], [])
        try:
            post._run_pcb_back_annotation(step, "x", "bb", lambda lv, sc, rule, text: got.append(f"{lv} {rule} {text}"))
        finally:
            pa._load_checked = real
        return got

    def parallel_spice() -> bool:
        from bg_physics import find_libngspice, run_spice_real
        if not find_libngspice():
            return True
        rail = lambda v: run_spice_real(f"v1 a 0 {v}\nr1 a b 1k\nr2 b 0 1k\n.op", ["v(b)"])["v(b)"][0]
        with ThreadPoolExecutor(4) as pool:
            return all(near(got, v / 2, 1e-6) for v, got in zip(range(2, 42), pool.map(rail, range(2, 42))))

    return [
        ("buck-boost: the four places are found by wiring, parallel transistors and a grounded coil shield included",
         leg and (leg["coil"], leg["sw_in"], leg["sw_out"]) == ("L1", "PH1", "PH2") and [leg[p] for p in bb.PLACES] == [["Q1", "Q2"], ["Q3"], ["Q4", "Q5"], ["Q6"]] and not leg["odd"]),
        ("buck-boost: a sound converter has no violation and its energy balance closes", not has(clean, "VIOLATION") and not has(clean, "UNCHECKABLE") and has(clean, "energy-balance")),
        ("buck-boost: 14.6 V to 12 V at 10 A, heat of each transistor as calculated by hand (0.157 + 0.350, 0.094, 0.191 W, and nothing in the idle one)",
         near(buck["i_l"], 10.0) and near(buck["parts"]["Q1"], 0.157 + 0.350) and near(buck["parts"]["Q3"], 0.094) and near(buck["parts"]["Q4"], 0.191) and buck["parts"]["Q6"] == 0.0),
        ("buck-boost: 11 V to 12 V carries 10.91 A and its own losses in the coil, the lower output switch takes 0.053 + 0.524 W", near(boost["i_l"], 10.909 * (1 + boost["total"] / 120), 1e-3) and near(boost["parts"]["Q6"], 0.577) and near(boost["parts"]["Q1"], 0.227, 0.03) and boost["parts"]["Q3"] == 0.0),
        ("buck-boost: with both legs switching at 11 V the coil carries 12.8 A and the lower switches conduct too", near(both["i_l"], 12.834 * (1 + both["total"] / 120), 1e-3) and near(both["parts"]["Q6"], 0.809, 0.03) and near(both["parts"]["Q3"], 0.131, 0.05)),
        ("buck-boost: coil ripple, 1.571 A at 14.6 V, 0.674 A at 11 V, 1.786 A with both legs (8 uH, 170 kHz)", near(bb.ripple(14.6, 12, 8e-6, 170e3), 1.571, 1e-3) and near(bb.ripple(11, 12, 8e-6, 170e3), 0.674, 1e-3) and near(bb.ripple(11, 12, 8e-6, 170e3, True), 1.786, 1e-3)),
        ("buck-boost: reverse recovery and output capacitance of the partner heat the switch that turns on hard (48 V: 0.24 + 0.17 W each of two)",
         near(hard["Q1"] - hard0["Q1"], 50e-9 * 48 * 200e3 / 2 + 0.5 * 1500e-12 * 48 ** 2 * 200e3 / 2, 0.05) and near(hard["Q3"], hard0["Q3"], 1e-6)),
        ("buck-boost: a coil that saturates, a current limit below the peak, and a coil that gets hot are violations",
         has(found(limits={"L1": {"isat_a": 11}}), "VIOLATION inductor-sat") and has(found(limits={"U1": {"ilim_min": 11}}), "VIOLATION ilim-min") and has(found(limits={"L1": {"irms_a": 10}}), "VIOLATION inductor-rms")),
        ("buck-boost: a limit that only breaks with both legs switching is a question", has(found(limits={"L1": {"isat_a": 12.5}}), "REVIEW both-legs-current") and not has(found(limits={"L1": {"isat_a": 12.5}}), "VIOLATION inductor-sat") and not has(clean, "both-legs-current")),
        ("buck-boost: each leg is judged at its own rail", has(found(limits={"Q3": {"vds_max": 18}}), "VIOLATION vds-max Q3") and not has(found(limits={"Q6": {"vds_max": 18}}), "VIOLATION vds-max") and has(found(limits={"Q6": {"vds_max": 16}}), "VIOLATION vds-max Q6")),
        ("buck-boost: input range, heat, and ripple of the output", has(found(volts={"VIN": [11, 90]}), "VIOLATION vin-range") and has(found(limits={"Q6": {"rth_ja": 300}}), "VIOLATION over-temperature Q6") and has(found(ripple_max_mv=5), "VIOLATION buck-boost-ripple") and has(clean, "buck-boost-ripple output ripple 115.9 mV of 120 mV") and has(clean, "boost-rhp-zero")),
        ("buck-boost: a start-up that charges the output too fast is found", has(found(limits={"U1": {"t_ss_ms": 0.05}}), "VIOLATION startup-inrush")),
        ("buck-boost: a diode in place of a transistor is refused, a missing transistor and swapped rails are violations",
         has(found(wires=net_of(PH2="D1.2:A Q6.5:D L1.2 U1.3:PHASE2", VOUT="J2.1 C2.1 D1.1:K"), values={"D1": "SS54"}), "UNCHECKABLE two-switch D1") and has(found(wires=net_of(PH1="Q1.1:S Q2.1:S L1.1 U1.2:PHASE1", GND=nets["GND"].replace("Q3.1:S", ""))), "VIOLATION bridge-incomplete no transistor from PH1 to ground")
         and has(found(wires=net_of(PH1="Q1.1:S Q2.1:S Q3.5:D U1.2:PHASE1")), "VIOLATION missing-inductor")),
        ("buck-boost: a shunt in series with the coil is followed", bb.buck_boost_legs(gx := graph(wires=coil_wire(""), values={"R9": "2m"}), gx.blocks[0])["sw_out"] == "PH2" and bb.buck_boost_legs(gx := graph(wires=coil_wire(""), values={"R9": "10k"}), gx.blocks[0]) is None),
        ("buck-boost: switches inside the chip are calculated too, and need vsw_max", bb.transistors(bb.buck_boost_legs(gc, gc.blocks[0])) == [] and not has(got := found(base=bare, limits={"U1": inside}), "VIOLATION") and has(got, "U1: coupled T_J=")
         and has(found(base=bare, limits={"U1": {**inside, "vsw_max": None}}), "MISSING missing-vsw") and has(found(base=bare, limits={"U1": {**inside, "vsw_max": 18}}), "VIOLATION switch-voltage") and has(found(base=bare, limits={"U1": {**inside, "iout_max": 8}}), "VIOLATION iout-max")),
        ("buck-boost: a stated efficiency sets the loss of such a chip", near((w := bb.buck_boost_point(ge := graph(base=bare, limits={"U1": {**inside, "efficiency": 0.95}}), ge.blocks[0], 10.0, 14.6, 12.0))["total"], 120 * (1 / 0.95 - 1)) and near(w["parts"]["U1"] + w["coil_w"], w["total"], 1e-6)),
        ("buck-boost: capacitors and feedback behind the output shunt belong to the converter",
         not has(got := found(wires=shunted, values={"RSENSE_1": "2m", "R1": "140k", "R2": "10k", "C3": "470uF 25V"}, volts={"OUT2": [11.5, 12.4]}, limits={"U1": {"vref": [0.792, 0.808]}, "C3": {"esr_mohm": 10}, "RSENSE_1": {"i_max_a": 30, "r_mohm": 2, "p_max_w": 3}},
                              blocks=[{"name": "bb", "type": "buck_boost", "ic": "U1", "in": "VIN", "out": "VOUT", "overshoot_v": 5}, {"name": "s", "type": "series", "part": "RSENSE_1", "in": "VOUT", "out": "OUT2"}, {"name": "l", "type": "load", "in": "OUT2", "parts": ["J2"], "current_a": 10, "source": "x"}]), "fb-not-read") and has(got, "VIOLATION fb-divider") and not has(got, "no-output-cap")),
        ("buck-boost: the copper of both switch nodes and the output is followed from the transistors", ("PH1", "Q1") in by_net and ("PH2", "Q4") in by_net and ("VOUT", "Q4") in by_net and by_net["PH1", "Q1"][1] >= 10.9 and checks_sol is not None),
        ("buck-boost: one failed feedback resistor can raise the output without limit", has(fb := found(wires=net_of(VOUT=nets["VOUT"] + " R1.1", FB="R1.2 R2.1 U1.20:FB", GND=nets["GND"] + " R2.2"), values={"R1": "140k", "R2": "10k"}, limits={"U1": {"vref": [0.792, 0.808]}}), "fmea-boost-runaway", "v_ovp_max") and has(fb, "VIOLATION fb-divider")),

        ("buck-boost: ripple current of the capacitors, 3.85 A in at 14.6 V, 3.35 A out at 11 V (hand values with the ripple of 8 uH at 170 kHz)",
         all(has(found(limits={c: {"i_rms_max_a": lim, **more}}, amps=10), f"{lv} cap-ripple-current", f"{side}put cap RMS") == want for c, side, more, rows in (("C1", "in", {}, ((3.9, "VIOLATION", False), (3.8, "VIOLATION", True))), ("C2", "out", {"c_eff_uf": 60, "esr_mohm": 3}, ((3.1, "VIOLATION", False), (2.9, "VIOLATION", True)))) for lim, lv, want in rows)),
        ("buck-boost: a chip with 5 mOhm switches at 14.6 V: 1.25 x (0.411 + 0.089 + 0.5 conduction + 0.584 switching + 0.18 dead time + 0.0146 W)",
         near(bb.buck_boost_point(gi := graph(base=bare, limits={"U1": {**inside, "vsd_v": 0.9}}), gi.blocks[0], 10.0, 14.6, 12.0)["parts"]["U1"], 1.25 * (0.411 + 0.089 + 0.5 + 0.584 + 0.18 + 0.0146), 0.01)),
        ("buck-boost: a small coil with a large ripple heats itself and the switches more (1 uH: 10.68 A peak to peak adds 9.5 %)",
         near(bb.buck_boost_point(gr := graph(values={"L1": "1uH"}), gr.blocks[0], 10.0, 14.6, 12.0)["coil_w"], (100 + 10.685 ** 2 / 12) * 2e-3, 1e-3) and near((rp := bb.buck_boost_point(gr, gr.blocks[0], 10.0, 14.6, 12.0)["parts"])["Q3"] - 0.16, 0.0944 * 1.095, 0.02)),
        ("buck-boost: the controller heats by its gate drive, from the input or from the supply named for it (72 nC at 200 kHz)",
         near(bb.buck_boost_point(g0, g0.blocks[0], 10.0, 14.6, 12.0)["parts"]["U1"], 14.6 * (1e-3 + 72e-9 * 200e3), 1e-3) and near(bb.buck_boost_point(gs := graph(gate_supply_v=5), gs.blocks[0], 10.0, 14.6, 12.0)["parts"]["U1"], 14.6e-3 + 5 * 72e-9 * 200e3, 1e-3)),
        ("buck-boost: heat that only breaks a limit with both legs switching is a question, and that question is not asked far from V_out",
         has(hot := found(limits={"Q6": {"rth_ja": 170}}), "REVIEW both-legs-heat Q6") and not has(hot, "VIOLATION over-temperature") and not has(clean, "both-legs-heat") and not has(found(limits={"Q6": {"rth_ja": 170}}, volts={"VIN": [20, 24]}), "both-legs")),
        ("buck-boost: a load that the losses make unreachable is said, and no voltage at all is refused", has(found(limits={"L1": {"dcr_mohm": 400}}), "UNCHECKABLE", "cannot be reached") and has(found(volts={"VIN": [0, 14]}), "UNCHECKABLE")),
        ("buck-boost: a frequency of 0 and a tolerance of 100 % are refused before anything is divided by them", all(refused(**k) for k in ({"limits": {"U1": {"fsw_khz": 0}}}, {"limits": {"L1": {"tol": 1}}}, {"limits": {"U1": {"fsw_khz": [0, 200]}}})) and not refused()),
        ("buck-boost: gate drive above the gate rating", has(found(limits={"Q1": {"vgs_max": 8}}, vgs_drive_v=10), "VIOLATION vgs-overvoltage Q1") and not has(found(limits={"Q1": {"vgs_max": 20}}, vgs_drive_v=10), "vgs-overvoltage")),
        ("buck-boost: two shunts side by side do not count the capacitor behind them twice", near(_output_capacitance_f(gk, gk.blocks[0], "VOUT")[0], 120e-6) and bb.behind_shunt(gk, "VOUT") == ["VOUT", "OUT2"]),
        ("buck-boost: a transistor is judged by the current of its own share of the period, not by that of the coil", not has(up := found(volts={"VIN": [9, 10], "VOUT": [24, 24]}, limits={"Q3": {"i_max_a": 10}, "Q6": {"i_max_a": 10}, "L1": {"isat_a": 60, "irms_a": 60}, "U1": {"ilim_min": 60}}), "fet-current Q3") and has(up, "VIOLATION fet-current Q6")),
        ("buck-boost: a chip with its switches inside is asked about heat near V_out too", has(found(base=bare, limits={"U1": {**inside, "rth_ja": 27}}), "REVIEW both-legs-heat U1") and not has(found(base=bare, limits={"U1": {**inside, "rth_ja": 15}}), "both-legs-heat")),
        ("buck-boost: the spike of a loop is added to the rail of its own leg, 48 V for the 80 V parts and 12 V for the 30 V parts", has(sp := spikes(), "INFO loop-ringing-ok loop 'in'") and has(sp, "VIOLATION pcb-ringing-overvoltage loop 'out'", "(12 V)", "limit 30 V")),
        ("buck-boost: legs that are wired the other way round than the pins of the controller are a question", has(c1(graph(blocks=[{"name": "bb", "type": "buck_boost", "ic": "U1", "in": "VOUT", "out": "VIN"}])), "REVIEW legs-swapped") and not has(clean, "legs-swapped")),
        ("buck-boost: ripple is also looked at for the lowest output voltage", near(float(re.search(r"ripple ([\d.]+) mV", next(t for t in found(volts={"VIN": [20, 22], "VOUT": [10, 20]}) if "buck-boost-ripple" in t))[1]), 1e3 * bb.ripple(22, 11, 8e-6, 170e3) * (1 / (8 * 170e3 * 60e-6)), 0.35)),
        ("ngspice: calls from several threads wait for each other instead of crashing", parallel_spice()),
        ("buck-boost: a gate on a switch node makes no transistor of that leg", bb.buck_boost_legs(gq := graph(wires=net_of(PH1=nets["PH1"] + " Q7.4:G", X1="Q7.5:D J2.7"), values={"Q7": "NFET"}), gq.blocks[0])["odd"] == []),
        ("buck-boost: the draft writes such a block with both rails, for transistors outside and inside the chip", drafted() == ("buck_boost", "VIN", "VOUT", True) and drafted(bare) == ("buck_boost", "VIN", "VOUT", False)),

        ("inductive load: no diode is a violation when the load is declared, a question when only its name tells, and silent when declared otherwise",
         has(pump(**yes), "VIOLATION freewheel-missing VPUMP") and has(pump(), "REVIEW freewheel-missing", "'PUMP'") and has(pump(load={"name": "main pump"}), "REVIEW freewheel-missing", "'pump'") and pump(load={"name": "main pump", "inductive": False}) == []),
        ("inductive load: a diode from ground is fine, also behind a shunt, a reversed one and a thin one are not",
         has(pump(**schottky, **yes), "INFO freewheel-ok D1 takes the 5 A") and has(pump(extra="R1.1", part="D1.2:A", value="SS54", more={"FAR": "R1.2 D1.1:K"}, **yes), "INFO freewheel-ok") and has(pump(extra="D1.2:A", part="D1.1:K", value="SS54", **yes), "VIOLATION freewheel-reversed")
         and has(pump(**schottky, **yes, limits={"D1": {"i_max_a": 0.2}}), "REVIEW freewheel-weak", "D1 (0.2 A)")),
        ("inductive load: a clamp that works both ways lets the net go far below ground, a one-way clamp does not", has(pump(extra="D1.1", part="D1.2", value="SMBJ15CA", **yes), "REVIEW freewheel-high") and has(pump(extra="D1.1:K", part="D1.2:A", value="SMBJ15A", **yes), "INFO freewheel-ok")),
        ("inductive load: a switch with its own clamp is asked about or trusted when it is said so", has(pump(sw_ref="U7", **yes), "REVIEW freewheel-missing", "active_clamp") and pump(sw_ref="U7", switch={"active_clamp": True}, **yes) == []),
        ("inductive load: a switch to ground wants a diode to the supply or a clamp", low_side({}, inductive=True) == ["VIOLATION freewheel-missing"] and low_side({"VB": "D1.1:K", "DR": "D1.2:A"}, inductive=True) == ["INFO freewheel-ok"] and low_side({}) == []),

        ("inductive load: a two-way suppressor with pins A1 and A2 is no reversed diode, two diodes in a row that conduct the wrong way are a short, two against each other are none, and COM opposite an anode is a cathode",
         has(pump(extra="D1.1:A1", part="D1.2:A2", value="1.5KE18CA", **yes), "REVIEW freewheel-high") and has(chain("A", "K", "A", "K"), "VIOLATION freewheel-reversed D1 + D2") and has(chain("K", "A", "A", "K"), "VIOLATION freewheel-missing") and has(chain("K", "A", "K", "A"), "INFO freewheel-ok D1 + D2")
         and has(pump(extra="D1.1:COM", part="D1.2:A", value="BAT54C", **yes), "INFO freewheel-ok")),
        ("inductive load: on a switch to ground a reversed diode is a short, and a plain diode to ground never conducts", low_side({"VB": "D1.1:A", "DR": "D1.2:K"}, inductive=True) == ["VIOLATION freewheel-reversed"] and low_side({"GND": "D1.1:A", "DR": "D1.2:K"}, inductive=True) == ["VIOLATION freewheel-missing"]
         and low_side({"GND": "D1.1:A", "DR": "D1.2:K"}, value="SMBJ33A", inductive=True) == ["INFO freewheel-ok"]),
        ("inductive load: a one-way clamp the wrong way round is a short like any diode, on both kinds of switch",
         has(pump(extra="D1.2:A", part="D1.1:K", value="SMBJ15A", **yes), "VIOLATION freewheel-reversed") and low_side({"DR": "D1.1:A", "GND": "D1.2:K"}, value="SMBJ33A", inductive=True) == ["VIOLATION freewheel-reversed"]
         and low_side({"DR": "D1.1:K", "VB": "D1.2:A"}, value="SMBJ33A", inductive=True) == ["VIOLATION freewheel-reversed"] and low_side({"DR": "D1.1:A", "GND": "D1.2:K"}, inductive=True) == ["VIOLATION freewheel-reversed"] and has(chain("A", "K", "A", "K", "SMBJ15A"), "VIOLATION freewheel-reversed")),
        ("inductive load: on a switch to ground a diode and a clamp in a row work only when the diode lets the current out", low_side({"DR": "D1.1:A", "M": "D1.2:K D2.1:K", "GND": "D2.2:A"}, second="SMBJ33A", inductive=True) == ["INFO freewheel-ok"]
         and low_side({"DR": "D1.1:K", "M": "D1.2:A D2.1:K", "GND": "D2.2:A"}, second="SMBJ33A", inductive=True) == ["VIOLATION freewheel-missing"] and low_side({"DR": "D1.1:1", "VB": "D1.2:2"}, inductive=True) == ["REVIEW freewheel-unknown"]),
        ("inductive load: two halves of a double diode against each other are neither a short nor a way", has(pump(extra="D1.1:A1", part="D1.2:A2", value="BAT54C", more={"HI": "D1.3:K J1.9"}, **yes), "VIOLATION freewheel-missing") and has(pump(extra="D1.1:K1", part="D1.2:K2", value="BAT54A", more={"HI": "D1.3:A J1.9"}, **yes), "VIOLATION freewheel-missing")),
        ("inductive load: a clamp whose pins do not tell its direction is a question on both kinds of switch", has(pump(extra="D1.1:1", part="D1.2:2", value="SMBJ15A", **yes), "REVIEW freewheel-unknown") and low_side({"DR": "D1.1:1", "GND": "D1.2:2"}, value="SMBJ33A", inductive=True) == ["REVIEW freewheel-unknown"]
         and low_side({"DR": "D1.1:A1", "GND": "D1.2:A2"}, value="SMBJ33CA", inductive=True) == ["INFO freewheel-ok"]),
        ("inductive load: a load drawn at the drain of a switch to ground is judged as such", at_drain({"VB": "D1.1:K", "DR": "D1.2:A"}) == ["INFO freewheel-ok"] and at_drain({"VB": "D1.1:A", "DR": "D1.2:K"}) == ["VIOLATION freewheel-reversed"] and at_drain({"GND": "D1.1:A", "DR": "D1.2:K"}) == ["VIOLATION freewheel-missing"]),
        ("inductive load: pins without a function and the other diode of the package are no way", has(pump(extra="D1.1:K", part="D1.2:NC", value="SS54", more={"HI": "D1.3:A J1.9"}, **yes), "VIOLATION freewheel-missing") and has(pump(extra="D1.1:K1 ", part="D1.2:A2", value="BAV99", more={"HI": "D1.3:A1 D1.4:K2 J1.9"}, **yes), "VIOLATION freewheel-missing")
         and has(pump(extra="D1.1:K1 ", part="D1.2:A1", value="DUAL", more={"HI": "D1.3:A2 D1.4:K2 J1.9"}, **yes), "INFO freewheel-ok")),
        ("inductive load: clamps called TVS1 and ZD1 are seen, sound and reversed", low_side({"DR": "TVS1.1:K", "GND": "TVS1.2:A"}, inductive=True) == ["INFO freewheel-ok"] and low_side({"DR": "TVS1.1:A", "GND": "TVS1.2:K"}, inductive=True) == ["VIOLATION freewheel-reversed"] and low_side({"DR": "ZD1.1:K", "GND": "ZD1.2:A"}, inductive=True) == ["INFO freewheel-ok"]),
        ("inductive load: the middle pin C of a diode pair is no cathode: BAT54S between ground, supply, and drain, and a pair with common anode either way round",
         low_side({"GND": "D1.1:A", "VB": "D1.2:K", "DR": "D1.3:C"}, value="BAT54S", inductive=True) == ["INFO freewheel-ok"] and low_side({"VB": "D1.1:A", "GND": "D1.2:K", "DR": "D1.3:C"}, value="BAT54S", inductive=True) == ["VIOLATION freewheel-reversed"]
         and has(pump(extra="D1.1:K1 D1.2:K2", part="D1.3:C", value="BAT54A", **yes), "INFO freewheel-ok") and has(pump(extra="D1.3:C", part="D1.1:K1 D1.2:K2", value="BAT54A", **yes), "VIOLATION freewheel-reversed") and has(pump(extra="D1.1:C D1.9:EP", part="D1.2:A", value="SS54", **yes), "INFO freewheel-ok")),
        ("inductive load: a switch to ground without its supply is not judged, and a varistor hides no reversed diode", low_side({"VB": "D1.1:K", "DR": "D1.2:A"}, blocks=[{"name": "s", "type": "switch", "low_side": True, "part": "Q1"}, {"name": "valve", "type": "load", "in": "DR", "inductive": True}]) == ["REVIEW freewheel-not-judged"]
         and low_side({"VB": "RV1.1", "DR": "RV1.2"}, inductive=True) == [] and low_side({"VB": "RV1.1 D1.1:A", "DR": "RV1.2 D1.2:K"}, inductive=True) == ["VIOLATION freewheel-reversed"]),
        ("inductive load: a Zener called ZD1 or CR1 without any word about it, and the middle pin of a pair written K1/A2 or AK", low_side({"DR": "ZD1.1:K", "GND": "ZD1.2:A"}, zener="BZT52C36", inductive=True) == ["INFO freewheel-ok"] and low_side({"DR": "ZD1.1:K", "GND": "ZD1.2:A"}, zener="1N4752A", inductive=True) == ["INFO freewheel-ok"]
         and all(low_side({"GND": "D1.1:A1", "VB": "D1.2:K2", "DR": f"D1.3:{mid}"}, value="BAT54S", inductive=True) == ["INFO freewheel-ok"] and low_side({"VB": "D1.1:A1", "GND": "D1.2:K2", "DR": f"D1.3:{mid}"}, value="BAT54S", inductive=True) == ["VIOLATION freewheel-reversed"] for mid in ("K1/A2", "A2/K1", "AK", "K1A2", "common"))),
        ("inductive load: a pin name that nobody knows makes a question, never a violation", low_side({"VB": "D1.1:X7", "DR": "D1.2:FOO"}, inductive=True) == ["REVIEW freewheel-unknown"] and low_side({"VB": "D1.1:K", "DR": "D1.2:FOO"}, inductive=True) == ["REVIEW freewheel-unknown"]),
        ("inductive load: a switch block to ground without a supply says that it is not judged, and a trimmer is no varistor", low_side({}, blocks=[{"name": "s", "type": "switch", "low_side": True, "part": "Q1", "inductive": True}]) == ["REVIEW freewheel-not-judged"]
         and low_side({"VB": "RV1.1", "DR": "RV1.2"}, varistor="Trimpot 10k", inductive=True) == ["VIOLATION freewheel-missing"]),
        ("inductive load: a driver without a pin called drain or output is asked for the net of its load", low_side({}, blocks=[{"name": "s", "type": "switch", "low_side": True, "part": "J1", "in": "VB", "inductive": True}]) == ["REVIEW freewheel-not-judged"] and low_side({}, blocks=[{"name": "s", "type": "switch", "low_side": True, "part": "J1", "inductive": True}]) == ["REVIEW freewheel-not-judged"]),
        ("inductive load: one that no switch block turns off is said to be not judged", has(pump(load={"in": "VB", "inductive": True}), "REVIEW freewheel-not-judged")),
        ("inductive load: the diode may sit on either side of a fuse, blocks with missing parts or in a circle do not stop the check, and the current comes from the load",
         has(pump(more=fused, **fuse_yes), "INFO freewheel-ok D1") and pump(more=fused, extra_blocks=[{"name": "lost", "type": "series", "part": "F9", "in": "VB", "out": "FAR"}], load={"in": "FAR", "inductive": True})[0].startswith("REVIEW freewheel-not-judged")
         and pump(more=fused, extra_blocks=[{"name": "c1", "type": "series", "part": "F1", "in": "FAR2", "out": "FAR"}, {"name": "c2", "type": "series", "part": "F1", "in": "FAR", "out": "FAR2"}], load={"in": "FAR", "inductive": True})[0].startswith("REVIEW freewheel-not-judged")
         and has(pump(**schottky, switch={"inductive": True}, limits={"D1": {"i_max_a": 0.2}}), "REVIEW freewheel-weak", "takes the 5 A")),

        ("same reference: two parts called REF** that each match the netlist are no contradiction, a wrong copy of U3 is",
         not has(same_ref("REF**", [("A", "B"), ("C", "D")], {"A": "REF**.1", "B": "REF**.2", "C": "REF**.1", "D": "REF**.2"}), "netlist-mismatch") and has(same_ref("U3", [("B", "B"), ("A", "B")], drawn), "VIOLATION board-netlist-mismatch", "U3.1") and has(same_ref("U3", [("A", "B"), ("A", "A")], drawn), "VIOLATION board-netlist-mismatch", "U3.2")
         and not has(same_ref("U3", [("A", "B"), ("A", "B")], drawn), "netlist-mismatch")),
        ("same reference: two U? that both sit on the net of the second one leave the first unconnected, and a copy with fewer pads is no missing pad",
         has(same_ref("U?", [("C", "B"), ("C", "B")], {"A": "U?.1", "B": "U?.2", "C": "U?.1"}), "VIOLATION board-netlist-mismatch", "U?.1 (no pad on A") and not has(same_ref("REF**", [("A", "B"), ("A", "")], {"A": "REF**.1", "B": "REF**.2"}), "missing-pad")),
        ("same reference: parity cannot tell two parts called U3 apart and says so, two placeholders are a question", (two := parity("p1", "U3", ("A", "B"), ("A", "B")))[0] == 1 and "2 footprints are called U3" in two[1] and (one := parity("p2", "U3", ("A", "B")))[0] == 0 and "called" not in one[1]
         and (ref := parity("p3", "REF**", ("A", "B"), ("B", "A")))[0] == 0 and "REVIEW 2 footprints are called REF**" in ref[1]),

        ("wrong rail: a regulator input on a net above its rating is called an over-voltage, not only another wire", has(got := ldo("VIN", [0, 0]), "VIOLATION wiring-mismatch") and has(got, "VIOLATION input-overvoltage", "14.6 V", "vin_max of 6 V") and has(ldo("WRONG", [-12, -11]), "VIOLATION input-overvoltage", "down to -12 V") and not has(ldo("WRONG", [3, 5]), "input-overvoltage") and not has(ldo("+5V", [0, 0]), "input-overvoltage")),

        ("wrong rail: the supply pin of a switch chip with a logic input, the second supply pin of a regulator, and a negative regulator",
         has(high_side("VB24"), "VIOLATION input-overvoltage U1 takes its supply from VB24") and not has(high_side("VB"), "input-overvoltage") and has(second_pin(12), "REVIEW input-overvoltage") and not has(second_pin(5), "input-overvoltage") and not has(negative(), "input-overvoltage")
         and not has(second_pin(-12), "input-overvoltage") and has(c1(graph(base={"+5V": "J1.1", "WRONG": "J1.3 U1.1:VIN:input", "OUT1": "U1.3:VOUT:power_out J2.1", "GND": "J1.2 J2.2 U1.4:GND:power_in"}, volts={"+5V": [5, 5], "WRONG": [12, 12]}, limits={"U1": {"vin_max": 6}}, blocks=[{"name": "r", "type": "linear", "ic": "U1", "in": "+5V", "out": "OUT1"}])), "VIOLATION input-overvoltage")),

        ("values: milliohm in words, a unit behind a part number, and lower-case farad are read, a bare part number is not",
         [ohms(v) for v in ("1.5 Milliohm", "2 milli-ohms", "RLP25FEEMR005 5mohm", "maker, 7 milliohm 500mW", "10 Megaohm", "1.5 Mohm", "5mohm", "ERJ-3EKF1000V", "X 300UOHM", "500UOhm")] == [0.0015, 0.002, 0.005, 0.007, 1e7, 1.5e6, 0.005, None, 300e-6, 500e-6]
         and [round(1e12 * (bg.parse_si(v, "F") or 0), 6) for v in ("10pf", "100nf 50V", "4.7 microfarad", "1000mf")] == [10, 100000, 4700000, 0] and near(bg.parse_si("10 microhenry", "H"), 1e-5) and near(bg.parse_si("4.7uh 3A", "H"), 4.7e-6) and near(bg.parse_si("1mh", "H"), 1e-3)),
        ("values: RSENSE_1 is a resistor and a diode numbered U5 is a diode, a chip with an enable pin and a shield are none", part_kind("RSHIELD1", "Shield", "F", "", ["1"]) != "R" and part_kind("RSENSE_IN1", "2m", "F", "", ["", ""]) == "R" and part_kind("RSENSE_1", "2m", "F", "", ["", ""]) == "R" and part_kind("U5", "SP1560L", "F", "", ["A", "A", "C"]) == "D" and part_kind("U5", "X", "F", "", ["ANODE", "CATHODE", "ANODE"]) == "D" and part_kind("U5", "X", "F", "", ["A", "K", "EN"]) == "U" and part_kind("U6", "OPTO", "F", "", ["A", "K", "C", "E"]) == "U"),
    ]


def test_graph_copper(d: Path) -> list[tuple[str, bool]]:
    """Copper-side checks on boards built in memory, against hand-calculated distances, resistances, and currents."""
    import bg_postlayout as post
    import board_graph as bg
    import copper_solver as cs
    import pcb_audit as pa
    RHO = post.RHO_CU_OHM_MM
    square = lambda x, y, w=1.0: [([(x - w / 2, y - w / 2), (x + w / 2, y - w / 2), (x + w / 2, y + w / 2), (x - w / 2, y + w / 2)], 0.0)]

    def board(pads: list[tuple], tracks: list[tuple] = (), vias: list[tuple] = (), zones: list[tuple] = ()):
        """pads: (ref, num, x, y, net[, size[, layers]]); tracks: (net, x1, y1, x2, y2, width[, layer]); vias: (net, x, y, size, drill); zones: (net, layer, points)"""
        fps: dict = {}
        for ref, num, x, y, net, *more in pads:
            w, layers = (more + [1.0, {"F.Cu"}][len(more):])[:2]
            fps.setdefault(ref, pa.Footprint(ref, "", "F.Cu", x, y, 0.0)).pads.append(pa.Pad(ref, num, x, y, w, w, 0.0, set(layers), net, "smd", outline=square(x, y, w)))
        segs = [pa.Segment(t[6] if len(t) > 6 else "F.Cu", *t[1:5], t[5], t[0]) for t in tracks]
        return pa.Board(["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"], {}, fps, segs, [pa.Via(x, y, s, dr, ("F.Cu", "B.Cu"), n) for n, x, y, s, dr in vias], [], [],
                        [pa.ZonePour({ly}, n, [(ly, pts)]) for n, ly, pts in zones])

    def graph(nets: dict[str, str], volts: dict, blocks: list[dict], limits: dict | None = None, solution: dict | None = None, **top):
        refs = sorted({tok.split(".")[0] for pins in nets.values() for tok in pins.split()})
        text = "<export><components>" + "".join(f'<comp ref="{r}"><value>{"1uH" if r[0] == "L" else "x"}</value><footprint>F</footprint></comp>' for r in refs) + "</components><nets>"
        for n, pins in nets.items():
            rows = [(tok.split(":") + ["", ""])[:3] for tok in pins.split()]
            text += f'<net name="{n}">' + "".join(f'<node ref="{a.split(".")[0]}" pin="{a.split(".")[1]}" pinfunction="{fn}" pintype="{ty}"/>' for a, fn, ty in rows) + "</net>"
        x = d / f"c{abs(hash((text, str(blocks), str(top))))}.xml"
        x.write_text(text + "</nets></export>", encoding="utf-8")
        g = bg.BoardGraph(x, spec={"schema_version": 1, "ambient_c": 50, "copper_oz": [1, 0.5], "supplies": top.pop("supplies", {next(iter(nets)): {}}),
                                   "nets": {n: v if isinstance(v, dict) else {"v_range": v} for n, v in volts.items()}, "nodes": {r: {"source": "DS", "limits": v} for r, v in (limits or {}).items()}, "blocks": blocks, **top})
        g.solution = solution or {}
        return g

    def spacing(volts: dict, *a, blocks: list[dict] | None = None, nets: dict | None = None, **k) -> list[tuple[str, str]]:
        got: list[tuple[str, str]] = []
        names = sorted({x[4] for x in a[0]} | {t[0] for t in (a[1] if len(a) > 1 else [])})
        g = graph(nets or {n: f"J{i + 1}.1" for i, n in enumerate(names)}, volts, blocks or [{"name": "o", "type": "other"}])
        post._check_hv_clearance(g, board(*a, **k), lambda lv, sc, rule, text: got.append((lv, text)))
        return got

    only = lambda got, level, needle="": len(got) == 1 and got[0][0] == level and needle in got[0][1]
    two = lambda gap, a="A", b="B": [("J1", "1", 0, 0, a), ("J2", "1", 1 + gap, 0, b)]
    ohm = lambda b, src, dst, h=0.3, oz=(1, 0.5): cs.solve(cs.Net(b, "N", src, dst, 3 * h), h, [0.0348 * (oz[0] if i in (0, 3) else oz[1]) for i in range(4)], RHO, 0.018, 1.6, 60000)
    close = lambda a, b, pct: abs(a - b) <= pct / 100 * b
    per_mm = RHO / (0.25 * 0.0348)
    ends = [("A", "1", 0, 0, "N"), ("B", "1", 50, 0, "N")]
    straight = ohm(board(ends, [("N", 0, 0, 50, 0, 0.25)]), ["A.1"], ["B.1"])
    poured = ohm(board(ends, [("N", 0, 0, 50, 0, 0.25)], zones=[("N", "F.Cu", [(0, -3), (10, -3), (10, 3), (0, 3)])]), ["A.1"], ["B.1"])
    ring = ohm(board(ends, [("N", 0, 0, 20, 0, 0.25), ("N", 20, 0, 20, 5, 0.25), ("N", 20, 5, 30, 5, 0.25), ("N", 30, 5, 30, 0, 0.25), ("N", 20, 0, 50, 0, 0.25)]), ["A.1"], ["B.1"])
    short_bits = ohm(board([("A", "1", 0, 0, "N", 4.0), ("B", "1", 36, 0, "N", 4.0)], [("N", 1.8 * k, 0, 1.8 * k + 1.8, 0, 4.0) for k in range(20)]), ["A.1"], ["B.1"])
    swap = ohm(board([("A", "1", 0, 0, "N"), ("B", "1", 50, 0, "N", 1.0, {"B.Cu"})], [("N", 0, 0, 25, 0, 0.25), ("N", 25, 0, 50, 0, 0.25, "B.Cu")], [("N", 25, 0, 0.6, 0.3)]), ["A.1"], ["B.1"])
    barrel = RHO * 1.6 / (math.pi * 0.318 * 0.018)

    buck_nets = {"VIN": "J1.1 U1.1:VIN:power_in", "SW": "U1.2:SW:power_out L1.1", "+5V": "L1.2 U2.1:VDD:power_in U3.1:VDD:power_in", "GND": "J1.2 U1.3:GND U2.2 U3.2"}
    buck = {"name": "buck", "type": "buck", "ic": "U1", "in": "VIN", "out": "+5V"}
    jobs = lambda blocks, sol, nets=buck_nets, **k: {(b, n): (src, w) for b, n, src, w, _ in post._copper_jobs(graph(nets, {"VIN": [12, 24], "+5V": [4.9, 5.1]} if "VIN" in nets else {n: [11, 12] for n in nets}, blocks, solution=sol, **k), blocks, lambda *a: None)}
    feed = {"supplies": {"VIN": {"connector": "J1"}}}
    own = jobs([{**buck, "current_a": 2.0}], {"amps_cont": {}}, **feed)
    split = jobs([buck, {"name": "l", "type": "load", "in": "+5V", "parts": ["U2", "U3"], "current_a": 3.0}], {"amps_cont": {"+5V": 3.0}}, **feed)

    def mismatch(pads: list[tuple], nets: dict) -> list[str]:
        got: list[str] = []
        post._check_board_matches_netlist(graph(nets, {}, [{"name": "o", "type": "other"}]), board(pads), lambda lv, sc, rule, text: got.append(f"{lv} {rule} {text}"))
        return got

    rails = lambda *names: {n: f"J{i + 1}.1" for i, n in enumerate(names)}
    sine = {"corners": {0: {"mna_volts": {"A": 48.0, "B": 47.5}}, 1: {"mna_volts": {"A": 56.0, "B": 55.5}}}}
    tied: list = []
    g_tied = graph(rails("A", "B"), {"A": [48, 56], "B": [47, 56]}, [{"name": "o", "type": "other"}], solution=sine)
    post._check_hv_clearance(g_tied, board(two(0.1)), lambda *a: tied.append(a))
    sw_nets = {"VIN": "J1.1 U1.1:VIN:power_in", "SW": "U1.2:SW L1.1", "+5V": "L1.2", "B": "J2.1"}
    dual = {"VB": "Q1.1:D1 J1.1", "PH": "Q1.2:S1D2 J3.1", "GL": "Q1.3:G2 J2.1", "GND": "Q1.4:S2"}
    hb = [{"name": "h", "type": "half_bridge", "in": "VB", "high": "Q1", "low": "Q1"}]
    hv_of = lambda g: post._hv_nets(g)

    wye = {"VB": "Q1.1:D J1.1", "PH": "Q1.2:S Q2.1:D R1.1", "OUT": "R1.2 J3.1", "GND": "Q2.2:S J1.2"}
    legs = lambda shunt="0.002": {(b, n): (src, w) for b, n, src, w, _ in post._phase_jobs(valued(graph(wye, {"VB": [40, 56]}, [{"name": "h", "type": "half_bridge", "in": "VB", "high": "Q1", "low": "Q2", "current_a": 25.0}]), R1=shunt),
                                                                                        {"name": "h", "in": "VB", "high": "Q1", "low": "Q2", "current_a": 25.0}, lambda *a: None)}

    def valued(g, **values):
        for ref, v in values.items():
            g.nodes[ref].value = v
        return g

    def hot_loop(away: float, t_sw: float | None = None, v_max: float = 30.0, loops: list[dict] | None = None) -> list[str]:
        """C1 sits `away` mm above the 4 mm wide buck U1: the loop is a rectangle of 2 x (4 + away) mm, 0.5 nH/mm."""
        got: list[str] = []
        pads = [("U1", "1", 0, 0, "VIN"), ("U1", "3", 4, 0, "GND"), ("C1", "1", 0, away, "VIN"), ("C1", "2", 4, away, "GND")]
        g = valued(graph({"VIN": "J1.1 U1.1:VIN:power_in C1.1", "SW": "U1.2:SW L1.1", "+5V": "L1.2", "GND": "U1.3:GND C1.2 J1.2"}, {"VIN": [12, 24], "+5V": [4.9, 5.1]}, [{**buck, "current_a": 2.0, **({"critical_loops": loops} if loops else {})}],
                         {"U1": {"v_abs_max": v_max, **({"t_edge_ns": t_sw} if t_sw else {})}}), C1="10uF 50V")
        real, pa._load_checked = pa._load_checked, lambda *a, **k: board(pads)
        try:
            post._run_pcb_back_annotation(g, "x", "buck", lambda lv, sc, rule, text: rule == "input-loop" and got.append(f"{lv} {text}"))
        finally:
            pa._load_checked = real
        return got

    up = {"name": "b", "type": "boost", "ic": "U1", "in": "VIN", "out": "+24V"}
    boost_loop = post._converter_loop(valued(graph({"VIN": "J1.1 L1.1", "SW": "U1.1:SW L1.2 D1.1:A", "+24V": "D1.2:K C1.1 U1.3:VOUT", "GND": "U1.2:GND C1.2"}, {"VIN": [4, 6], "+24V": [23, 25]}, [up]), C1="10uF"),
                                      board([("U1", "1", 0, 0, "SW"), ("U1", "2", 0, 2, "GND"), ("U1", "3", -30, 0, "+24V"), ("D1", "1", 2, 0, "SW"), ("D1", "2", 4, 0, "+24V"), ("C1", "1", 4, 0, "+24V"), ("C1", "2", 4, 2, "GND")]), up)
    boost_loop = (round(boost_loop[0], 3), round(boost_loop[1], 3), boost_loop[2])
    fused_b = [{"name": "f", "type": "series", "part": "F1", "in": "A", "out": "B"}, {"name": "c", "type": "clamp", "part": "D1", "in": "B", "out": "B"}, {"name": "l", "type": "load", "in": "B", "parts": ["U2"], "current_a": 1.0}]
    fuse_jobs = jobs(fused_b, {"amps_cont": {"A": 1.0, "B": 1.0}}, {"A": "J1.1 F1.1", "B": "F1.2 D1.1 U2.1:VDD:power_in"}, supplies={"A": {"connector": "J1", "v_range": [11, 12]}})

    def drop(peak: float) -> list[str]:
        """50 mm of 0.25 mm copper is 111 mOhm: 1 A loses 111 mV of 5 V (2.3 %), 2 A loses 4.5 %."""
        got: list[str] = []
        g = graph({"+5V": "J1.1 U2.1:VDD:power_in"}, {"+5V": [4.9, 5.1]}, [{"name": "l", "type": "load", "in": "+5V", "parts": ["U2"], "current_a": 1.0}], solution={"amps_cont": {"+5V": 1.0}, "amps_peak": {"+5V": peak}}, supplies={"+5V": {"connector": "J1"}})
        real, pa._load_checked = pa._load_checked, lambda *a, **k: board([("J1", "1", 0, 0, "+5V"), ("U2", "1", 50, 0, "+5V")], [("+5V", 0, 0, 50, 0, 0.25)])
        try:
            post._run_pcb_back_annotation(g, "x", None, lambda lv, sc, rule, text: rule == "pcb-copper-overload" and got.append(f"{lv} {text}"))
        finally:
            pa._load_checked = real
        return got

    two_loads = [("A", "1", 0, 0, "N"), ("B", "1", 5, 0, "N"), ("C", "1", 50, 0, "N")]
    spread = lambda near, far: cs.solve(cs.Net(board(two_loads, [("N", 0, 0, 50, 0, 0.25)]), "N", ["A.1"], [["B.1"], ["C.1"]], 0.9), 0.3, [0.0348, 0.0174, 0.0174, 0.0348], RHO, 0.018, 1.6, 60000, [near, far])
    oz4 = [0.0348, 0.0174, 0.0174, 0.0348]
    swapped = board([("A", "1", 0, 0, "N"), ("B", "1", 50, 0, "N", 1.0, {"B.Cu"})], [("N", 0, 0, 25, 0, 0.25), ("N", 25, 0, 50, 0, 0.25, "B.Cu")], [("N", 25, 0, 0.6, 0.3)])
    twin = {"PH": "Q1.1:S1 Q1.2:D2 J3.1", "GH": "Q1.3:G1 U1.1", "GL": "Q1.4:G2 U1.2", "VB": "Q1.5:D1 J1.1", "GND": "Q1.6:S2 J1.2"}
    twin_b = {"name": "h", "type": "half_bridge", "in": "VB", "high": "Q1", "low": "Q1", "current_a": 25.0}

    return [
        ("graph copper: a small load near the source does not hide the drop at a far one (50 mm of 0.25 mm: 97 mOhm, hand value)",
         close(spread(0.01, 0.99)[0], (0.99 * 44 + 1.0 * 4.5) * per_mm, 3) and spread(0.01, 0.99)[3] == 1 and close(spread(0.99, 0.01)[0], (4.5 + 0.44) * per_mm, 8)),
        ("graph copper: one load gives the same answer whether its sink is tied or draws a known current", all(close(x, y, 0.1) for x, y in zip(
            cs.solve(cs.Net(swapped, "N", ["A.1"], ["B.1"], 0.9), 0.3, oz4, RHO, 0.018, 1.6, 60000)[1][:1] + (swap[0],), cs.solve(cs.Net(swapped, "N", ["A.1"], [["B.1"]], 0.9), 0.3, oz4, RHO, 0.018, 1.6, 60000, [1.0])[1][:1] + (swap[0],)))
         and close(cs.solve(cs.Net(swapped, "N", ["A.1"], [["B.1"]], 0.9), 0.3, oz4, RHO, 0.018, 1.6, 60000, [1.0])[0], swap[0], 0.1)),
        ("graph copper: a pad narrower than the grid is still found, and two thin tracks side by side are no wide copper",
         all(isinstance(cs.solve(cs.Net(board([("A", "1", 0, 0, "N"), ("B", "1", 9, off, "N", 0.2)], zones=[("N", "F.Cu", [(-1, -2), (10, -2), (10, 2), (-1, 2)])]), "N", ["A.1"], [["B.1"]], 1.5), 0.5, oz4, RHO, 0.018, 1.6, 60000, [1.0]), tuple) for off in (0.0, 0.1, 0.2, 0.3, 0.4))
         and ohm(board([("A", "1", 0, 0, "N"), ("B", "1", 0, 0.3, "N", 0.1)], [("N", 0, 0, 20, 0, 0.15), ("N", 20, 0, 20, 0.3, 0.15), ("N", 20, 0.3, 0.8, 0.3, 0.15)]), ["A.1"], ["B.1"])[2][0] < 1.1 / 0.15),
        ("graph copper: a thin track between two pours that touch only at a grid corner still conducts",
         all(ohm(board([("A", "1", -3, -3, "N"), ("B", "1", 3 + o, 3 + o, "N")], [("N", -3, -3, 3 + o, 3 + o, 0.15)], zones=[("N", "F.Cu", [(-4, -4), (0, -4), (0, 0), (-4, 0)]), ("N", "F.Cu", [(o, o), (4, o), (4, 4), (o, 4)])]), ["A.1"], ["B.1"]) is not None for o in (0.02, 0.1, 0.2, 0.3))),
        ("graph copper: gate nets of a dual transistor are not motor phases", {j[1] for j in post._phase_jobs(graph(twin, {"VB": [40, 56]}, [twin_b]), twin_b, lambda *a: None)} == {"PH"}),
        ("graph copper: a motor phase is followed from both transistors through its shunt to the connector, a 10 k resistor is not",
         legs() == {("h", "PH"): (["Q1.2"], [(["R1.1"], 25.0)]), ("h (low side)", "PH"): (["Q2.1"], [(["R1.1"], 25.0)]), ("h", "OUT"): (["R1.2"], [(["J3.1"], 25.0)])} and legs("10k") == {}),
        ("graph copper: input loop of a buck, 4 x 2 mm is 6 nH, and 4 x 20 mm is 24 nH whose 12.5 V spike on 24 V breaks 30 V",
         hot_loop(2, 5, 40)[0].startswith("INFO") and "~6 nH" in hot_loop(2, 5, 40)[0] and hot_loop(20, 5)[0].startswith("VIOLATION") and "12.5 V spike" in hot_loop(20, 5)[0] and hot_loop(20, 30)[0].startswith("REVIEW")),
        ("graph copper: the hot loop of a boost runs through its separate diode even when the chip senses V_out (4 x 2 mm, not the far sense pin)",
         boost_loop == (6.0, 12.0, "C1")),
        ("graph copper: a loop given by hand replaces the one found by itself", hot_loop(20, 5, loops=[{"pins": ["U1.1", "C1.1"], "max_l_nh": 99}]) == []),
        ("graph copper: a fuse feeds its rail, a clamp does not", {k: src for k, (src, _) in fuse_jobs.items()} == {("board", "A"): ["J1.1"], ("f", "B"): ["F1.2"]}),
        ("graph copper: an assumed switching time alone never makes a violation", hot_loop(20, None, 32.0)[0].startswith("REVIEW") and hot_loop(20, 5, 32.0)[0].startswith("VIOLATION")),
        ("graph copper: the voltage lost at the load peak counts, not only the continuous one", drop(1.0) == [] and len(drop(2.0)) == 1 and "2.00 A peak" in drop(2.0)[0]),
        ("graph copper: a 0.25 mm track is 1.9 % within its hand value, on any grid", close(straight[0], 49 * per_mm, 1.9) and close(straight[2][0], 4.0, 1)),
        ("graph copper: the part of a track inside a pour is not counted twice", close(poured[0], 39.5 * per_mm, 4)),
        ("graph copper: a closed ring of thin tracks shares the current", close(ring[0], (19.5 + 19.5 + 10 * 20 / 30) * per_mm, 2)),
        ("graph copper: a wide track drawn in short pieces keeps its resistance", close(short_bits[0], 32 * RHO / (4 * 0.0348), 4)),
        ("graph copper: a layer change adds one via barrel, which carries everything", close(swap[0], 49 * per_mm + barrel, 1.2) and close(swap[1][0], 1.0, 0.1)),
        ("graph copper: an open path has no resistance", ohm(board(ends, [("N", 0, 0, 40, 0, 0.25)]), ["A.1"], ["B.1"]) is None),
        ("graph copper: a block with its own current loads its input rail and its switch node",
         own[("board", "VIN")][1][0][1] > 2.0 * 5.1 / 12 and own[("buck", "SW")][1] == [(["L1.1"], 2.0)] and own[("board", "VIN")][0] == ["J1.1"]),
        ("graph copper: a load of two chips is split over both, and every rail gets a path",
         split[("buck", "+5V")] == (["L1.2"], [(["U2.1"], 1.5), (["U3.1"], 1.5)]) and set(split) == {("buck", "SW"), ("buck", "+5V"), ("board", "VIN")}),
        ("graph spacing: 48 V pads 0.35 mm apart fail, 0.55 mm asks about coating, 0.65 mm is fine",
         only(spacing({"A": [48, 48], "B": [0, 5]}, two(0.35)), "VIOLATION", "0.350 mm < 0.4 mm") and only(spacing({"A": [48, 48], "B": [0, 5]}, two(0.55)), "REVIEW", "0.550") and not spacing({"A": [48, 48], "B": [0, 5]}, two(0.65))),
        ("graph spacing: 400 V is measured beyond the nearest grid cell, and a low own clearance cannot hide it",
         only(spacing({"A": {"v_range": [5, 5], "clearance_min_mm": 0.5}, "B": [400, 400]}, two(0.8)), "VIOLATION", "< 2.5 mm") and only(spacing({"A": [200, 200], "B": [-200, -200]}, two(1.5)), "VIOLATION", "dV=400 V")),
        ("graph spacing: +24 V next to -24 V is a 48 V pair", only(spacing({"A": [24, 24], "B": [-24, -24]}, two(0.2)), "VIOLATION", "dV=48 V")),
        ("graph spacing: an own clearance adds to low-voltage nets", only(spacing({"A": {"v_range": [5, 5], "clearance_min_mm": 0.5}, "B": [0, 0]}, two(0.4)), "VIOLATION", "< 0.5 mm") and not spacing({"A": [5, 5], "B": [0, 0]}, two(0.1))),
        ("graph spacing: tracks, vias, and inner layers are measured too",
         only(spacing({"A": [56, 56], "B": [0, 0]}, [], [("A", 0, 0, 10, 0, 0.2), ("B", 0, 0.3, 10, 0.3, 0.2)]), "VIOLATION", "0.100 mm < 0.13 mm")
         and only(spacing({"A": [56, 56], "B": [0, 0]}, [], [("A", 0, 0, 10, 0, 0.2, "In1.Cu"), ("B", 0, 0.28, 10, 0.28, 0.2, "In1.Cu")]), "VIOLATION", "< 0.1 mm")
         and not spacing({"A": [56, 56], "B": [0, 0]}, [], [("A", 0, 0, 10, 0, 0.2), ("B", 0, 0.3, 10, 0.3, 0.2, "B.Cu")])
         and only(spacing({"A": [56, 56], "B": [0, 0]}, [], [("A", 0, 0, 10, 0, 0.2)], [("B", 5, 0.7, 0.6, 0.3)]), "REVIEW", "0.300 mm")),
        ("graph spacing: pins of one package are its maker's business, rails tied by a diode differ by little",
         not spacing({"A": [56, 56], "B": [0, 0]}, [("U1", "1", 0, 0, "A"), ("U1", "2", 1.2, 0, "B")]) and not tied),
        ("graph spacing: a switch node swings to the input rail; in a dual FET the pin name tells it from the gate",
         only(spacing({"VIN": [12, 48], "+5V": [5, 5], "B": [0, 0]}, two(0.3, "SW", "B"), nets=sw_nets, blocks=[buck]), "VIOLATION", "SW")
         and {"PH", "VB"} <= set(hv_of(graph(dual, {"VB": [400, 400]}, hb))) and "GL" not in hv_of(graph(dual, {"VB": [400, 400]}, hb))),
        ("graph board: a pad on another sheet's net, or on no net, is the wrong circuit; escaped slashes are decoded at load",
         "VIOLATION board-netlist-mismatch 1 pad" in mismatch([("J1", "1", 0, 0, "/CH2/GATE")], {"/CH1/GATE": "J1.1", "/CH2/GATE": "J2.1"})[0] and "no net" in mismatch([("J1", "1", 0, 0, "")], {"/24V": "J1.1"})[0]
         and not mismatch([("J1", "1", 0, 0, "Net-(U1-EN/UV)")], {"Net-(U1-EN/UV)": "J1.1"}) and not mismatch([("J1", "1", 0, 0, "")], {"unconnected-(J1-Pad1)": "J1.1"})),
        ("graph board: a missing chip is a violation, a missing test point a question",
         mismatch([("J1", "1", 0, 0, "A")], {"A": "J1.1 U9.1"})[0].startswith("VIOLATION missing-footprint") and mismatch([("J1", "1", 0, 0, "A")], {"A": "J1.1 TP9.1"})[0].startswith("REVIEW missing-footprint")),
        ("graph step2: sheet-aware short/is_gnd, DNP unfitted, exclude_from_board, draft, stackup, parity holes",
         (lambda: _test_graph_step2(d))()),
    ]


def _test_graph_step2(d: Path) -> bool:
    import bg_postlayout as post
    import board_graph as bg
    import pcb_audit as pa
    # 1. Sheet-aware short_name, is_gnd (/Main/AIN/GND is NOT ground), suggestion on /Main/SPI/CLK
    xml_s = d / "s2_sheets.xml"
    xml_s.write_text(
        '<export><design><sheet number="1" name="/"/><sheet number="2" name="/Main/"/></design><components>'
        '<comp ref="U1"><value>IC</value><footprint>F:U</footprint></comp>'
        '<comp ref="R1"><value>10k</value><footprint>F:R</footprint><property name="dnp"/></comp>'
        '<comp ref="R2"><value>1k</value><footprint>F:R</footprint><property name="exclude_from_bom"/></comp>'
        '<comp ref="R3"><value>0R</value><footprint>F:R</footprint><property name="exclude_from_board"/></comp>'
        '</components><nets>'
        '<net name="/Main/AIN/GND"><node ref="U1" pin="1"/></net>'
        '<net name="/Main/GND"><node ref="U1" pin="2"/><node ref="R2" pin="1"/></net>'
        '<net name="/Main/SPI/CLK"><node ref="U1" pin="3"/><node ref="R3" pin="1"/></net>'
        '<net name="/SNUB_MID"><node ref="R1" pin="1"/></net>'
        '<net name="/Main/NET_A"><node ref="R1" pin="2"/><node ref="U1" pin="4"/></net>'
        '<net name="/Other/NET_A"><node ref="R2" pin="2"/></net>'
        '</nets></export>',
        encoding="utf-8",
    )
    g = bg.BoardGraph(xml_s, spec={
        "schema_version": 1, "ambient_c": 25, "copper_oz": [1.0, 0.5],
        "supplies": {"/Main/NET_A": {}},
        "nodes": {"R1": {"source": "DS", "limits": {}}},
        "blocks": [{"name": "o", "type": "other", "parts": ["U1", "R2", "R3"], "reason": "test fixture"}],
    })
    ok_sh = (
        g.nets["/Main/AIN/GND"].short_name == "AIN/GND" and not g.nets["/Main/AIN/GND"].is_gnd
        and g.nets["/Main/GND"].short_name == "GND" and g.nets["/Main/GND"].is_gnd
        and g.nets["/Main/SPI/CLK"].short_name == "SPI/CLK"
    )
    try:
        g.resolve_net("CLK")
        ok_sug = False
    except bg.Uncheckable as exc:
        ok_sug = "SPI/CLK" in str(exc) and "/Main/SPI/CLK" in str(exc)
    # 2. DNP goes to g.unfitted; exclude_from_bom stays in g.nodes; exclude_from_board stays in g.nodes with flag
    ok_dnp = "R1" in g.unfitted and "R1" not in g.nodes and "R2" in g.nodes and "R3" in g.nodes and g.nodes["R3"].exclude_from_board and g.nets["/SNUB_MID"].terminals == []
    c1 = bg.check_c1_integrity(g)
    ok_c1 = any(f.rule == "dnp-part" and "R1" in f.text for f in c1.findings)
    # 3. Parity holes: extra PCB part U99, board_only FID1 exempted, U1 missing pin 4 pad, exclude_from_board R3 exempted,
    #    R1 DNP in sch & NOT DNP in pcb -> REVIEW dnp-mismatch; R2 NOT DNP in sch & DNP in pcb -> VIOLATION dnp-mismatch
    fps = {
        "U1": pa.Footprint("U1", "F:U", "F.Cu", 0, 0, 0, pads=[
            pa.Pad("U1", "1", 0, 0, 1, 1, 0, {"F.Cu"}, "/Main/AIN/GND", "smd"),
            pa.Pad("U1", "2", 1, 0, 1, 1, 0, {"F.Cu"}, "/Main/GND", "smd"),
            pa.Pad("U1", "3", 2, 0, 1, 1, 0, {"F.Cu"}, "/Main/SPI/CLK", "smd"),
        ]),
        "R1": pa.Footprint("R1", "F:R", "F.Cu", 5, 0, 0, pads=[
            pa.Pad("R1", "1", 5, 0, 1, 1, 0, {"F.Cu"}, "/SNUB_MID", "smd"),
            pa.Pad("R1", "2", 6, 0, 1, 1, 0, {"F.Cu"}, "/Main/NET_A", "smd"),
        ], attrs={"smd"}),
        "R2": pa.Footprint("R2", "F:R", "F.Cu", 7, 0, 0, pads=[
            pa.Pad("R2", "1", 7, 0, 1, 1, 0, {"F.Cu"}, "/Main/GND", "smd"),
            pa.Pad("R2", "2", 8, 0, 1, 1, 0, {"F.Cu"}, "/Other/NET_A", "smd"),
        ], attrs={"smd", "dnp"}),
        "U99": pa.Footprint("U99", "F:U", "F.Cu", 10, 0, 0, pads=[pa.Pad("U99", "1", 10, 0, 1, 1, 0, {"F.Cu"}, "", "smd")]),
        "FID1": pa.Footprint("FID1", "Fiducial:F", "F.Cu", 12, 0, 0, pads=[pa.Pad("FID1", "1", 12, 0, 1, 1, 0, {"F.Cu"}, "", "smd")], attrs={"smd", "board_only"}),
    }
    b = pa.Board(["F.Cu", "In1.Cu", "B.Cu"], {}, fps, [], [], [], [], stackup={"F.Cu": 0.07, "In1.Cu": 0.035}, duplicate_refs=["U1"], graphic_copper_count=2)
    got = []
    post._check_board_matches_netlist(g, b, lambda lv, sc, rule, txt: got.append((lv, rule, txt)))
    rules = {(lv, rule) for lv, rule, _ in got}
    texts = "\n".join(t for _, _, t in got)
    ok_par = (
        ("VIOLATION", "extra-footprint") in rules and "U99" in texts and "FID1" not in texts
        and ("VIOLATION", "missing-pad") in rules and "U1.4" in texts
        and "R3" not in texts  # exclude_from_board must NOT trigger missing-footprint
        and ("REVIEW", "dnp-mismatch") in rules and ("VIOLATION", "dnp-mismatch") in rules
        and ("REVIEW", "duplicate-footprint") in rules and ("REVIEW", "graphic-copper") in rules
    )
    # 4. Stackup >10% mismatch warning & draft --board stackup prefill + ambiguous full net paths
    pcb_s = d / "s2_stk.kicad_pcb"
    pcb_s.write_text('(kicad_pcb (version 20241229) (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "B.Cu" signal)) (setup (stackup (layer "F.Cu" (type "copper") (thickness 0.07)) (layer "In1.Cu" (type "copper") (thickness 0.035)))))\n', encoding="utf-8")
    out_draft = d / "s2_draft.json"
    cd, od, _ = run("board_graph.py", "draft", str(xml_s), "--board", str(pcb_s), "--out", str(out_draft))
    draft_data = json.loads(out_draft.read_text(encoding="utf-8")) if out_draft.is_file() else {}
    ok_dr = cd == 0 and draft_data.get("copper_oz") == [2.0, 1.0]
    got_st = []
    real_lc = pa._load_checked
    pa._load_checked = lambda *a, **k: b
    try:
        post._run_pcb_back_annotation(g, "x", None, lambda lv, sc, rule, txt: got_st.append((lv, rule, txt)))
    finally:
        pa._load_checked = real_lc
    ok_stk = any(rule == "pcb-stackup-mismatch" for _, rule, _ in got_st)
    return ok_sh and ok_sug and ok_dnp and ok_c1 and ok_par and ok_dr and ok_stk


def mutate(script: str, limit: int) -> int:
    """Break one line at a time in a copy of the scripts and see whether the tests notice."""
    graph = ",".join(n for n in globals() if n.startswith(("test_board_graph", "test_graph_")))
    groups = {"bg_buckboost.py": "test_graph_converter_bridge", "board_graph.py": graph, "bg_checks.py": graph, "bg_physics.py": graph, "bg_postlayout.py": graph, "bg_design.py": "test_graph_design", "netlist_rules.py": "test_netlist_rules,test_half_boards", "pcb_audit.py": "test_pcb_audit,test_field_checks,test_half_boards", "gerber_audit.py": "test_gerber_audit",
              "copper_solver.py": "test_field_checks,test_graph_copper,test_board_graph", "run_checks.py": "test_field_checks,test_project_scan,test_one_command,test_half_boards", "project_scan.py": "test_project_scan,test_half_boards", "ledger.py": "test_ledger", "drc_audit.py": "test_drc_audit,test_half_boards", "assembly_prep.py": "test_assembly_prep", "gate_state.py": "test_gates", "intent_check.py": "test_intent"}
    if script not in groups:
        print(f"UNCHECKABLE: no test group for {script}; use {', '.join(groups)}")
        return 2
    lines = (S / script).read_text(encoding="utf-8").split("\n")
    swaps = ((" > ", " < "), (" < ", " > "), (" >= ", " < "), (" <= ", " > "), (" and ", " or "), (" or ", " and "), ("max(", "min("), ("min(", "max("), ("if not ", "if "), ("return 2", "return 0"), ("return 1", "return 0"), (" + ", " - "), (" * ", " / "), (" == ", " != "))
    spots, doc = [], False
    for i, ln in enumerate(lines):
        code = ln.split("  #")[0]
        quotes = code.count('"' * 3)
        if doc or quotes or re.match(r"\s*(#|import|from|def|class|print|@)", code) or "add_argument" in code or "help=" in code:
            doc ^= quotes % 2 == 1
            continue
        plain = re.sub(r'"[^"]*"', lambda m: "~" * len(m[0]), code)  # never touch text inside quotes
        spots += [(i, plain.index(a), a, b) for a, b in swaps if a in plain]
    step = max(1, len(spots) // limit)
    spots = spots[::step][:limit]

    def trial(spot):
        with tempfile.TemporaryDirectory() as root:
            t = Path(root) / "scripts"
            shutil.copytree(S, t, ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copytree(S.parent / "assets", Path(root) / "assets")  # some tests read the documents
            if spot:
                i, at, a, b = spot
                broken = lines[:]
                broken[i] = broken[i][:at] + b + broken[i][at + len(a):]
                (t / script).write_text("\n".join(broken), encoding="utf-8")
            # Its own process group: a broken line can loop forever in a grandchild, which killing the child alone would leave running
            p = subprocess.Popen([sys.executable, "-B", str(t / "run_tests.py"), "--only", groups[script]],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=os.name == "posix")
            try:
                return p.wait(timeout=120) != 0
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL) if os.name == "posix" else p.kill()
                p.wait()
                return True

    if trial(None):  # otherwise every broken line would look noticed
        print(f"UNCHECKABLE: the tests already fail on the unbroken {script}")
        return 2
    with ThreadPoolExecutor(max(2, (os.cpu_count() or 4) // 4)) as pool:  # each trial already runs its groups side by side
        caught = list(pool.map(trial, spots))
    for (i, _, a, b), ok in zip(spots, caught):
        if not ok:
            print(f"SURVIVED {script}:{i + 1}: {a.strip()} -> {b.strip()} | {lines[i].strip()[:110]}")
    print(f"MUTATION {script}: {sum(caught)} of {len(caught)} broken lines were noticed ({100 * sum(caught) / max(1, len(caught)):.0f}%)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--only", default="", help="Comma-separated test group names")
    ap.add_argument("--mutate", default="", metavar="SCRIPT", help="Break this script line by line and list what no test notices")
    ap.add_argument("--limit", type=int, default=40, help="Number of lines to break")
    args = ap.parse_args()
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.path.insert(0, str(S))
    sys.dont_write_bytecode = True

    def h(t):
        name, cmd, rc, must_have, must_not = t
        c, o, e = run("pcb_calc.py", *cmd.split())
        return name, c == rc and all(x in o + e for x in must_have) and not any(x in o + e for x in must_not) and "Traceback" not in e

    if args.mutate:
        return mutate(args.mutate, args.limit)
    with tempfile.TemporaryDirectory() as t, ThreadPoolExecutor(8) as pool:
        groups = (test_intent, test_gates, test_drc_audit, test_pcb_audit, test_assembly_prep, test_datasheet_lookup,
                  test_gerber_audit, test_field_checks, test_project_scan, test_one_command, test_half_boards, test_ledger, test_netlist_rules, test_graph_gaps, test_graph_power_path, test_graph_design, test_graph_copper, test_graph_converter_bridge, test_board_graph, test_graph_c2, test_graph_c2_extra, test_graph_c3_c4, test_graph_c3_c4_physics, test_graph_numeric_guards, test_graph_deep_physics, test_graph_c5_c6, test_graph_crystals, test_graph_c7, test_graph_c7_extra,
                  test_empty_input, test_validator)
        if args.only:
            groups = tuple(fn for fn in groups if fn.__name__ in args.only.split(","))
        jobs = []
        for fn in groups:  # each group gets its own folder, so groups can run side by side
            sub = Path(t) / fn.__name__
            sub.mkdir()
            jobs.append(pool.submit(fn, sub))
        results = ([] if args.only else list(map(h, CALC_TESTS))) + [r for j in jobs for r in j.result()]
    for name, ok in results:
        print("PASS  " if ok else "FAIL  ", name)
    failed = sum(not ok for _, ok in results)
    print(f"{len(results) - failed}/{len(results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
