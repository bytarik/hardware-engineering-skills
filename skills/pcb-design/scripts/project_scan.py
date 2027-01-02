#!/usr/bin/env python3
"""Take stock of a whole KiCad project folder before anyone reviews or changes it (stdlib only, never starts KiCad, never writes into it).

Usage: project_scan.py <folder> [--board PATH ... | --all-boards] [--netlist XML] [--out design/intake.json] [--md design/intake.md] [--require-read]

Scattered projects fail quietly: a second board in the folder, a sheet nobody opens, a rule that was switched off to get a clean
DRC, a parts list from last month. This lists every file, board, sheet, rule, and note, and says what does not fit together.
The reading list in --out is a work list: set "read": true and write "notes" for each entry. A later scan keeps the marks of files
that did not change and clears the others. A long document may say "read": "pages 3-17 of 37"; it is then listed as partly read. --require-read turns unread entries into exit code 2.
Exit codes: 0 the folder is consistent (this says nothing about the circuit) | 1 the files contradict each other | 2 something is
missing or must be decided first (several boards, unreadable file, unread entries). Written and tested with KiCad 9.0 files.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from drc_audit import _extract_refs
from netlist_rules import _xml_flag
from pcb_audit import _child, _children, _f, _tokenize_sexp, iter_top_blocks

SKIP_DIRS = {".git", ".svn", ".hg", "node_modules", "__pycache__", ".venv", "venv", ".pio", ".idea", ".vscode"}
OLD_PATH = re.compile(r"(^|[/\\_ .-])(old|backups?|archive[ds]?|history|attic|deprecated|obsolete|autosave|yedek|eski|arsiv)([/\\_ .-]|$)|-backups([/\\]|$)", re.I)
DERIVED = re.compile(r"(^|[/\\_ .-])(panel(ized)?|production|fab|gerbers?|jlcpcb|output)([/\\_ .-]|$)", re.I)
KINDS = {".kicad_sch": "schematic", ".kicad_pcb": "board", ".kicad_pro": "project", ".kicad_dru": "design rules", ".kicad_sym": "library", ".kicad_mod": "library", ".kicad_wks": "drawing sheet",
         ".sch": "old schematic", ".brd": "old board", ".pdf": "document", ".md": "text", ".txt": "text", ".rst": "text", ".docx": "document", ".xlsx": "table", ".csv": "table", ".tsv": "table", ".xml": "netlist",
         ".net": "netlist", ".gbr": "fabrication", ".drl": "fabrication", ".gbrjob": "fabrication", ".zip": "archive", ".7z": "archive", ".step": "3d model", ".stp": "3d model", ".wrl": "3d model", ".lck": "lock"}
# Below these a common 1.6 mm board house asks questions or silently changes the file. 0 switches the test off.
RULE_FLOOR = {"min_hole_clearance": (0.2, "copper to hole"), "min_copper_edge_clearance": (0.2, "copper to board edge"), "min_hole_to_hole": (0.25, "hole to hole"), "min_through_hole_diameter": (0.2, "drill"),
              "min_via_annular_width": (0.1, "via ring"), "min_track_width": (0.09, "track width")}
CLASS_FLOOR = 0.09  # clearance of a net class, mm
# Rules that KiCad itself treats as errors: a warning here is a rule that somebody turned down
ERROR_RULES = {"clearance", "shorting_items", "unconnected_items", "hole_clearance", "hole_to_hole", "copper_edge_clearance", "tracks_crossing", "track_width", "annular_width", "drill_out_of_range", "solder_mask_bridge", "invalid_outline",
               "pin_not_connected", "power_pin_not_driven", "pin_not_driven", "duplicate_sheet_names", "unannotated"}
# Rules whose absence has shorted or opened real boards; the other rules are matters of taste
HARD_RULES = {"clearance", "shorting_items", "unconnected_items", "hole_clearance", "hole_to_hole", "copper_edge_clearance", "tracks_crossing", "track_width", "annular_width", "drill_out_of_range", "via_dangling", "track_dangling",
              "starved_thermal", "courtyards_overlap", "solder_mask_bridge", "zones_intersect", "net_conflict", "missing_footprint", "extra_footprint", "duplicate_footprints", "invalid_outline", "item_on_disabled_layer",
              "pin_not_connected", "pin_to_pin", "power_pin_not_driven", "pin_not_driven", "multiple_net_names", "label_dangling", "global_label_dangling", "hier_label_mismatch", "duplicate_sheet_names", "different_unit_net",
              "different_unit_footprint", "unannotated", "no_connect_connected", "conflicting_netclasses", "bus_to_net_conflict", "similar_labels", "missing_unit", "missing_power_pin", "wire_dangling"}


def read_mark(path: Path) -> str:
    """Hash of what there is to read: a new date or revision in the title block does not open a sheet again."""
    if path.suffix != ".kicad_sch":
        return sha(path)
    text = path.read_text(encoding="utf-8", errors="replace")
    for tag, blk in iter_top_blocks(text, {"title_block"}):
        text = text.replace(blk, re.sub(r'\((date|rev)\s+("[^"]*"|[^\s()]*)\s*\)', "", blk), 1)
    return hashlib.sha256(re.sub(r"\s+", " ", text).encode("utf-8")).hexdigest()


def sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for part in iter(lambda: f.read(1 << 20), b""):
            h.update(part)
    return h.hexdigest()


def inventory(root: Path) -> tuple[list[Path], list[str]]:
    files, skipped = [], []
    for base, dirs, names in os.walk(root):
        for d in sorted(dirs):
            if d in SKIP_DIRS or (Path(base) / d).is_symlink():
                skipped.append(f"{(Path(base) / d).relative_to(root).as_posix()}/ ({'link' if d not in SKIP_DIRS else 'tool folder'})")
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not (Path(base) / d).is_symlink())
        files += [Path(base) / n for n in sorted(names) if n != ".DS_Store"]
    return files, skipped


def kind_of(p: Path) -> str:
    if p.name.startswith("~") and p.suffix == ".lck":
        return "lock"
    return KINDS.get(p.suffix.lower(), "fabrication" if re.fullmatch(r"\.g[a-z0-9]{1,2}", p.suffix.lower()) else "other")


def prop(node: list[Any], name: str) -> str:
    return next((str(x[2]) for x in _children(node, "property") if len(x) > 2 and str(x[1]).lower() == name.lower()), "")


def yes(node: list[Any], tag: str, default: bool) -> bool:
    got = _child(node, tag)
    return default if got is None or len(got) < 2 else str(got[1]) == "yes"


def read_sheet(path: Path) -> dict[str, Any]:
    """Symbols, sub-sheets, and notes of one .kicad_sch file."""
    text = path.read_text(encoding="utf-8")
    if not re.match(r"\s*\(kicad_sch\b", text) or text.count("(") < 2 or not text.rstrip().endswith(")"):
        raise ValueError("not a complete KiCad schematic")
    out: dict[str, Any] = {"symbols": [], "sheets": [], "notes": [], "uuid": "", "placed": {}, "rev": ""}
    for tag, blk in iter_top_blocks(text, {"symbol", "sheet", "text", "text_box", "uuid", "symbol_instances", "title_block"}):
        node = _tokenize_sexp(blk)
        if tag == "uuid":
            out["uuid"] = str(node[1])
        elif tag == "title_block":
            out["rev"] = str((_child(node, "rev") or ["", ""])[1])
        elif tag in ("text", "text_box"):
            out["notes"].append(str(node[1]))
        elif tag == "sheet":
            out["sheets"].append({"name": prop(node, "Sheetname") or prop(node, "Sheet name"), "file": prop(node, "Sheetfile") or prop(node, "Sheet file"), "uuid": str((_child(node, "uuid") or ["", ""])[1]), "dnp": yes(node, "dnp", False)})
        elif tag == "symbol_instances":  # KiCad 6 keeps the numbers of all sheets in the root file
            for p in _children(node, "path"):
                out["placed"][str(p[1])] = str((_child(p, "reference") or ["", ""])[1])
        else:
            units = {str(p[1]): str(u[1]) for prj in _children(_child(node, "instances") or [""], "project") for p in _children(prj, "path") if (u := _child(p, "unit"))}
            paths = {str(p[1]): str((_child(p, "reference") or ["", ""])[1]) for prj in _children(_child(node, "instances") or [""], "project") for p in _children(prj, "path")}
            out["symbols"].append({"uuid": str((_child(node, "uuid") or ["", ""])[1]), "ref": prop(node, "Reference"), "value": prop(node, "Value"), "footprint": prop(node, "Footprint"), "datasheet": prop(node, "Datasheet"),
                                   "dnp": yes(node, "dnp", False), "in_bom": yes(node, "in_bom", True), "on_board": yes(node, "on_board", True), "unit": str((_child(node, "unit") or ["", "1"])[1]), "paths": paths, "units": units,
                                   "lib": str((_child(node, "lib_id") or ["", ""])[1])})
            own = {str(p[1]): str(p[2]) for p in _children(node, "property") if len(p) > 2}
            out["symbols"][-1]["value"] = re.sub(r"\$\{([^{}:]+)\}", lambda m: own.get(m[1], m[0]) if m[1] != "Value" else m[0], out["symbols"][-1]["value"])  # a value may point to a field of the same symbol
    return out


class Project:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.findings: list[dict[str, str]] = []
        self.sheet_cache: dict[Path, dict[str, Any] | None] = {}
        self.incomplete: set[Path] = set()  # root schematics whose tree could not be followed to the end

    def add(self, level: str, rule: str, where: str, text: str) -> None:
        entry = {"level": level, "rule": rule, "where": where, "text": text}
        if entry not in self.findings:
            self.findings.append(entry)

    def rel(self, p: Path) -> str:
        try:
            return p.resolve().relative_to(self.root).as_posix()
        except ValueError:
            return p.name + " (outside the folder)"

    def sheet(self, path: Path) -> dict[str, Any] | None:
        path = path.resolve()
        if path not in self.sheet_cache:
            try:
                self.sheet_cache[path] = read_sheet(path)
            except (OSError, UnicodeError, ValueError, IndexError) as exc:
                self.add("UNCHECKABLE", "unreadable", self.rel(path), f"cannot be read: {exc}")
                self.sheet_cache[path] = None
        return self.sheet_cache[path]

    def tree(self, top: Path) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        """Every sheet once per use, and every part under its final reference."""
        instances: list[dict[str, Any]] = []
        parts: dict[str, dict[str, Any]] = {}
        root_data = self.sheet(top)
        if root_data is None:
            self.incomplete.add(top)
            return instances, parts
        old_style = root_data["placed"]

        def visit(path: Path, name: str, chain: tuple[Path, ...], ids: str, dnp: bool) -> None:
            data = self.sheet(path)
            if data is None:
                self.incomplete.add(top)
                return
            count = 0
            for s in data["symbols"]:
                ref = s["paths"].get(ids) or old_style.get(f"{ids.removeprefix('/' + root_data['uuid'])}/{s['uuid']}") or s["ref"]
                if len(s["paths"]) > 1 and ids not in s["paths"]:
                    self.add("REVIEW", "sheet-instance", self.rel(path), f"{s['ref']} has no number for the use of this sheet as '{name}'")
                if ref.startswith("#"):
                    continue
                count += 1
                if ref.endswith("?") or not ref:
                    self.add("VIOLATION", "unannotated", self.rel(path), f"{ref or s['lib']} ({s['value']}) has no number yet")
                old, unit = parts.get(ref), s["units"].get(ids) or s["unit"]
                if old and unit in old["units"]:
                    self.add("VIOLATION", "duplicate-reference", self.rel(path), f"{ref} is used twice: {old['value']} on '{old['sheet']}' and {s['value']} on '{name}'")
                if old:
                    old["units"].append(unit)
                else:
                    parts[ref] = {k: s[k] for k in ("value", "footprint", "datasheet", "in_bom", "on_board", "lib")} | {"dnp": s["dnp"] or dnp, "units": [unit], "sheet": name}
            instances.append({"name": name, "file": self.rel(path), "parts": count, "notes": len(data["notes"])})
            for sub in data["sheets"]:
                target = (path.parent / sub["file"]).resolve()
                full = f"{name.rstrip('/')}/{sub['name']}"
                if not target.is_file() or target in chain:
                    self.incomplete.add(top)
                if not target.is_file():
                    self.add("VIOLATION", "sheet-missing", self.rel(path), f"sheet '{sub['name']}' points to {sub['file']}, which is not there")
                elif target in chain:
                    self.add("VIOLATION", "sheet-loop", self.rel(path), f"sheet '{sub['name']}' contains itself through {sub['file']}")
                else:
                    visit(target, full, (*chain, target), f"{ids}/{sub['uuid']}", dnp or sub["dnp"])

        visit(top, "/", (top.resolve(),), f"/{root_data['uuid']}", False)
        return instances, parts


def read_board(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if not re.match(r"\s*\(kicad_pcb\b", text) or not text.rstrip().endswith(")"):
        raise ValueError("not a complete KiCad board")
    out: dict[str, Any] = {"parts": {}, "twice": [], "notes": [], "copper": {}, "thickness": None, "rev": "", "layers": 0, "unplaced": []}
    for tag, blk in iter_top_blocks(text, {"footprint", "module", "setup", "general", "gr_text", "gr_text_box", "title_block", "layers"}):
        if tag in ("footprint", "module"):
            get = lambda name: ((m[1] or m[2] or "") if (m := re.search(rf'\((?:property "{name}"|fp_text {name.lower()}) (?:"((?:[^"\\]|\\.)*)"|([^\s()"]+))', blk)) else "")
            ref = get("Reference")
            attrs = (re.search(r"\n?\s*\(attr ([^)]*)\)", blk) or ["", ""])[1].split()
            lib = (re.match(r'\((?:footprint|module) "((?:[^"\\]|\\.)*)"', blk) or ["", ""])[1]
            if ref in out["parts"]:
                out["twice"].append(ref)
            out["parts"][ref] = {"value": get("Value"), "footprint": lib, "dnp": "dnp" in attrs, "board_only": "board_only" in attrs, "pads": "(pad " in blk}
            continue
        node = _tokenize_sexp(blk)
        if tag == "setup":
            for lyr in _children(_child(node, "stackup") or [""], "layer"):
                if str(lyr[1]).endswith(".Cu"):
                    out["copper"][str(lyr[1])] = _f((_child(lyr, "thickness") or ["", 0])[1])
        elif tag == "general":
            out["thickness"] = _f((_child(node, "thickness") or ["", 0])[1]) or None
        elif tag == "title_block":
            out["rev"] = str((_child(node, "rev") or ["", ""])[1])
        elif tag == "layers":
            out["layers"] = sum(1 for x in node[1:] if isinstance(x, list) and len(x) > 1 and str(x[1]).endswith(".Cu"))
        else:
            out["notes"].append(str(node[1]))
    return out


def check_rules(pj: Project, pro: Path | None, where: str) -> dict[str, Any]:
    """Design rules that were switched off, lowered, or excluded: a clean DRC only means what its rules ask."""
    if pro is None:
        pj.add("MISSING", "no-project-file", where, "no .kicad_pro beside the board: its net classes and rule severities are unknown, KiCad will use defaults")
        return {}
    try:
        data = json.loads(pro.read_text(encoding="utf-8"))
        ds = (data.get("board") or {}).get("design_settings") or {}
        erc = data.get("erc") or {}
        limits = ds.get("rules") or {}
        classes = [{k: c.get(k) for k in ("name", "clearance", "track_width", "via_diameter", "via_drill")} for c in (data.get("net_settings") or {}).get("classes") or []]
    except (OSError, UnicodeError, ValueError, AttributeError) as exc:
        pj.add("UNCHECKABLE", "unreadable", pj.rel(pro), f"cannot be read: {exc}")
        return {}
    for key, (floor, name) in RULE_FLOOR.items():
        if limits.get(key) is not None and float(limits[key]) < floor - 1e-9:
            val = float(limits[key])
            pj.add("REVIEW", "weak-rule", pj.rel(pro), f"{name} ({key}) is " + ("0, so DRC does not test it" if val == 0 else f"{val:g} mm, below the usual {floor:g} mm: a value this odd is often lowered until DRC is quiet" if round(val * 1000) % 5 else f"{val:g} mm, below the usual {floor:g} mm") + "; take the number of your board house")
    for c in classes:
        if c.get("clearance") is not None and float(c["clearance"]) < CLASS_FLOOR - 1e-9:
            pj.add("REVIEW", "weak-rule", pj.rel(pro), f"net class {c['name']} keeps only {float(c['clearance']):g} mm clearance")
    off = {}
    for name, sev, exc in (("DRC", ds.get("rule_severities"), ds.get("drc_exclusions")), ("ERC", erc.get("rule_severities"), erc.get("erc_exclusions"))):
        ignored = sorted(k for k, v in (sev or {}).items() if v == "ignore")
        off[name] = {"ignored": ignored, "exclusions": len(exc or [])}
        if hard := [k for k in ignored if k in HARD_RULES]:
            pj.add("REVIEW", "rule-off", pj.rel(pro), f"{name} ignores {', '.join(hard)}")
        if soft := sorted(k for k, v in (sev or {}).items() if v == "warning" and k in ERROR_RULES):
            pj.add("REVIEW", "rule-turned-down", pj.rel(pro), f"{name} reports {', '.join(soft)} only as a warning")
        if exc:
            pj.add("REVIEW", "exclusions", pj.rel(pro), f"{len(exc)} {name} finding(s) are hidden one by one: open each and write down why")
    dru = pro.with_suffix(".kicad_dru")
    for rule in re.split(r"(?=\(rule\b)", dru.read_text(encoding="utf-8", errors="replace"))[1:] if dru.is_file() else []:
        title = (re.match(r'\(rule\s+("[^"]*"|[^\s()]+)', rule) or ["", "?"])[1].strip('"')
        low = [float(m[2]) for m in re.finditer(r"\(constraint\s+(clearance|hole_clearance|edge_clearance|hole_to_hole)\s+\(min\s+([\d.]+)\s*mm\)", rule) if float(m[2]) < (CLASS_FLOOR if m[1] == "clearance" else 0.2)]
        if re.search(r"\(severity\s+(ignore|warning)\)", rule) or low:
            everywhere = "(condition" not in rule and bool(low or re.search(r"\(severity\s+ignore\)", rule))  # a new rule that only warns takes nothing away
            pj.add("VIOLATION" if everywhere else "REVIEW", "rule-exception", pj.rel(dru), f"custom rule '{title}' " + (f"allows {min(low):g} mm" if low else "turns a finding down" if re.search(r"\(severity\s+ignore\)", rule) or "(condition" in rule else "only warns") + (" on the whole board, because it has no condition" if everywhere else ": check that its condition names only the place it was written for" if "(condition" in rule else ": see that it does not take the place of a rule that fails"))
    return {"net_classes": classes, "minimums": {k: limits.get(k) for k in RULE_FLOOR}, "off": off, "custom_rules": dru.read_text(encoding="utf-8", errors="replace").count("(rule ") if dru.is_file() else 0,
            "text_variables": data.get("text_variables") or {}}


def note_copper(notes: list[str], copper: dict[str, float]) -> list[str]:
    """Copper thickness written on the drawing that no copper layer of the stackup has."""
    have = {round(1000 * t) for t in copper.values() if t}
    out = []
    for n in notes if have else []:
        if re.search(r"copper|cu\b|bak[ıi]r|layer", n, re.I):
            for num, unit in re.findall(r"(\d+(?:[.,]\d+)?)\s*(µm|μm|um|oz)\b", n, re.I):
                um = float(num.replace(",", ".")) * (35.0 if unit.lower() == "oz" else 1.0)
                if 9 <= um <= 420 and not any(abs(um - h) <= 0.15 * h for h in have):
                    out.append(f"'{' '.join(n.split())[:90]}' says {num} {unit}, the stackup has {', '.join(f'{h:g}' for h in sorted(have))} um")
    return out


def same_value(a: str, b: str) -> bool:
    """'47µF' and '47u', '100NF' and '100nF' are one value; '47' and '51', '10m' and '10M', or '10uF' and '10uH' are not."""
    def split(v: str) -> tuple[str, str, str]:
        v = re.sub(r"\s+", "", v.replace("µ", "u").replace("μ", "u").replace(",", "."))
        v = re.sub(r"Ω|Ω|[Oo][Hh][Mm][Ss]?", "ohm", v)
        v = re.sub(r"^[Rr](?=\d+$)", "0R", v)  # R01 is 0.01 ohm
        m = re.fullmatch(r"(\d+)([pnumkKMGUPNRr])(\d+)()(F|H|f|h|ohm)?", v) or re.fullmatch(r"(\d+(?:\.\d+)?)([pnumkKMGUPN]?)()(R|r)?(F|H|f|h|ohm)?", v)
        if not m:
            return re.sub(r"^(\d+(?:\.\d+)?)M(?=[\d\W]|R|ohm|$)", r"\1MEGA", v).lower(), "", ""  # 10M 1% is not 10m 1%
        prefix = {"K": "k", "U": "u", "P": "p", "N": "n", "R": "", "r": ""}.get(m[2], m[2])
        return f"{float(m[1] + ('.' + m[3] if m[3] else '')):g}", prefix, "ohm" if m[4] or m[2] in ("R", "r") else (m[5] or "").lower()
    (na, pa, ua), (nb, pb, ub) = split(a), split(b)
    return (na, pa) == (nb, pb) and (ua == ub or not ua or not ub)


def compare(pj: Project, where: str, left: dict[str, dict], right: dict[str, dict], name: str, footprints: bool = True) -> None:
    """Same references, values, footprints, and do-not-fit marks on both sides."""
    def say(level: str, rule: str, items: list[str], text: str) -> None:
        if items:
            pj.add(level, rule, where, f"{len(items)} {text}: {', '.join(items[:12])}" + (f" and {len(items) - 12} more" if len(items) > 12 else ""))

    say("VIOLATION", "parts-missing", sorted(set(left) - set(right)), f"part(s) of the schematic are not in the {name}")
    say("VIOLATION", "parts-extra", sorted(set(right) - set(left)), f"part(s) of the {name} are not in the schematic")
    both = sorted(set(left) & set(right))
    say("VIOLATION", "value-differs", [f"{r} ({left[r]['value']} / {right[r]['value']})" for r in both if not same_value(left[r]["value"], right[r]["value"])], f"value(s) differ between schematic and {name}")
    if footprints:
        say("VIOLATION", "footprint-differs", [f"{r} ({left[r]['footprint']} / {right[r]['footprint']})" for r in both if left[r]["footprint"] and right[r]["footprint"] and left[r]["footprint"] != right[r]["footprint"]],
            f"footprint(s) differ between schematic and {name}")
    say("REVIEW", "dnp-differs", [r for r in both if left[r]["dnp"] != right[r]["dnp"]], f"do-not-fit mark(s) differ between schematic and {name}")


def owners(table: Path, boards: list[Path]) -> list[Path]:
    """The boards a parts list can belong to: the one it is named after, else the nearest in the folder tree."""
    named = [b for b in boards if re.search(rf"(?<![a-z0-9]){re.escape(b.stem.lower())}(?![a-z0-9])", table.name.lower())]
    if named:
        longest = max(len(b.stem) for b in named)
        named = [b for b in named if len(b.stem) == longest]
    steps = {b: len(b.parent.parts) + len(table.parent.parts) - 2 * len(os.path.commonprefix([b.parent.parts, table.parent.parts])) for b in named or boards}
    return [b for b, n in steps.items() if n == min(steps.values())]


def scan_board(pj: Project, pcb: Path, files: list[Path], netlists: list[Path]) -> dict[str, Any]:
    where = pj.rel(pcb)
    out: dict[str, Any] = {"board": where}
    pro = next((p for p in (pcb.with_suffix(".kicad_pro"), *(x for x in files if x.suffix == ".kicad_pro" and x.parent == pcb.parent and len([y for y in files if y.suffix == ".kicad_pro" and y.parent == pcb.parent]) == 1)) if p.is_file()), None)
    out["rules"] = check_rules(pj, pro, where)
    try:
        b = read_board(pcb)
    except (OSError, UnicodeError, ValueError, IndexError) as exc:
        pj.add("UNCHECKABLE", "unreadable", where, f"cannot be read: {exc}")
        return out
    out |= {"layers": b["layers"], "thickness_mm": b["thickness"], "copper_mm": b["copper"], "board_rev": b["rev"], "footprints": len(b["parts"])}
    if not b["copper"]:
        pj.add("MISSING", "no-stackup", where, "the board file holds no stackup: copper thickness and layer distances are unknown")
    for text in note_copper(b["notes"], b["copper"]):
        pj.add("REVIEW", "copper-note", where, text)
    if b["twice"]:
        pj.add("REVIEW", "duplicate-footprint", where, f"the same reference is on the board more than once: {', '.join(sorted(set(b['twice']))[:10])}")
    known = out["rules"].get("text_variables") or {}
    fill = lambda text: re.sub(r"\$\{([^{}]+)\}", lambda m: str(known.get(m[1], m[0])), text)
    for p in b["parts"].values():
        p["value"] = fill(p["value"])
    top = next((p for p in (pcb.with_suffix(".kicad_sch"), pro.with_suffix(".kicad_sch") if pro else pcb) if p.is_file() and p.suffix == ".kicad_sch"), None)
    if top is None:
        old = pcb.with_suffix(".sch").is_file()
        pj.add("MISSING", "no-schematic", where, "its schematic is in the format of KiCad 5 or older and was not read: open it in a newer KiCad and save it" if old else "no schematic with the name of this board")
        return out
    instances, parts = pj.tree(top)
    for p in parts.values():
        p["value"] = fill(p["value"])
    out |= {"sheets": instances, "parts": len(parts), "not_fitted": sorted(r for r, p in parts.items() if p["dnp"])}
    sch_rev = (pj.sheet(top) or {}).get("rev", "")
    bare_rev = lambda t: re.sub(r"^\s*(rev(ision)?|v)?[\s.:]*", "", t, flags=re.I).strip().lower()
    if sch_rev and b["rev"] and bare_rev(sch_rev) != bare_rev(b["rev"]):
        pj.add("REVIEW", "revision-differs", where, f"the schematic says revision {sch_rev}, the board {b['rev']}")
    for file in {i["file"] for i in instances}:
        for text in note_copper((pj.sheet(pj.root / file) or {"notes": []})["notes"], b["copper"]):
            pj.add("REVIEW", "copper-note", file, text)
    if top in pj.incomplete:  # half a schematic would make every other part look wrong
        pj.add("MISSING", "not-compared", where, "board, netlist, and parts list were not compared, because a sheet is missing or unreadable")
        out["part_list"] = parts
        return out
    on_board = {r: p for r, p in parts.items() if p["on_board"] and p["footprint"]}
    if bare := sorted(r for r, p in parts.items() if p["on_board"] and not p["footprint"] and not p["dnp"]):
        pj.add("REVIEW", "no-footprint", where, f"{len(bare)} part(s) have no footprint: {', '.join(bare[:10])}")
    compare(pj, where, on_board, {r: p for r, p in b["parts"].items() if r in on_board or (p["pads"] and not p["board_only"] and re.fullmatch(r"[A-Z]+\d+[A-Z]?", r) and not re.match(r"(H|MH|FID|TP|LOGO|G|KIT|NT|JP)\d", r))}, "board")
    chips = sorted(r for r in parts if re.match(r"(U|IC|Q|PS|M)\d", r))
    if blind := [r for r in chips if not re.search(r"https?://|\.pdf", parts[r]["datasheet"], re.I)]:
        pj.add("REVIEW", "no-datasheet", where, f"{len(blind)} of {len(chips)} chips and transistors name no datasheet: {', '.join(blind[:12])}")
    if loose := sorted({v for p in parts.values() for v in re.findall(r"\$\{(\w+)\}", p["value"] + p["footprint"]) if v not in (out["rules"].get("text_variables") or {})} - {"KICAD9_FOOTPRINT_DIR", "VALUE", "REFERENCE"}):
        pj.add("REVIEW", "text-variable", where, f"undefined variable(s): {', '.join(loose)}")
    matched = []
    for x in netlists:
        try:
            comps = {c.get("ref", ""): {"value": fill(c.findtext("value") or ""), "footprint": c.findtext("footprint") or "", "dnp": _xml_flag(c, "dnp")} for c in ET.parse(x).getroot().iter("comp")}
        except (OSError, ET.ParseError):
            pj.add("REVIEW", "unreadable", pj.rel(x), "not a KiCad XML netlist")
            continue
        if len(set(comps) & set(parts)) >= 0.5 * max(1, len(parts)):  # another board's netlist is not stale, it is another board's
            matched.append(pj.rel(x))
            compare(pj, pj.rel(x), parts, comps, "netlist (export it again)")
    out["netlists"] = matched
    for t in files:
        if t.suffix.lower() == ".csv" and re.search(r"bom|cpl|pos|placement|parts", t.name, re.I) and pcb in owners(t, [f for f in files if f.suffix == ".kicad_pcb"]):
            try:
                refs = {r for r in _extract_refs(t) if re.fullmatch(r"[A-Z]+\d+", r)}
            except (OSError, ValueError, UnicodeError, IndexError):
                continue
            want = {r for r, p in parts.items() if p["in_bom"] and not p["dnp"]}
            if refs and len(refs & want) >= 0.5 * len(want):
                lost, more = sorted(want - refs), sorted(refs - set(parts))
                if skip := sorted(r for r in refs & set(parts) if parts[r]["dnp"]):
                    pj.add("VIOLATION", "dnp-listed", pj.rel(t), f"{len(skip)} part(s) that must not be fitted are in the list without a mark: {', '.join(skip[:8])}")
                if lost or more:
                    pj.add("REVIEW", "table-differs", pj.rel(t), (f"{len(lost)} fitted part(s) are not listed: {', '.join(lost[:8])}" if lost else "") + ("; " if lost and more else "") + (f"{len(more)} listed part(s) are not in the schematic: {', '.join(more[:8])}" if more else ""))
    out["part_list"] = parts
    return out


def scan_schematic(pj: Project, top: Path) -> dict[str, Any]:
    """A project that has no board yet: its sheets, part numbers, and ERC settings."""
    pro = top.with_suffix(".kicad_pro")
    rules = check_rules(pj, pro if pro.is_file() else None, pj.rel(top))
    instances, parts = pj.tree(top)
    if bare := sorted(r for r, p in parts.items() if p["on_board"] and not p["footprint"] and not p["dnp"]):
        pj.add("REVIEW", "no-footprint", pj.rel(top), f"{len(bare)} part(s) have no footprint: {', '.join(bare[:10])}")
    return {"schematic": pj.rel(top), "rules": rules, "sheets": instances, "parts": len(parts), "part_list": parts}


def status_of(pj: Project, pcb: Path) -> tuple[str, str]:
    rel = pj.rel(pcb)
    if OLD_PATH.search(rel) or pcb.stem.startswith("baseline"):
        return "archive", "its path names a backup or an old version"
    if DERIVED.search(rel):
        return "derived", "its path names a panel or production output"
    if pcb.with_suffix(".kicad_pro").is_file() and pcb.with_suffix(".kicad_sch").is_file():
        return "active", "project and schematic lie beside it"
    return "unknown", "no project or schematic of its name beside it"


def reading_list(pj: Project, files: list[Path], boards: list[dict[str, Any]], old: dict[str, Any]) -> list[dict[str, Any]]:
    """Everything a person or agent has to read before judging the board, with the marks of an earlier scan where the file is the same."""
    used = Counter(i["file"] for b in boards for i in b.get("sheets") or [])
    marks = {e.get("path"): e for e in old.get("reading_list") or [] if isinstance(e, dict)}
    out = []
    pdfs = {f.with_suffix("") for f in files if f.suffix.lower() == ".pdf"}
    for f in files:
        rel, kind = pj.rel(f), kind_of(f)
        if f.suffix.lower() == ".txt" and f.with_suffix("") in pdfs:  # the text of a datasheet that is listed already
            continue
        if OLD_PATH.search(rel) or f.stem.startswith("baseline") or kind not in ("schematic", "board", "design rules", "text", "document") or re.search(r"(^|/)(licen[cs]e|copying)", rel, re.I):
            continue
        if kind == "schematic":
            data = pj.sheet(f)
            what = f"sheet, used {used.get(rel, 0)} time(s), {len([s for s in data['symbols'] if not s['ref'].startswith('#')]) if data else '?'} symbols, {len(data['notes']) if data else 0} notes"
        else:
            what = {"board": "board layout", "design rules": "custom rules", "text": "text", "document": "document: found, not read by this tool"}[kind]
        digest = read_mark(f)
        before = marks.get(rel) or {}
        same = before.get("sha256") == digest
        out.append({"path": rel, "what": what, "sha256": digest, "read": (before.get("read") or False) if same else False, "notes": before.get("notes", "")} | ({"changed_since_read": True} if before.get("read") and not same else {}))
    return out


def mates(boards: list[dict[str, Any]]) -> list[str]:
    """Connector pairs of two boards that could plug together: same number of pins in the value or footprint. A hint, no proof."""
    def pins(p: dict) -> str | None:
        m = re.search(r"(\d+)x(\d+)", p["footprint"] + " " + p["value"]) or None
        return f"{int(m[1])}x{int(m[2])}" if m else None
    out = []
    for i, a in enumerate(boards):
        for b in boards[i + 1:]:
            left = {r: pins(p) for r, p in (a.get("part_list") or {}).items() if re.match(r"(J|P|CN|X)\d", r)}
            right = {r: pins(p) for r, p in (b.get("part_list") or {}).items() if re.match(r"(J|P|CN|X)\d", r)}
            out += [f"{Path(a['board']).stem} {r} and {Path(b['board']).stem} {s} ({n})" for r, n in left.items() for s, m in right.items() if n and n == m]
    return out


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder")
    ap.add_argument("--board", action="append", default=[], help="The board(s) that matter when the folder holds several")
    ap.add_argument("--all-boards", action="store_true", help="Every active board belongs to this job")
    ap.add_argument("--netlist", action="append", default=[], help="Netlist XML outside the folder to compare")
    ap.add_argument("--out", help="JSON report with the reading list; marks of an earlier run are kept")
    ap.add_argument("--md", help="The same as Markdown")
    ap.add_argument("--require-read", action="store_true", help="Exit 2 while an entry of the reading list is unread")
    args = ap.parse_args()
    root = Path(args.folder).resolve()
    if not root.is_dir():
        print(f"UNCHECKABLE: not a folder: {args.folder}")
        return 2
    pj = Project(root)
    old: dict[str, Any] = {}
    if args.out and Path(args.out).is_file():
        try:
            old = json.loads(Path(args.out).read_text(encoding="utf-8"))
            if not isinstance(old, dict) or "reading_list" not in old:
                raise ValueError("no reading list in it")
        except (OSError, ValueError) as exc:
            print(f"UNCHECKABLE: {args.out} exists and is not a report of this tool ({exc}); nothing was written")
            return 2
    files, skipped = inventory(root)
    own = {Path(x).resolve() for x in (args.out, args.md) if x}
    files = [f for f in files if f.resolve() not in own]
    kinds = Counter(kind_of(f) for f in files)
    for f in files:
        if kind_of(f) == "lock":
            pj.add("REVIEW", "open-in-kicad", pj.rel(f), "KiCad has this file open: do not write to it, and save there first")
        elif kind_of(f) == "archive":
            skipped.append(f"{pj.rel(f)} (archive, not opened)")
    pcbs = [f for f in files if f.suffix == ".kicad_pcb"]
    listed = [{"path": pj.rel(p), "status": status_of(pj, p)[0], "why": status_of(pj, p)[1]} for p in pcbs]
    if args.board:
        wanted = [(Path(x) if Path(x).is_absolute() else next((c for c in (root / x, Path(x)) if c.is_file()), root / x)).resolve() for x in args.board]
        for w in wanted:
            if not w.is_file():
                print(f"UNCHECKABLE: no such board: {w}")
                return 2
    else:
        wanted = [p for p, s in zip(pcbs, listed) if s["status"] == "active"] or [p for p, s in zip(pcbs, listed) if s["status"] == "unknown"]
        if len(wanted) > 1 and not args.all_boards:
            pj.add("MISSING", "which-board", ".", f"{len(wanted)} boards could be meant: {', '.join(pj.rel(p) for p in wanted)}; ask, then pass --board or --all-boards")
    plans = [p.with_suffix(".kicad_sch") for p in files if p.suffix == ".kicad_pro" and p.with_suffix(".kicad_sch").is_file() and not OLD_PATH.search(pj.rel(p))] if not wanted else []
    if len(plans) == 1 and not pcbs:
        pj.add("REVIEW", "no-board-yet", pj.rel(plans[0]), "there is a schematic and no board: only the schematic was scanned")
    elif not wanted:
        pj.add("MISSING", "no-board", ".", "no .kicad_pcb that could be reviewed" + ("" if not pcbs else " (only archived or derived ones)"))
    netlists = [f for f in files if f.suffix == ".xml" and not f.stem.startswith("baseline") and not OLD_PATH.search(pj.rel(f)) and "<export" in f.read_text(encoding="utf-8", errors="replace")[:400]] + [Path(x).resolve() for x in args.netlist]
    boards = [scan_board(pj, p, files, netlists) for p in wanted]
    drafts = [scan_schematic(pj, plans[0])] if len(plans) == 1 and not pcbs else []
    reached = {i["file"] for b in boards + drafts for i in b.get("sheets") or []}
    if boards or drafts:
        for f in files:
            if f.suffix == ".kicad_sch" and pj.rel(f) not in reached and not OLD_PATH.search(pj.rel(f)):
                other = f.with_suffix(".kicad_pcb").is_file()
                pj.add("REVIEW", "sheet-unused", pj.rel(f), "belongs to another board in this folder" if other else "no board reviewed here uses this sheet")
    for f in files:
        if f.suffix in (".sch", ".brd") and not OLD_PATH.search(pj.rel(f)):
            pj.add("REVIEW", "old-format", pj.rel(f), "not read: a file of an older or other tool")
    by_name: dict[str, list[Path]] = defaultdict(list)
    for f in files:
        if f.suffix in (".kicad_sch", ".kicad_pcb"):
            by_name[f.name].append(f)
    for name, same in by_name.items():
        if len(same) > 1:
            equal = len({sha(f) for f in same}) == 1
            pj.add("INFO" if equal else "REVIEW", "same-name", name, f"{len(same)} files of this name, {'identical' if equal else 'with different content'}: {', '.join(pj.rel(f) for f in same[:5])}")
    todo = reading_list(pj, files, boards + drafts, old)
    partly = [e for e in todo if isinstance(e["read"], str) and e["what"].startswith("document") and re.search(r"\d", e["read"])]  # "pages 3-17 of 37"
    unread = [e for e in todo if e["read"] is not True and e not in partly]
    hints = mates(boards)
    order = {"VIOLATION": 0, "UNCHECKABLE": 1, "MISSING": 2, "REVIEW": 3, "INFO": 4}
    pj.findings.sort(key=lambda f: order[f["level"]])
    levels = {f["level"] for f in pj.findings}
    rc = 1 if "VIOLATION" in levels else 2 if levels & {"UNCHECKABLE", "MISSING"} or (args.require_read and unread) else 0

    print(f"FILES {len(files)}: " + ", ".join(f"{n} {k}" for k, n in kinds.most_common()))
    for s in listed:
        print(f"BOARD {s['path']}: {s['status']} ({s['why']})")
    for b in boards:
        off = (b["rules"].get("off") or {}).get("DRC") or {}
        print(f"REVIEWED {b['board']}: {b.get('layers', '?')} layers, {b.get('parts', '?')} parts ({len(b.get('not_fitted') or [])} not fitted), {len(b.get('sheets') or [])} sheet use(s), "
              f"{len(b['rules'].get('net_classes') or [])} net class(es), {b['rules'].get('custom_rules', 0)} custom rule(s), {len(off.get('ignored') or [])} DRC rule(s) ignored")
        for i in b.get("sheets") or []:
            print(f"    {i['name']}  {i['file']}  {i['parts']} parts, {i['notes']} notes")
    for b in drafts:
        print(f"REVIEWED {b['schematic']}: no board yet, {b['parts']} parts, {len(b['sheets'])} sheet use(s)")
    for f in pj.findings:
        print(f"{f['level']:<11} [{f['rule']}] {f['where']}: {f['text']}")
    if hints:
        print(f"HINT could plug together (check with pcb_audit.py board-mate): {'; '.join(hints[:8])}")
    if skipped:
        print(f"SKIPPED {len(skipped)}: {', '.join(skipped[:10])}")
    print(f"TO READ {len(unread)} of {len(todo)}: {', '.join(e['path'] + (' (changed since it was read)' if e.get('changed_since_read') else '') for e in unread[:15])}" + (f" and {len(unread) - 15} more" if len(unread) > 15 else ""))
    if partly:
        print(f"PARTLY READ {len(partly)}: {', '.join(e['path'] + ' (' + e['read'] + ')' for e in partly[:10])}")
    count = Counter(f["level"] for f in pj.findings)
    print(f"SCAN VERDICT (rc={rc}): {count['VIOLATION']} contradiction(s), {count['UNCHECKABLE'] + count['MISSING']} gap(s), {count['REVIEW']} to review. This is about the files, not about the circuit.")

    report = {"tool": "project_scan", "verdict": rc, "folder": root.name, "files": dict(kinds), "boards_found": listed, "boards": boards, "schematics": drafts, "findings": pj.findings, "mate_hints": hints, "skipped": skipped, "reading_list": todo}
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    if args.md:
        lines = [f"# Intake: {root.name}", "", f"Exit code {rc}. About the files, not about the circuit.", "", "## Boards", ""]
        lines += [f"- `{s['path']}`: {s['status']} ({s['why']})" for s in listed]
        for b in boards:
            lines += ["", f"### {b['board']}", "", "| Sheet | File | Parts | Notes |", "|---|---|---|---|"] + [f"| {i['name']} | {i['file']} | {i['parts']} | {i['notes']} |" for i in b.get("sheets") or []]
        lines += ["", "## Findings", ""] + [f"- **{f['level']}** {f['rule']} `{f['where']}`: {f['text']}" for f in pj.findings]
        lines += ["", "## To read", ""] + [f"- [{'x' if e['read'] is True else '~' if e in partly else ' '}] `{e['path']}` {e['what']}" + (f": {e['notes']}" if e["notes"] else "") for e in todo]
        Path(args.md).parent.mkdir(parents=True, exist_ok=True)
        Path(args.md).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
