#!/usr/bin/env python3
"""Pin ledger and change ledger: nothing on a board stays unread, and nothing changes unnoticed (stdlib only).

  ledger.py draft netlist.xml --out design/ledger.json                       one entry per pin of every chip, transistor, diode, and connector
  ledger.py check design/ledger.json netlist.xml [--texts design/datasheets] [--graph design/board-graph.json]
  ledger.py text datasheet.pdf [--out design/datasheets/PART.txt]            the text of a PDF, to search and to quote from
  ledger.py diff old.xml new.xml [--plan design/change-plan.json]            what a revision really changed, pin by pin

Ledger entry of a pin: "status" ok, wrong, na, or open; "rule" says what the datasheet asks; "quote" and "page" prove it. When the
net of a pin or a part beside it changes, the entry is open again by itself. A part wired like another one may say "same_as": "Q2";
that claim is checked. "facts" of a part hold datasheet numbers: {"name": "vin_max", "value": 80, "page": 5, "quote": "VIN ... 80 V"}.
Quotes are looked up in <texts>/<datasheet or value>.txt, or in the .pdf of that name (pdftotext, or PDFKit on a Mac), and a fact
must contain its number. In a table quote the whole row with its label: a number from the row below is in the text too. With --graph every limit of the board graph is compared with its fact.
Plan: {"changes": [{"id": "1", "why": "...", "pins": ["U4.12"], "parts": ["R7"], "nets": ["VBAT"]}]}; * is allowed.
Exit codes: 0 complete and consistent | 1 a wrong pin, a false quote, or an unplanned or forgotten change | 2 entries are open or missing.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from netlist_rules import GROUND, Uncheckable, _xml_flag, short

READ_REF = re.compile(r"(U|IC|Q|D|K|J|P|CN|X|Y|T|PS|M|RN|DA)\d")
STATES = ("ok", "wrong", "na", "open")
QUIET = re.compile(r"[\s\u00a0\u2009\u202f]+")


class Nets:
    """A KiCad XML netlist as pins, parts, and the neighbours of each pin."""

    def __init__(self, path: str) -> None:
        try:
            root = ET.parse(path).getroot()
        except (OSError, ET.ParseError) as exc:
            raise Uncheckable(f"cannot read netlist {path}: {exc}") from exc
        self.part: dict[str, dict[str, Any]] = {}
        for c in root.iter("comp"):
            sheet = c.find("sheetpath")
            ids = (c.findtext("tstamps") or c.findtext("tstamp") or "").split()
            self.part[c.get("ref", "")] = {"value": c.findtext("value") or "", "footprint": c.findtext("footprint") or "", "datasheet": (c.findtext("datasheet") or "").strip("~ "),
                                           "dnp": _xml_flag(c, "dnp"), "id": (sheet.get("tstamps", "") if sheet is not None else "") + ids[0] if ids else ""}
        self.net: dict[str, list[tuple[str, str]]] = {}
        self.pin: dict[tuple[str, str], tuple[str, str]] = {}  # (ref, pad) -> (net, pin name)
        for n in root.iter("net"):
            rows = [(d.get("ref", ""), d.get("pin", "")) for d in n.iter("node")]
            self.net[n.get("name") or ""] = rows
            for d in n.iter("node"):
                self.pin[d.get("ref", ""), d.get("pin", "")] = (n.get("name") or "", d.get("pinfunction") or "")
        if not self.part or not self.pin:
            raise Uncheckable(f"{path} holds no parts or nets; is it a KiCad XML netlist?")

    def pads(self, ref: str) -> list[str]:
        return sorted((p for r, p in self.pin if r == ref), key=lambda p: (len(p), p))

    def beside(self, ref: str, pad: str, named: bool = True) -> str:
        """What the pin is joined to. Ground and nets of more than 20 pins count by name: their members change all the time."""
        net = self.pin[ref, pad][0]
        rows = self.net[net]
        if net.lower().startswith("unconnected"):
            return "nothing"
        if GROUND.match(short(net)) or len(rows) > 20:
            return short(net)
        show = lambda r, p: f"{r}.{p}={self.part.get(r, {}).get('value', '?')}" + ("(not fitted)" if self.part.get(r, {}).get("dnp") else "") if named else f"{re.sub(r'[0-9].*', '', r)}={self.part.get(r, {}).get('value', '?')}"
        return ", ".join(sorted(show(r, p) for r, p in rows if (r, p) != (ref, pad))) or "nothing"


def draft(nets: Nets) -> dict[str, Any]:
    parts: dict[str, Any] = {}
    for ref in sorted(nets.part, key=lambda r: (re.sub(r"\d.*", "", r), int(re.search(r"\d+", r)[0]) if re.search(r"\d+", r) else 0)):
        if READ_REF.match(ref) and nets.pads(ref):
            p = nets.part[ref]
            parts[ref] = {"value": p["value"], "footprint": p["footprint"], "datasheet": p["datasheet"], "facts": [],
                          "pins": {pad: {"name": nets.pin[ref, pad][1], "net": short(nets.pin[ref, pad][0]), "beside": nets.beside(ref, pad), "status": "open", "rule": "", "quote": "", "page": None} for pad in nets.pads(ref)}}
    return {"schema": 1, "parts": parts}


def plain(text: str) -> str:
    """Text without the differences that a PDF reader adds: spacing, dashes, signs, and ligatures."""
    for a, b in (("−", "-"), ("–", "-"), ("—", "-"), ("µ", "u"), ("μ", "u"), ("Ω", "ohm"), ("Ω", "ohm"), ("ﬁ", "fi"), ("ﬂ", "fl"), ("’", "'"), ("“", '"'), ("”", '"')):
        text = text.replace(a, b)
    return QUIET.sub("", text).lower()


MAC_PDF = 'ObjC.import("PDFKit"); function run(a) { const d = $.PDFDocument.alloc.initWithURL($.NSURL.fileURLWithPath(a[0])); return d.isNil() ? "" : ObjC.unwrap(d.string) }'


def pdf_text(pdf: Path) -> str:
    """Text of a PDF through pdftotext, or through PDFKit on a Mac; '' when neither is there."""
    if tool := shutil.which("pdftotext"):
        cmd = [tool, "-layout", str(pdf), "-"]
    elif tool := shutil.which("osascript"):
        cmd = [tool, "-l", "JavaScript", "-e", MAC_PDF, str(pdf.resolve())]
    else:
        return ""
    try:
        return subprocess.run(cmd, capture_output=True, timeout=60).stdout.decode("utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return ""


class Texts:
    def __init__(self, folder: str | None) -> None:
        self.folder = Path(folder) if folder else None
        self.cache: dict[str, str | None] = {}

    def of(self, entry: dict[str, Any]) -> str | None:
        """Plain text of the datasheet of a part, or None when no readable copy is there."""
        if self.folder is None:
            return None
        sheet = str(entry.get("datasheet") or "")
        for stem in dict.fromkeys(x for x in (Path(sheet.split("?")[0]).stem, str(entry.get("value") or "")) if x):
            if stem not in self.cache:
                self.cache[stem] = self._load(stem)
            if self.cache[stem]:
                return self.cache[stem]
        return None

    def _load(self, stem: str) -> str | None:
        safe = re.sub(r"[^\w.+-]", "_", stem)
        txt, pdf = self.folder / f"{safe}.txt", self.folder / f"{safe}.pdf"
        if txt.is_file():
            return plain(txt.read_text(encoding="utf-8", errors="replace"))
        return plain(pdf_text(pdf)) or None if pdf.is_file() else None


def has_quote(quote: str, text: str) -> bool:
    """Every piece of the quote, split at '...', occurs in the text in this order."""
    at = 0
    pieces = [plain(x) for x in re.split(r"\.\.\.|…", quote)]
    for piece in (x for x in pieces if x):
        at = text.find(piece, at)
        if at < 0:
            return False
        at += len(piece)
    return any(pieces)


def has_number(value: Any, quote: str) -> bool:
    """The number of a fact stands in its quote, also when one is in mV and the other in V."""
    want = [float(v) for v in (value if isinstance(value, list) else [value]) if isinstance(v, (int, float))]
    got = [float(x) for x in re.findall(r"(?<![\d.])\d+(?:\.\d+)?", quote.replace(",", "."))]
    return bool(want) and all(any(abs(abs(w) - g * k) <= 1e-6 * max(1e-12, abs(w)) for g in got for k in (1, 1e3, 1e-3, 1e6, 1e-6)) for w in want)


def check(data: dict[str, Any], nets: Nets, texts: Texts, graph: dict[str, Any] | None) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    entries = data.get("parts")
    if not isinstance(entries, dict) or not entries:
        raise Uncheckable("the ledger holds no parts; start with 'draft'")
    want = draft(nets)["parts"]
    for ref in sorted(set(entries) - set(want)):
        out.append(("MISSING", "part-gone", f"{ref} is in the ledger and no longer in the netlist"))
    opened: dict[str, list[str]] = defaultdict(list)
    moved: dict[str, list[str]] = defaultdict(list)
    bare: dict[str, list[str]] = defaultdict(list)
    unproved: dict[str, list[str]] = defaultdict(list)
    unread = quotes = 0
    for ref, now in want.items():
        e = entries.get(ref)
        if not isinstance(e, dict):
            out.append(("MISSING", "part-new", f"{ref} ({now['value']}) is not in the ledger"))
            continue
        if (e.get("value"), e.get("footprint")) != (now["value"], now["footprint"]):
            out.append(("MISSING", "part-changed", f"{ref} was read as {e.get('value')} in {e.get('footprint')} and is now {now['value']} in {now['footprint']}"))
            continue
        text = texts.of(e)
        if twin := e.get("same_as"):
            out += compare_twin(nets, ref, str(twin), entries)
            continue
        for fact in e.get("facts") or []:
            tag = f"{ref} {fact.get('name')} = {fact.get('value')}"
            if not fact.get("quote"):
                out.append(("MISSING", "fact-without-quote", f"{tag} has no quote"))
            elif not has_number(fact.get("value"), str(fact["quote"])):
                out.append(("VIOLATION", "fact-not-in-quote", f"{tag} does not stand in its own quote '{str(fact['quote'])[:80]}'"))
            elif text is None:
                unread += 1
            elif not has_quote(str(fact["quote"]), text):
                out.append(("VIOLATION", "false-quote", f"{tag}: '{str(fact['quote'])[:80]}' is not in the datasheet text"))
            else:
                quotes += 1
        for pad, row in now["pins"].items():
            p = (e.get("pins") or {}).get(pad)
            at = f"{pad} ({row['name'] or '-'})"
            state = p.get("status") if isinstance(p, dict) else "open"
            if state not in STATES:
                out.append(("MISSING", "bad-status", f"{ref}.{at}: status must be one of {', '.join(STATES)}"))
            elif state == "open":
                opened[ref].append(at)
            elif (p.get("net"), p.get("beside")) != (row["net"], row["beside"]):
                moved[ref].append(f"{at} was '{p.get('net')}: {str(p.get('beside'))[:70]}', is '{row['net']}: {row['beside'][:70]}'")
            elif state == "wrong":
                out.append(("VIOLATION", "wrong-pin", f"{ref}.{at} on {row['net']}: {p.get('rule') or 'no reason given'}"))
            elif not str(p.get("rule") or "").strip():
                bare[ref].append(at)
            elif p.get("quote"):
                if text is None:
                    unread += 1
                elif not has_quote(str(p["quote"]), text):
                    out.append(("VIOLATION", "false-quote", f"{ref}.{at}: '{str(p['quote'])[:80]}' is not in the datasheet text"))
                else:
                    quotes += 1
            elif state == "ok" and re.match(r"(U|IC|PS)\d", ref):
                unproved[ref].append(at)
    cut = lambda items: ", ".join(items[:8]) + (f" and {len(items) - 8} more" if len(items) > 8 else "")
    out += [("MISSING", "pins-open", f"{r} ({want[r]['value']}): {len(v)} of {len(want[r]['pins'])} pin(s) not read: {cut(v)}") for r, v in opened.items()]
    out += [("MISSING", "pins-changed", f"{r}: read again, the circuit beside it changed: {'; '.join(v[:4])}" + (f" and {len(v) - 4} more" if len(v) > 4 else "")) for r, v in moved.items()]
    out += [("MISSING", "no-reason", f"{r}: marked as done without saying what the pin needs: {cut(v)}") for r, v in bare.items()]
    if unproved:
        out.append(("REVIEW", "no-quote", f"{sum(map(len, unproved.values()))} chip pin(s) have a reason but no datasheet quote: {'; '.join(f'{r} {cut(v)}' for r, v in list(unproved.items())[:4])}"))
    if unread:
        out.append(("REVIEW", "quotes-not-checked", f"{unread} quote(s) could not be looked up: put the datasheet as <name>.txt or .pdf into --texts"))
    if quotes:
        out.append(("INFO", "quotes", f"{quotes} quote(s) found in the datasheet text"))
    if graph is not None:
        out += compare_graph(entries, graph)
    return out


def compare_twin(nets: Nets, ref: str, twin: str, entries: dict[str, Any]) -> list[tuple[str, str, str]]:
    """'same_as' holds when both are the same part and every pin meets the same kinds of neighbours."""
    if twin not in nets.part or twin == ref or (entries.get(twin) or {}).get("same_as"):
        return [("MISSING", "same-as", f"{ref}: same_as must name another part that was read itself, not {twin}")]
    if (nets.part[ref]["value"], nets.part[ref]["footprint"]) != (nets.part[twin]["value"], nets.part[twin]["footprint"]):
        return [("VIOLATION", "same-as", f"{ref} and {twin} are different parts")]
    diff = [pad for pad in nets.pads(ref) if (twin, pad) not in nets.pin or (nets.pin[ref, pad][0] != nets.pin[twin, pad][0] and nets.beside(ref, pad, False) != nets.beside(twin, pad, False))]
    return [("VIOLATION", "same-as", f"{ref} is not wired like {twin}: pad {', '.join(f'{p} ({nets.beside(ref, p, False)[:60]} / {nets.beside(twin, p, False)[:60] if (twin, p) in nets.pin else chr(45)})' for p in diff[:4])}")] if diff else []


def compare_graph(entries: dict[str, Any], graph: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Limits the calculations use against the quoted facts."""
    out, blank, seen = [], [], 0
    for ref, node in (graph.get("nodes") or {}).items():
        e = entries.get(ref) or {}
        facts = {f.get("name"): f.get("value") for f in ((entries.get(str(e.get("same_as"))) or e).get("facts") or [])}
        for name, val in (node.get("limits") or {}).items() if isinstance(node, dict) else ():
            if name not in facts:
                blank.append(f"{ref}.{name}")
            elif facts[name] != val:
                out.append(("VIOLATION", "limit-differs", f"{ref}.{name}: the board graph calculates with {val}, the quoted fact is {facts[name]}"))
            else:
                seen += 1
    loose = []
    for ref, node in (graph.get("nodes") or {}).items():
        for key, spec in ((node.get("pin_specs") or {}) if isinstance(node, dict) else {}).items():
            if isinstance(spec, dict) and spec.get("five_v_tolerant"):
                row = next((p for pad, p in ((entries.get(ref) or {}).get("pins") or {}).items() if key in (pad, p.get("name"))), {})
                if re.search(r"(?<![A-Z])TT_?[a-z]*\b", str(row.get("quote") or "")):
                    out.append(("VIOLATION", "not-tolerant", f"{ref}.{key}: the graph calls it 5 V tolerant, its quote says TT ('{str(row['quote'])[:60]}')"))
                elif not row.get("quote"):
                    loose.append(f"{ref}.{key}")
    if loose:
        out.append(("REVIEW", "tolerance-without-quote", f"{len(loose)} pin(s) count as 5 V tolerant without a datasheet quote: {', '.join(loose[:10])}"))
    if blank:
        out.append(("REVIEW", "limits-without-quote", f"{len(blank)} of {len(blank) + seen} limits in the board graph have no quoted fact: {', '.join(blank[:10])}"))
    return out


