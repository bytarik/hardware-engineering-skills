#!/usr/bin/env python3
"""Regression test suite for pcb-design scripts. Run after every skill edit: python3 -B scripts/run_tests.py
Expected values come from hand calculations or primary standards, never copied from script output.
"""
from __future__ import annotations

import json
import locale
import os
import subprocess
import sys
import tempfile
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
    ]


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


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.path.insert(0, str(S))
    sys.dont_write_bytecode = True

    def h(t):
        name, cmd, rc, must_have, must_not = t
        c, o, e = run("pcb_calc.py", *cmd.split())
        return name, c == rc and all(x in o + e for x in must_have) and not any(x in o + e for x in must_not) and "Traceback" not in e

    with tempfile.TemporaryDirectory() as t, ThreadPoolExecutor(8) as pool:
        td = Path(t)
        results = (
            list(pool.map(h, CALC_TESTS))
            + test_intent(td)
            + test_gates(td)
            + test_drc_audit(td)
            + test_pcb_audit(td)
            + test_assembly_prep(td)
            + test_datasheet_lookup(td)
            + test_validator(td)
        )
    for name, ok in results:
        print("PASS  " if ok else "FAIL  ", name)
    failed = sum(not ok for _, ok in results)
    print(f"{len(results) - failed}/{len(results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
