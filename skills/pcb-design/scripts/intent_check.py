#!/usr/bin/env python3
"""Compare schematic intent assertions against a real KiCad XML netlist (stdlib only).

Usage: intent_check.py <intent.json> <netlist.xml>
Supported intent formats:
  1) Structured lists: must_connect / must_not_connect / must_be_open (assets/netlist-intent-schema.md)
  2) Flat pin map {"R1.1": "NET_LABEL", ...}: checks pin-grouping equivalence rather than literal names.
Exit codes: 0 clean | 1 intent violation | 2 uncheckable (missing/bad file, unknown pin/net, empty list).
"""
from __future__ import annotations

import json
import re
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict

from netlist_rules import plain_name, read_xml

FIELDS = ("must_connect", "must_not_connect", "must_be_open")
META = {"schema_version", "board", "pin_id_format", "note"}


class Uncheckable(Exception):
    pass


def _is_dnp(comp: ET.Element) -> bool:
    falsy = {"0", "no", "n", "false", "off"}
    truthy = {"1", "yes", "y", "true", "dnp", "nf", "x", "exclude", "not fitted"}
    for pr in comp.findall("property"):
        if (pr.get("name") or "").lower() == "dnp":
            val = pr.get("value")
            if val is None or val.strip() == "" or val.strip().lower() not in falsy:
                return True
    for fld in comp.findall("./fields/field"):
        if (fld.get("name") or "").lower() in ("dnp", "do not populate", "not fitted"):
            if (fld.text or "").strip().lower() in truthy:
                return True
    return False


def read_netlist(path: str):
    """Return (pin -> net set, net -> terminal list, pin -> real terminal set, dnp ref set)."""
    root = read_xml(path)
    dnp_refs = {(c.get("ref") or "").strip() for c in root.iter("comp") if _is_dnp(c) and (c.get("ref") or "").strip()}
    pin_nets: dict[str, set[str]] = defaultdict(set)
    pin_terms: dict[str, set[str]] = defaultdict(set)
    nets: dict[str, list[str]] = {}
    for n in root.iter("net"):
        name = n.get("name") or ""
        if not name or name in nets:
            raise Uncheckable(f"unnamed or duplicate net in netlist: {name!r}")
        terms = []
        for d in n.iter("node"):
            ref, pin, func = d.get("ref"), d.get("pin"), d.get("pinfunction")
            terms.append(f"{ref}.{pin}")
            for key in {pin, func or pin}:
                pin_nets[f"{ref}.{key}"].add(name)
                pin_terms[f"{ref}.{key}"].add(f"{ref}.{pin}")
        nets[name] = terms
    if not pin_nets:
        raise Uncheckable("no pins found in netlist (is this a KiCad XML export?)")
    return pin_nets, nets, pin_terms, dnp_refs


def resolve_nets(token: str, pin_nets, nets) -> set[str]:
    if token in pin_nets:
        return pin_nets[token]
    if plain_name(token) in pin_nets:
        return pin_nets[plain_name(token)]
    for cand in (token, "/" + token):
        if cand in nets:
            return {cand}
    raise Uncheckable(f"not found in netlist: {token}")


