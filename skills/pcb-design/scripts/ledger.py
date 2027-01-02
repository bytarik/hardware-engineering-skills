#!/usr/bin/env python3
"""Pin ledger and change ledger: nothing on a board stays unread, and nothing changes unnoticed (stdlib only).

  ledger.py draft netlist.xml --out design/ledger.json                       one entry per pin of every chip, transistor, diode, and connector
  ledger.py check design/ledger.json netlist.xml [--texts design/datasheets] [--graph design/board-graph.json]
  ledger.py text datasheet.pdf [--out design/datasheets/PART.txt]            the text of a PDF, to search and to quote from
  ledger.py accept design/ledger.json netlist.xml U4.12 U4.13 --because "..."  these reopened pins were read again
  ledger.py diff old.xml new.xml [--plan design/change-plan.json]            what a revision really changed, pin by pin

Ledger entry of a pin: "status" ok, wrong, na, or open; "rule" says what the datasheet asks; "quote" and "page" prove it; "source" names another document than the datasheet of the part. When the
net of a pin or a part beside it changes, the entry is open again by itself. A part wired like another one may say "same_as": "Q2";
that claim is checked. "facts" of a part hold datasheet numbers: {"name": "vin_max", "value": 80, "page": 5, "quote": "VIN ... 80 V"}.
Quotes are looked up in <texts>/<datasheet or value>.txt, or in the .pdf of that name (pdftotext, or PDFKit on a Mac), and a fact
must contain its number. In a table quote the whole row with its label: a number from the row below is in the text too. With --graph every limit of the board graph is compared with its fact.
Plan: {"changes": [{"id": "1", "why": "...", "pins": ["U4.12"], "parts": ["R7"], "nets": ["VBAT"], "expect": {"R7": "10k", "R7.2": "GND"}}]};
* is allowed in pins, parts, and nets. "expect" says which value a part must have and on which net a pin must be.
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
from bisect import bisect_right
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from netlist_rules import GROUND, Uncheckable, _xml_flag, part_kind, read_xml, short

READ_REF = re.compile(r"(U|IC|Q|D|K|J|P|CN|X|Y|T|PS|M|RN|DA)\d")
STATES = ("ok", "wrong", "na", "open")
QUIET = re.compile(r"[\s\u00a0\u2009\u202f]+")


class Nets:
    """A KiCad XML netlist as pins, parts, and the neighbours of each pin."""

    def __init__(self, path: str) -> None:
        try:
            root = read_xml(path)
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

    def kind(self, ref: str) -> str:
        p = self.part.get(ref) or {"value": "", "footprint": ""}
        return part_kind(ref, p["value"], p["footprint"], "", [self.pin[ref, a][1] for a in self.pads(ref)])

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
        def onward(r: str) -> str:
            """Where a two-terminal part leads: a pull-up that became a pull-down is another circuit."""
            ends = {n for (q, _), (n, _) in self.pin.items() if q == r}
            return f" to {short(next(iter(ends - {net})))}" if len(ends) == 2 and self.kind(r) in ("R", "L", "C", "D", "F", "FB") else ""

        def pulled(r: str) -> str:
            """For a twin: a resistor to ground and one to the supply are different neighbours, two gate resistors are not."""
            far = onward(r)[4:]
            return f" to {far}" if GROUND.match(far) or re.match(r"\+|V(CC|DD|BAT|BUS|SYS|IN|PP|AA)|\d+V\d*(_|$)", far, re.I) else ""

        # for a twin the name of the pin counts without its channel: OUT1 and OUT2 of one driver are the same kind of neighbour, K and A are not
        two = lambda r: self.kind(r) in ("R", "L", "C", "F", "FB")  # either way round is the same
        show = lambda r, p: f"{r}.{p}={self.part.get(r, {}).get('value', '?')}" + onward(r) + ("(not fitted)" if self.part.get(r, {}).get("dnp") else "") if named else f"{re.sub(r'[0-9].*', '', r)}{'' if two(r) else '.' + (re.sub(r'[0-9]+', '', self.pin[r, p][1]) or p)}={self.part.get(r, {}).get('value', '?')}" + pulled(r) + ("(not fitted)" if self.part.get(r, {}).get("dnp") else "")
        return ", ".join(sorted(show(r, p) for r, p in rows if (r, p) != (ref, pad))) or "nothing"


def draft(nets: Nets) -> dict[str, Any]:
    parts: dict[str, Any] = {}
    for ref in sorted(nets.part, key=lambda r: (re.sub(r"\d.*", "", r), int(re.search(r"\d+", r)[0]) if re.search(r"\d+", r) else 0)):
        if (READ_REF.match(ref) or nets.kind(ref) in ("U", "Q", "D", "J")) and nets.pads(ref):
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


def readable(text: str, words: int = 20) -> bool:
    """A scanned PDF gives nothing, or a line of watermark on a page."""
    return len(re.findall(r"[A-Za-z]{3,}", text)) >= words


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
        text = txt.read_text(encoding="utf-8", errors="replace") if txt.is_file() else pdf_text(pdf) if pdf.is_file() else ""
        return plain(text) if readable(text, 5 if txt.is_file() else 20) else None  # a .txt may be a short extract made by hand


def has_quote(quote: str, text: str) -> bool:
    """Every piece of the quote, split at '...', occurs in the text in this order, each at most 400 characters after the one before."""
    pieces = [x for x in (plain(x) for x in re.split(r"\.\.\.|…", quote)) if x]
    if not pieces:
        return False
    found = lambda piece: [m.start() for m in re.finditer(f"(?={re.escape(piece)})", text)]
    ends = [at + len(pieces[0]) for at in found(pieces[0])]
    for piece in pieces[1:]:  # keep every place where the quote can go on, the first one may be a dead end
        after = []
        for at in found(piece):
            k = bisect_right(ends, at)
            if k and at - ends[k - 1] <= 400:  # a few table rows, not another chapter
                after.append(at + len(piece))
        ends = after
    return bool(ends)


def has_number(value: Any, quote: str, name: str = "") -> bool:
    """The number of a fact stands in its quote, with its sign, and in the unit its name promises (i_max_a 50 is not 50 uA)."""
    want = [float(v) for v in (value if isinstance(value, list) else [value]) if isinstance(v, (int, float))]
    scale = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3, "": 1.0, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9}
    unit = r"([pnuµμmkKMG]?)(V|A|W|F|Hz|H|s|S|J|C|Ω|Ω|[Oo]hms?)(?![A-Za-z])"
    text = QUIET.sub(" ", quote.replace(",", ".").replace("−", "-").replace("–", "-"))
    kind_of = lambda u: "ohm" if u and u.lower()[0] in "oΩΩω" else (u or "").lower()
    suffix = re.search(r"_(p|n|u|m|k|mega)?(v|a|w|f|hz|h|s|ohm|j|c|a2s)(_(min|max|typ))?$", name.lower())
    own_kind = suffix[2] if suffix and suffix[2] != "a2s" else ""
    got = [(float(m[2]), m[1] or "", m[3], kind_of(m[4])) for m in re.finditer(rf"((?<!\d)(?<!\d )[-±]|\+/-)?\s?(?<![\d.\w])(\d+(?:\.\d+)?)(?:\s?{unit})?", text)]
    column = {scale[p] for p, u in re.findall(rf"(?<![A-Za-z\d/°])(?<!\d\s){unit}", text) if not own_kind or kind_of(u) == own_kind}  # a table gives the unit once, at the end of the row
    mine = [scale[{"mega": "M", None: ""}.get(suffix[1], suffix[1])] if suffix else 1.0] if name else None  # the unit that the name of the fact promises

    def fits(w: float) -> bool:
        for num, sign, prefix, kind in got:
            if (w < 0 and not sign) or (kind and own_kind and kind != own_kind):
                continue  # 50 Hz is no current
            units = [scale[prefix]] if prefix is not None else sorted(column) or [*(mine or []), 1.0]  # without any unit: in that of the fact, or the plain one (0.725 ohm for 725 mohm)
            for own in mine or [1.0, 1e-3, 1e-6, 1e3, 1e6]:
                if any(abs(abs(w) * own - num * u) <= 1e-6 * max(1e-15, abs(w) * own) for u in units):
                    return True
        return False

    return bool(want) and all(fits(w) for w in want)


def check(data: dict[str, Any], nets: Nets, texts: Texts, graph: dict[str, Any] | None) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    entries = data.get("parts")
    if not isinstance(entries, dict) or not entries:
        raise Uncheckable("the ledger holds no parts; start with 'draft'")
    want = draft(nets)["parts"]
    for ref in sorted(set(entries) - set(want)):
        e = entries[ref]
        if ref in nets.part and isinstance(e, dict) and not e.get("pins") and e.get("facts"):  # an inductor, fuse, or resistor with quoted limits
            want[ref] = {"value": nets.part[ref]["value"], "footprint": nets.part[ref]["footprint"], "pins": {}}
            continue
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
        own = texts.of(e)
        where = lambda item: texts.of({"datasheet": item["source"]}) if item.get("source") else own  # an errata sheet, a reference manual
        if twin := e.get("same_as"):
            out += compare_twin(nets, ref, str(twin), entries)
            continue
        for fact in e.get("facts") or []:
            tag = f"{ref} {fact.get('name')} = {fact.get('value')}"
            text = where(fact)
            if not fact.get("quote"):
                out.append(("MISSING", "fact-without-quote", f"{tag} has no quote"))
            elif not has_number(fact.get("value"), str(fact["quote"]), str(fact.get("name") or "")):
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
                text = where(p)
                if text is None:
                    unread += 1
                elif not has_quote(str(p["quote"]), text):
                    out.append(("VIOLATION", "false-quote", f"{ref}.{at}: '{str(p['quote'])[:80]}' is not in the datasheet text"))
                else:
                    quotes += 1
            elif state == "ok" and nets.kind(ref) in ("U", "PS"):
                unproved[ref].append(at)
    cut = lambda items: ", ".join(items[:8]) + (f" and {len(items) - 8} more" if len(items) > 8 else "")
    out += [("MISSING", "pins-open", f"{r} ({want[r]['value']}): {len(v)} of {len(want[r]['pins'])} pin(s) not read: {cut(v)}") for r, v in opened.items()]
    out += [("MISSING", "pins-changed", f"{r}: read again, the circuit beside it changed: {'; '.join(v[:4])}" + (f" and {len(v) - 4} more" if len(v) > 4 else "")) for r, v in moved.items()]
    out += [("MISSING", "no-reason", f"{r}: marked as done without saying what the pin needs: {cut(v)}") for r, v in bare.items()]
    if unproved:
        out.append(("REVIEW", "no-quote", f"{sum(map(len, unproved.values()))} chip pin(s) have a reason but no datasheet quote: {'; '.join(f'{r} {cut(v)}' for r, v in list(unproved.items())[:4])}"))
    if unread:
        out.append(("MISSING", "quotes-not-checked", f"{unread} quote(s) could not be looked up: put the datasheet as <name>.txt or .pdf into --texts"))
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
    if set(nets.pads(ref)) != set(nets.pads(twin)):
        return [("VIOLATION", "same-as", f"{ref} and {twin} do not use the same pads")]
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
        e = entries.get(ref) or {}
        pins = (entries.get(str(e.get("same_as"))) or e).get("pins") or {}
        for key, spec in ((node.get("pin_specs") or {}) if isinstance(node, dict) else {}).items():
            if isinstance(spec, dict) and spec.get("five_v_tolerant"):
                row = next((p for pad, p in pins.items() if key == pad), None) or next((p for p in pins.values() if key.upper() in re.split(r"[/ ]", str(p.get("name")).upper())), {})
                quote = str(row.get("quote") or "")
                denied = re.search(r"\b(not|non)\b[^.;,]{0,20}(tolerant|5(\.\d)?\s?V)", quote, re.I)
                if denied or re.search(r"(?<![A-Za-z])T[TC](_\w+)?(?![A-Za-z])(?!\s*[=<>≤≥:])", quote):
                    out.append(("VIOLATION", "not-tolerant", f"{ref}.{key}: the graph calls it 5 V tolerant, its quote says otherwise ('{quote[:60]}')"))
                elif not re.search(r"(?<![A-Za-z])FT(_\w+|f|a)?(?![A-Za-z])|5(\.\d)?[\s-]?V|tolerant|independent of V", quote):
                    loose.append(f"{ref}.{key}")
    if loose:
        out.append(("MISSING", "tolerance-without-quote", f"{len(loose)} pin(s) count as 5 V tolerant and no quote says so: {', '.join(loose[:10])}"))
    if blank:
        out.append(("REVIEW", "limits-without-quote", f"{len(blank)} of {len(blank) + seen} limits in the board graph have no quoted fact: {', '.join(blank[:10])}"))
    return out


def diff(old: Nets, new: Nets, plan: dict[str, Any] | None) -> list[tuple[str, str, str]]:
    """Differences by pins that are joined, so a renamed net or a renumbered part is not mistaken for a new circuit."""
    by_id = {p["id"]: r for r, p in new.part.items() if p["id"]}
    now = {r: by_id[p["id"]] for r, p in old.part.items() if p["id"] in by_id}  # the same symbol, whatever its number is today
    taken = set(now.values())
    now |= {r: r if r in new.part and r not in taken else f"{r} (removed)" for r in old.part if r not in now}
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
        for pad in new.pads(s):
            if (r, pad) in old.pin and old.pin[r, pad][1] != new.pin[s, pad][1]:
                note(f"{s}.{pad} is called {new.pin[s, pad][1] or '-'} in the symbol, was {old.pin[r, pad][1] or '-'}", {s}, {f"{s}.{pad}"})
        for key, name in (("value", "value"), ("footprint", "footprint"), ("dnp", "not fitted")):
            if old.part[r][key] != new.part[s][key]:
                note(f"{s} {name}: {old.part[r][key]} -> {new.part[s][key]}", {r, s})
    for s in sorted(set(new.part) - set(now.values())):
        note(f"{s} ({new.part[s]['value']}) added, " + ", ".join(f"{p} on {short(new.pin[s, p][0])}" for p in new.pads(s)[:6]), {s})
    was = {n: {(now[r], p) for r, p in rows if now.get(r) in new.part} for n, rows in old.net.items()}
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
    used: set[tuple[int, str]] = set()
    for text, parts, pins, names in found:
        # naming a net covers a pin that moves between named nets, not one that moves from elsewhere onto a rail
        mine = {k for k, i in enumerate(items) if hit(i.get("pins"), pins) or hit(i.get("parts"), parts) or (names and all(hit(i.get("nets"), {n}) for n in names))}
        used |= {(k, str(pat)) for k in mine for key, have in (("pins", pins), ("parts", parts)) for pat in items[k].get(key) or [] if hit([pat], have)}
        done |= mine
        told = {str(k) for m in mine for k in items[m].get("expect") or {}}
        if mine and " added, " in text and not (told & parts and any(k.split(".")[0] in parts for k in told if "." in k)):
            out.append(("REVIEW", "value-not-planned", f"{text}: the plan does not say its value and nets ('expect'), so only you can tell whether this is right"))
        out.append(("INFO", "planned", f"{text} [{', '.join(str(items[k].get('id', k + 1)) for k in sorted(mine))}]") if mine else ("VIOLATION", "unplanned", f"{text}, and no planned change covers it"))
    for k, i in enumerate(items):
        for what, want in (i.get("expect") or {}).items():
            ref, _, pad = str(what).partition(".")
            got = short(new.pin[ref, pad][0]) if (ref, pad) in new.pin else new.part[ref]["value"] if not pad and ref in new.part else None
            if got is None or got != (short(str(want)) if pad else str(want)):
                out.append(("VIOLATION", "not-as-planned", f"change {i.get('id', k + 1)}: {what} should be {want} and is {got if got is not None else 'not there'}"))
        left = [str(pat) for key in ("pins", "parts") for pat in i.get(key) or [] if (k, str(pat)) not in used]
        if k in done and left:
            out.append(("VIOLATION", "not-done", f"planned change {i.get('id', k + 1)}: nothing happened to {', '.join(left)}"))
        if k not in done and not (i.get("layout") and not any(i.get(key) for key in ("pins", "parts", "nets", "expect"))):  # a change of copper alone is judged by pcb_audit.py layout-diff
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
    p = sub.add_parser("accept", help="Record that reopened pins were read again")
    p.add_argument("ledger")
    p.add_argument("netlist")
    p.add_argument("pins", nargs="+", help="REF.PAD; no wildcards, each pin is a decision")
    p.add_argument("--because", required=True, help="What the pin needs now; replaces its rule")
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
        if args.cmd == "accept":
            data, now = load(args.ledger), draft(Nets(args.netlist))["parts"]
            if len(args.because.strip()) < 10:
                raise Uncheckable("--because must say what the pin needs")
            for name in args.pins:
                ref, _, pad = name.partition(".")
                if pad not in (now.get(ref) or {}).get("pins", {}) or pad not in (data["parts"].get(ref) or {}).get("pins", {}):
                    raise Uncheckable(f"{name} is not in the netlist and the ledger; nothing was written")
                row = now[ref]["pins"][pad]
                data["parts"][ref]["pins"][pad].update(net=row["net"], beside=row["beside"], name=row["name"], status="ok", rule=args.because.strip())
            Path(args.ledger).write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
            print(f"ACCEPTED {len(args.pins)} pin(s): {', '.join(args.pins)}")
            return 0
        if args.cmd == "text":
            text = pdf_text(Path(args.pdf)) if Path(args.pdf).is_file() else ""
            if not readable(text):
                raise Uncheckable(f"no readable text in {args.pdf}: a scan, a wrong path, or no pdftotext (on a Mac PDFKit is used)")
            if args.out:
                Path(args.out).parent.mkdir(parents=True, exist_ok=True)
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