def diff(old: Nets, new: Nets, plan: dict[str, Any] | None) -> list[tuple[str, str, str]]:
    """Differences by pins that are joined, so a renamed net or a renumbered part is not mistaken for a new circuit."""
    by_id = {p["id"]: r for r, p in new.part.items() if p["id"]}
    now = {r: by_id[p["id"]] if p["id"] in by_id and r not in new.part else r for r, p in old.part.items()}
    out: list[tuple[str, str, str]] = []
    found: list[tuple[str, set[str], set[str], set[str]]] = []  # text, parts, pins, nets

    def note(text: str, parts: set[str], pins: set[str] = frozenset(), nets: set[str] = frozenset()) -> None:
        found.append((text, set(parts), set(pins), {short(n) for n in nets}))

    for r, s in sorted(now.items()):
        if s not in new.part:
            note(f"{r} ({old.part[r]['value']}) removed", {r})
            continue
        if r != s:
            out.append(("INFO", "renumbered", f"{r} is now {s}"))
        for key, name in (("value", "value"), ("footprint", "footprint"), ("dnp", "not fitted")):
            if old.part[r][key] != new.part[s][key]:
                note(f"{s} {name}: {old.part[r][key]} -> {new.part[s][key]}", {r, s})
    for s in sorted(set(new.part) - set(now.values())):
        note(f"{s} ({new.part[s]['value']}) added", {s})
    was = {n: {(now[r], p) for r, p in rows if r in now} for n, rows in old.net.items()}
    home = {pin: n for n, rows in was.items() for pin in rows}
    shared = {n: Counter(home[x] for x in rows if x in home) for n, rows in new.net.items()}
    heir = {o: max((n for n in shared if shared[n][o]), key=lambda n: (shared[n][o], o == n, n), default=None) for o in was}  # a net cut in two lives on in one piece
    for n, rows in sorted(new.net.items()):  # each new net against the old net it continues
        mine = [o for o in shared[n] if heir[o] == n]
        main = max(mine, key=lambda o: (shared[n][o], o == n, o)) if mine else None  # on a tie the net that kept its name
        if main and not short(n).lower().startswith(("net-(", "unconnected-")) and short(main) != short(n) and not short(main).lower().startswith(("net-(", "unconnected-")):
            if set(rows) == {x for x in was[main] if x[0] in new.part}:
                out.append(("INFO", "renamed", f"net {short(main)} is now {short(n)}, same pins"))
        for r, p in sorted(rows):
            before = home.get((r, p))
            if before is None or before == main:
                continue
            note(f"{r}.{p} ({new.pin[r, p][1] or '-'}) moved from {short(before)} to {short(n)}", {r}, {f"{r}.{p}"}, {before, n})
    gone = [(r, p) for (r, p) in home if r in new.part and (r, p) not in new.pin]
    for r, p in sorted(gone):
        note(f"{r}.{p} no longer exists", {r}, {f"{r}.{p}"})
    for (r, p) in sorted(new.pin):
        if r in now.values() and (r, p) not in home and r in {now[x] for x in old.part}:
            note(f"{r}.{p} ({new.pin[r, p][1] or '-'}) is new, on {short(new.pin[r, p][0])}", {r}, {f"{r}.{p}"}, {new.pin[r, p][0]})

    if plan is None:
        return out + [("MISSING" if found else "INFO", "change", t) for t, *_ in found]
    items = plan.get("changes")
    if not isinstance(items, list) or any(not isinstance(i, dict) or not i.get("why") for i in items):
        raise Uncheckable("the plan needs 'changes', each with a 'why' and pins, parts, or nets")
    hit = lambda pats, names: any(fnmatch.fnmatchcase(n, str(pat)) for pat in pats or [] for n in names)
    done: set[int] = set()
    for text, parts, pins, names in found:
        mine = {k for k, i in enumerate(items) if hit(i.get("pins"), pins) or hit(i.get("parts"), parts) or hit(i.get("nets"), names)}
        done |= mine
        out.append(("INFO", "planned", f"{text} [{', '.join(str(items[k].get('id', k + 1)) for k in sorted(mine))}]") if mine else ("VIOLATION", "unplanned", f"{text}, and no planned change covers it"))
    for k, i in enumerate(items):
        if k not in done:
            out.append(("VIOLATION", "not-done", f"planned change {i.get('id', k + 1)} ({str(i['why'])[:80]}) is not in the new netlist"))
    return out


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("draft", help="Write an empty ledger for a netlist")
    p.add_argument("netlist")
    p.add_argument("--out", required=True)
    p = sub.add_parser("check", help="What is still open, changed, or wrong")
    p.add_argument("ledger")
    p.add_argument("netlist")
    p.add_argument("--texts", help="Folder with datasheets as .txt or .pdf")
    p.add_argument("--graph", help="board-graph.json whose limits must match the facts")
    p = sub.add_parser("text", help="Text of a PDF")
    p.add_argument("pdf")
    p.add_argument("--out")
    p = sub.add_parser("diff", help="Changes between two netlists")
    p.add_argument("old")
    p.add_argument("new")
    p.add_argument("--plan")
    args = ap.parse_args()
    load = lambda path: json.loads(Path(path).read_text(encoding="utf-8"))
    try:
        if args.cmd == "draft":
            if Path(args.out).exists():
                raise Uncheckable(f"{args.out} exists; it holds work, so it is not overwritten")
            data = draft(Nets(args.netlist))
            Path(args.out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out).write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
            print(f"LEDGER {args.out}: {len(data['parts'])} part(s), {sum(len(p['pins']) for p in data['parts'].values())} pin(s) to read")
            return 0
        if args.cmd == "text":
            text = pdf_text(Path(args.pdf)) if Path(args.pdf).is_file() else ""
            if len(re.findall(r"[A-Za-z]{3,}", text)) < 20:
                raise Uncheckable(f"no readable text in {args.pdf}: a scan, a wrong path, or no pdftotext (on a Mac PDFKit is used)")
            Path(args.out).write_text(text, encoding="utf-8") if args.out else print(text)
            return 0
        if args.cmd == "check":
            if args.texts and not Path(args.texts).is_dir():
                raise Uncheckable(f"--texts is not a folder: {args.texts}")
            data, nets = load(args.ledger), Nets(args.netlist)
            rows = check(data, nets, Texts(args.texts), load(args.graph) if args.graph else None)
            pins = [p for e in data["parts"].values() for p in (e.get("pins") or {}).values()]
            tail = f"{len(data['parts'])} part(s), {sum(1 for p in pins if p.get('status') in ('ok', 'wrong', 'na'))} of {len(pins)} pin(s) read"
        else:
            rows = diff(Nets(args.old), Nets(args.new), load(args.plan) if args.plan else None)
            tail = f"{sum(1 for r in rows if r[1] in ('change', 'planned', 'unplanned'))} change(s)" + ("" if args.plan else ", no plan given")
    except (Uncheckable, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"UNCHECKABLE: {exc}")
        return 2
    order = {"VIOLATION": 0, "MISSING": 1, "REVIEW": 2, "INFO": 3}
    for level, rule, text in sorted(rows, key=lambda r: order[r[0]]):
        print(f"{level:<10} [{rule}] {text}")
    levels = Counter(r[0] for r in rows)
    rc = 1 if levels["VIOLATION"] else 2 if levels["MISSING"] else 0
    print(f"LEDGER VERDICT (rc={rc}): {tail} | {levels['VIOLATION']} violation(s), {levels['MISSING']} open, {levels['REVIEW']} to review")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