def check_structured(intent: dict, pin_nets, nets, pin_terms, dnp_refs: set[str] | None = None):
    violations, missing, reviews, count = [], [], [], 0
    dnp_refs = dnp_refs or set()
    unknown = sorted(set(intent) - set(FIELDS) - META)
    if unknown:
        raise Uncheckable(f"unknown field(s) (typo?): {', '.join(unknown)}")
    for field in FIELDS:
        entries = intent.get(field, [])
        if not isinstance(entries, list):
            raise Uncheckable(f"{field} is not a list")
        for item in entries:
            count += 1
            try:
                reason = item.get("reason", "")
                if field == "must_be_open":
                    p = item["pin"] if item["pin"] in pin_terms else plain_name(item["pin"])
                    if p not in pin_terms:
                        raise Uncheckable(f"not found in netlist: {p}")
                    pref = p.split(".", 1)[0]
                    if pref in dnp_refs:
                        reviews.append(f"DNP_PART  {p} is marked DNP in netlist.xml | {reason}")
                    for net_name in resolve_nets(p, pin_nets, nets):
                        # Two identically named pins (e.g. two NC pins) wired together are NOT open!
                        real = [t for t in nets[net_name] if not re.fullmatch(r"TP\d+", t.split(".")[0])]
                        if len(real) > 1:
                            violations.append(f"SHOULD BE OPEN  {p} -> {net_name} ({', '.join(real[:4])}) | {reason}")
                    continue
                a = resolve_nets(item["a"], pin_nets, nets)
                b = resolve_nets(item["b"], pin_nets, nets)
                a_ref = item["a"].split(".", 1)[0] if "." in item["a"] else ""
                b_ref = item["b"].split(".", 1)[0] if "." in item["b"] else ""
                if field == "must_connect":
                    if not (len(a) == 1 and a == b):
                        violations.append(
                            f"DISCONNECTED    {item['a']} ({', '.join(sorted(a))}) x "
                            f"{item['b']} ({', '.join(sorted(b))}) | {reason}"
                        )
                    elif a_ref in dnp_refs or b_ref in dnp_refs:
                        which = ", ".join(r for r in (a_ref, b_ref) if r in dnp_refs)
                        reviews.append(f"DNP_PART  {item['a']} <-> {item['b']} involves DNP part(s) {which} | {reason}")
                if field == "must_not_connect" and (a & b):
                    violations.append(
                        f"MERGED          {item['a']} = {item['b']} ({', '.join(sorted(a & b))}) | {reason}"
                    )
            except Uncheckable as exc:
                missing.append(str(exc))
            except (KeyError, AttributeError, TypeError):
                missing.append(f"{field}: malformed entry {item!r}")
    return violations, missing, reviews, count


def check_flat_map(intent: dict, pin_nets):
    violations, missing = [], []
    exp_groups = defaultdict(lambda: defaultdict(list))
    act_groups = defaultdict(lambda: defaultdict(list))
    for pin, label in intent.items():
        if pin not in pin_nets:
            missing.append(f"not found in netlist: {pin}")
            continue
        for net_name in pin_nets[pin]:
            exp_groups[label][net_name].append(pin)
            act_groups[net_name][label].append(pin)
    fmt = lambda g: " | ".join(f"{k}: {', '.join(v[:3])}" for k, v in sorted(g.items()))
    for label, g in exp_groups.items():
        if len(g) > 1:
            violations.append(f"DISCONNECTED    {label} split across multiple nets -> {fmt(g)}")
    for net_name, g in act_groups.items():
        if len(g) > 1:
            violations.append(f"MERGED          {net_name} combines multiple intent groups -> {fmt(g)}")
    return violations, missing, len(intent)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    if len(sys.argv) != 3 or sys.argv[1] in ("-h", "--help"):
        print(__doc__)
        return 0 if sys.argv[1:2] in (["-h"], ["--help"]) else 2
    try:
        with open(sys.argv[1], encoding="utf-8") as f:
            intent = json.load(f)
        pin_nets, nets, pin_terms, dnp_refs = read_netlist(sys.argv[2])
        if not isinstance(intent, dict):
            raise Uncheckable("intent file is not a JSON object")
        reviews: list[str] = []
        if any(k.startswith("must_") for k in intent):
            violations, missing, reviews, count = check_structured(intent, pin_nets, nets, pin_terms, dnp_refs)
        elif intent and all(isinstance(v, str) and "." in k for k, v in intent.items()):
            violations, missing, count = check_flat_map(intent, pin_nets)
        else:
            raise Uncheckable("unrecognized intent format")
        if not count:
            raise Uncheckable("empty intent list: nothing was checked")
    except (OSError, ValueError, ET.ParseError, Uncheckable) as exc:
        print(f"UNCHECKABLE: {exc}")
        return 2
    for v in violations:
        print("VIOLATION ", v)
    for m in missing:
        print("MISSING   ", m)
    for r in reviews:
        print("REVIEW ", r)
    print(f"{count} assertions | {len(violations)} violations | {len(missing)} uncheckable | netlist: {len(nets)} nets")
    return 1 if violations else 2 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
