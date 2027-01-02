#!/usr/bin/env python3
"""11-phase PCB design gate state machine and SHA-256 release manifest tool.

Uses Python 3.10+ standard library only.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterator

GATES: list[tuple[str, str]] = [
    ("phase0_requirements", "Requirements, safety/regulatory, export control & electrical net table"),
    ("phase1_parts", "Part selection, stock, lifecycle, errata & multi-region cost"),
    ("phase2_schematic_sim", "Schematic, netlist intent assertions & SPICE/single-fault sim"),
    ("phase3_stackup_rules", "Fab-named stackup and design-rule lock"),
    ("phase4_placement_mech", "Placement, proximity, screw/lug/antenna keepouts & vibration"),
    ("phase5_power_thermal", "GND integrity, thermal vias, islands/necks, current & thermals"),
    ("phase6_routing_physics", "Intentional routing order, Kelvin, sha256 lock & coupling"),
    ("phase7_emc_esd", "EMC 44-rule pre-screen, TVS surge path & HV milled slots"),
    ("phase8_adversarial_review", "Independent adversarial review, 2nd-model critique & mutation test"),
    ("phase9_fab_package", "Final DRC, SHA-256 manifest, CPL/BOM/DFT & fab EQ diff"),
    ("phase10_bench_bringup", "Virtual board (or NA) & bench first-power bring-up"),
]

GATE_IDS = [g for g, _ in GATES]
GATE_LABELS = dict(GATES)
SATISFIED_STATUSES = {"PASS", "NA"}
SELF_REVIEW_ALIASES = {
    "self", "me", "author", "designer", "same", "ai", "auto",
    "none", "n/a", "na", "tb" "d", "-", "unknown",
}

# Suffix-closed invalidation policy.
# If an MPN/part changed, use --change part; bom/stock_price are export/pricing refreshes only.
INVALIDATION_MAP: dict[str, list[str]] = {
    "requirements": GATE_IDS[:],
    "part": GATE_IDS[1:],
    "netlist": GATE_IDS[2:],
    "stackup": GATE_IDS[3:],
    "placement": GATE_IDS[4:],
    "power_thermal": GATE_IDS[5:],
    "routing": GATE_IDS[6:],
    "bom": ["phase9_fab_package", "phase10_bench_bringup"],
    "cpl": ["phase9_fab_package", "phase10_bench_bringup"],
    "browser_placement": ["phase9_fab_package", "phase10_bench_bringup"],
    "stock_price": ["phase9_fab_package", "phase10_bench_bringup"],
}

FAB_EXTS = {
    ".zip", ".gbr", ".gtl", ".gbl", ".gto", ".gbo", ".gts", ".gbs",
    ".drl", ".xln", ".tgz", ".odb", ".kicad_pcb", ".pcbdoc", ".epro",
}
# NA is permitted only on these gates; others require --force with --force-reason.
NA_ALLOWED = {"phase7_emc_esd", "phase10_bench_bringup"}

BOM_EXTS = {".csv", ".xlsx", ".tsv", ".xml", ".json"}
CPL_EXTS = {".csv", ".txt", ".pos", ".xlsx", ".tsv"}
BOM_RE = re.compile(r"(?:^|[._-])(bom|bill[_-]?of[_-]?materials|parts[_-]?list)(?:$|[._-])", re.IGNORECASE)
CPL_RE = re.compile(
    r"(?:^|[._-])(cpl|pos|pnp|pick[_-]?and[_-]?place|pickplace|centroid|position)(?:$|[._-])",
    re.IGNORECASE,
)
IPC2581_RE = re.compile(r"(?:^|[._-])(ipc[-_]?2581|odb)(?:$|[._-])", re.IGNORECASE)


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def now_stamp() -> str:
    return dt.datetime.now().astimezone().strftime("%Y%m%dT%H%M%S_%f")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
    except OSError as exc:
        print(f"ERROR: Could not read file ({path}): {exc}", file=sys.stderr)
        sys.exit(2)
    return h.hexdigest()


def atomic_write_text(path: Path, content: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"ERROR: Could not create directory ({path.parent}): {exc}", file=sys.stderr)
        sys.exit(2)
    tmp = path.parent / f".tmp.{os.getpid()}.{path.name}"
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            tmp.unlink()
        print(f"ERROR: Could not write file ({path}): {exc}", file=sys.stderr)
        sys.exit(2)
    except Exception:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


@contextlib.contextmanager
def project_lock(project: Path) -> Iterator[None]:
    lock_path = project / "design" / ".gate.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as fh:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                fh.seek(0)
                with contextlib.suppress(OSError):
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def state_path(project: Path) -> Path:
    return project / "design" / "program-state.json"


def load_state(project: Path) -> dict[str, Any]:
    sp = state_path(project)
    if not sp.exists():
        print(f"ERROR: {sp} not found. Run 'init' first.", file=sys.stderr)
        sys.exit(1)
    try:
        data = json.loads(sp.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        print(f"ERROR: Could not read/parse {sp}: {exc}", file=sys.stderr)
        sys.exit(1)
    if not isinstance(data, dict) or not isinstance(data.get("gates"), dict):
        print(f"ERROR: {sp} has invalid state schema ('gates' must be an object).", file=sys.stderr)
        sys.exit(1)
    gates_obj = data["gates"]
    for gid in GATE_IDS:
        g = gates_obj.get(gid)
        if not isinstance(g, dict) or not isinstance(g.get("status"), str):
            print(f"ERROR: {sp} has invalid state schema (missing/invalid gate: {gid}).", file=sys.stderr)
            sys.exit(1)
        ev = g.get("evidence", [])
        if not isinstance(ev, list) or not all(isinstance(item, dict) for item in ev):
            print(f"ERROR: {sp} has invalid state schema ({gid}.evidence is invalid).", file=sys.stderr)
            sys.exit(1)
    return data


def save_state(project: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = now_iso()
    payload = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(state_path(project), payload)


def safe_resolve_project_file(
    project: Path, raw: str, allow_external: bool = False
) -> tuple[Path | None, str | None]:
    proj_root = project.resolve()
    p = Path(raw)
    # Relative paths always resolve against project root, never CWD.
    resolved = p.resolve() if p.is_absolute() else (proj_root / p).resolve()
    if not allow_external and not resolved.is_relative_to(proj_root):
        return None, f"External path rejected (including symlinks): {raw} -> {resolved}"
    return resolved, None


def resolve_project_file(project: Path, raw: str, allow_external: bool = False) -> Path:
    resolved, err = safe_resolve_project_file(project, raw, allow_external=allow_external)
    if err or resolved is None:
        print(f"ERROR: {err}", file=sys.stderr)
        sys.exit(2)
    return resolved


def display_path(project: Path, p: Path) -> str:
    proj_root = project.resolve()
    resolved = p.resolve()
    if resolved.is_relative_to(proj_root):
        return resolved.relative_to(proj_root).as_posix()
    return str(resolved)


def _compute_evidence_digest(state: dict[str, Any]) -> str:
    """Digest of pre-release gates (phases 0-8); phases 9/10 close after manifest generation."""
    snap: dict[str, Any] = {}
    for gid in GATE_IDS[:9]:
        gate = state["gates"].get(gid, {})
        snap[gid] = [
            [e.get("path", ""), e.get("sha256", "")]
            for e in gate.get("evidence", [])
        ]
    canonical = json.dumps(snap, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _check_evidence(
    project: Path, state: dict[str, Any], allow_external: bool = False
) -> tuple[list[str], int]:
    bad: list[str] = []
    checked = 0
    for gid in GATE_IDS:
        gate = state["gates"].get(gid, {})
        st = gate.get("status")
        if st not in SATISFIED_STATUSES:
            continue
        ev_list = gate.get("evidence", [])
        if st == "PASS" and not ev_list:
            bad.append(f"NO EVIDENCE: {gid} is PASS but evidence list is empty")
            continue
        for item in ev_list:
            raw = item.get("path", "")
            fp, err = safe_resolve_project_file(project, raw, allow_external=allow_external)
            if err or fp is None:
                bad.append(f"{gid}: {err}")
                continue
            if not fp.is_file():
                bad.append(f"{gid}: MISSING EVIDENCE {raw}")
                continue
            if fp.stat().st_size == 0:
                bad.append(f"{gid}: EMPTY EVIDENCE (0 bytes) {raw}")
                continue
            actual = sha256_file(fp)
            if actual != item.get("sha256"):
                bad.append(
                    f"{gid}: MODIFIED EVIDENCE {raw} "
                    f"(expected {str(item.get('sha256', ''))[:12]}, actual {actual[:12]})"
                )
            checked += 1
    return bad, checked


def _detect_kicad_cli_version() -> str | None:
    try:
        from drc_audit import find_kicad_cli
        cand_list = [find_kicad_cli()]
    except ImportError:
        cand_list = [
            shutil.which("kicad-cli"),
            "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli",
            r"C:\Program Files\KiCad\10.0\bin\kicad-cli.exe",
            r"C:\Program Files\KiCad\9.0\bin\kicad-cli.exe",
            r"C:\Program Files\KiCad\8.0\bin\kicad-cli.exe",
        ]
    for cand in cand_list:
        if not cand or not Path(cand).is_file():
            continue
        try:
            res = subprocess.run(
                [cand, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip().splitlines()[0]
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def _classify_artifacts(
    paths: list[Path], require_bom_cpl: bool = True
) -> tuple[bool, bool, bool, bool]:
    fab_idx: set[int] = set()
    bom_idx: set[int] = set()
    cpl_idx: set[int] = set()
    for i, fp in enumerate(paths):
        stem = fp.stem
        ext = fp.suffix.lower()
        if ext in CPL_EXTS and CPL_RE.search(stem):
            cpl_idx.add(i)
        if ext in BOM_EXTS and BOM_RE.search(stem):
            bom_idx.add(i)
        if ext in FAB_EXTS or (ext in {".xml", ".cvg"} and IPC2581_RE.search(stem)):
            fab_idx.add(i)
    has_fab = bool(fab_idx)
    has_bom = bool(bom_idx)
    has_cpl = bool(cpl_idx)
    if require_bom_cpl:
        distinct_ok = any(
            len({f, b, c}) == 3 for f in fab_idx for b in bom_idx for c in cpl_idx
        )
    else:
        distinct_ok = has_fab
    return has_fab, has_bom, has_cpl, distinct_ok


def cmd_init(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    sp = state_path(project)
    with project_lock(project):
        if sp.exists() and not args.force:
            print(f"ERROR: {sp} already exists. Pass --force to overwrite (with backup).", file=sys.stderr)
            return 1
        backup_path: Path | None = None
        if sp.exists() and args.force:
            backup_path = project / "design" / f"program-state.{now_stamp()}.bak.json"
            shutil.copy2(sp, backup_path)
            print(f"BACKUP CREATED: {backup_path}")
        (project / "design" / "gates").mkdir(parents=True, exist_ok=True)
        gates: dict[str, Any] = {}
        for gid, label in GATES:
            gates[gid] = {
                "label": label,
                "status": "PENDING",
                "updated_at": None,
                "designer": None,
                "reviewer": None,
                "forced": False,
                "forced_reason": "",
                "note": "",
                "evidence": [],
            }
        state: dict[str, Any] = {
            "schema_version": 2,
            "name": args.name,
            "rev": args.rev,
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "manual_browser_edit": False,
            "last_manifest": None,
            "gates": gates,
            "history": [
                {
                    "at": now_iso(),
                    "action": "init",
                    "name": args.name,
                    "rev": args.rev,
                    "forced": bool(args.force),
                    "backup": display_path(project, backup_path) if backup_path else None,
                }
            ],
        }
        save_state(project, state)
    print(f"OK: created {sp} ({len(GATES)} gates PENDING).")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    state = load_state(project)
    counts: dict[str, int] = {}
    for gid in GATE_IDS:
        st = state["gates"][gid]["status"]
        counts[st] = counts.get(st, 0) + 1
    if args.json:
        print(json.dumps({"state": state, "counts": counts}, ensure_ascii=False, indent=2))
        return 0
    print(f"Board: {state['name']} | Rev: {state['rev']} | Updated: {state['updated_at']}")
    if state.get("manual_browser_edit"):
        print("WARNING: Manual browser placement edit flagged; do not order until manifest is refreshed with --cpl-synced.")
    print("-" * 96)
    for gid, label in GATES:
        g = state["gates"][gid]
        ev_n = len(g.get("evidence", []))
        note = g.get("note", "")
        note_s = f" | {note}" if note else ""
        print(f"{gid:26s} [{g['status']:10s}] evidence:{ev_n:<2d} {label}{note_s}")
    print("-" * 96)
    summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
    print(f"Summary: {summary}")
    return 0


def cmd_record(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    gid = args.gate_id
    if gid not in GATE_LABELS:
        print(f"ERROR: Invalid gate ID: {gid}", file=sys.stderr)
        print("Valid IDs:", ", ".join(GATE_IDS), file=sys.stderr)
        return 2

    if args.force and not (args.force_reason and args.force_reason.strip()):
        print("REJECTED: --force requires a non-empty --force-reason.", file=sys.stderr)
        return 2

    with project_lock(project):
        state = load_state(project)
        idx = GATE_IDS.index(gid)

        if args.status in SATISFIED_STATUSES and not args.force:
            unmet = [
                f"{prev}({state['gates'][prev]['status']})"
                for prev in GATE_IDS[:idx]
                if state["gates"][prev]["status"] not in SATISFIED_STATUSES
            ]
            if unmet:
                print(
                    f"REJECTED: {gid} cannot become {args.status}; prior gates unmet/blocked: {', '.join(unmet)}",
                    file=sys.stderr,
                )
                return 2

        reviewer = (args.reviewer or "").strip()
        designer = (args.designer or "").strip()
        note = (args.note or "").strip()

        if args.status == "PASS":
            if not args.evidence and not args.force:
                print("REJECTED: PASS requires at least one --evidence file.", file=sys.stderr)
                return 2
            if not reviewer and not args.force:
                print("REJECTED: PASS requires a non-empty --reviewer.", file=sys.stderr)
                return 2

        if args.status == "NA":
            if gid not in NA_ALLOWED and not args.force:
                print(
                    f"REJECTED: {gid} cannot be skipped (NA allowed only on: {', '.join(sorted(NA_ALLOWED))}). "
                    "Mark non-applicable sub-items NA inside the gate report and PASS with evidence; use --force only for exceptions.",
                    file=sys.stderr,
                )
                return 2
            if not note:
                print("REJECTED: NA status requires a --note rationale.", file=sys.stderr)
                return 2
            if not reviewer and not args.force:
                print("REJECTED: NA status requires a non-empty --reviewer.", file=sys.stderr)
                return 2

        if gid == "phase8_adversarial_review" and args.status in SATISFIED_STATUSES and not args.force:
            if not designer:
                print(
                    f"REJECTED: phase8_adversarial_review {args.status} requires --designer (independence check).",
                    file=sys.stderr,
                )
                return 2
            if reviewer.lower() in SELF_REVIEW_ALIASES:
                print(
                    f"REJECTED: phase8_adversarial_review requires an independent reviewer (rejected: {reviewer!r}).",
                    file=sys.stderr,
                )
                return 2
            if designer.lower() == reviewer.lower():
                print(
                    f"REJECTED: phase8_adversarial_review designer and reviewer cannot match ({designer!r}).",
                    file=sys.stderr,
                )
                return 2

        evidence_entries: list[dict[str, Any]] = []
        for raw in args.evidence or []:
            fp = resolve_project_file(project, raw, allow_external=args.allow_external)
            try:
                if not fp.is_file():
                    print(f"ERROR: Evidence file not found: {fp}", file=sys.stderr)
                    return 1
                size_bytes = fp.stat().st_size
            except OSError as exc:
                print(f"ERROR: Could not access evidence file ({raw}): {exc}", file=sys.stderr)
                return 2
            if args.status in SATISFIED_STATUSES and size_bytes == 0:
                print(f"REJECTED: Evidence file is empty (0 bytes): {raw}", file=sys.stderr)
                return 2
            evidence_entries.append(
                {
                    "path": display_path(project, fp),
                    "sha256": sha256_file(fp),
                    "size_bytes": size_bytes,
                }
            )

        gate = state["gates"][gid]
        prev_status = gate["status"]
        prev_ev = [(e.get("path", ""), e.get("sha256", "")) for e in gate.get("evidence", [])]
        new_ev = [(e["path"], e["sha256"]) for e in evidence_entries]

        ts = now_iso()
        gate["status"] = args.status
        gate["updated_at"] = ts
        gate["designer"] = designer or gate.get("designer")
        gate["reviewer"] = reviewer or None
        gate["forced"] = bool(args.force)
        gate["forced_reason"] = args.force_reason.strip() if args.force else ""
        gate["note"] = note
        gate["evidence"] = evidence_entries

        blocked_downstream: list[str] = []
        changed_satisfied = prev_status in SATISFIED_STATUSES and (
            args.status != prev_status or new_ev != prev_ev
        )
        if args.status not in SATISFIED_STATUSES or changed_satisfied:
            for dg in GATE_IDS[idx + 1:]:
                if state["gates"][dg]["status"] in SATISFIED_STATUSES:
                    state["gates"][dg]["status"] = "BLOCKED"
                    state["gates"][dg]["updated_at"] = ts
                    state["gates"][dg]["note"] = f"UPSTREAM GATE CHANGED ({gid}): re-verification required"
                    blocked_downstream.append(dg)

        # CRITICAL: manual_browser_edit is cleared ONLY by manifest --cpl-synced.
        state["history"].append(
            {
                "at": ts,
                "action": "record",
                "gate": gid,
                "prev_status": prev_status,
                "status": args.status,
                "forced": bool(args.force),
                "forced_reason": args.force_reason.strip() if args.force else "",
                "designer": designer or None,
                "reviewer": reviewer or None,
                "note": note,
                "evidence": evidence_entries,
                "blocked_downstream": blocked_downstream,
            }
        )
        save_state(project, state)

    print(f"RECORDED: {gid} -> {args.status} ({len(evidence_entries)} evidence)")
    if blocked_downstream:
        print(f"DOWNSTREAM GATES BLOCKED: {', '.join(blocked_downstream)}")
    return 0


def cmd_invalidate(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    with project_lock(project):
        state = load_state(project)
        targets = INVALIDATION_MAP[args.change]
        ts = now_iso()
        for gid in targets:
            g = state["gates"][gid]
            g["status"] = "BLOCKED"
            g["updated_at"] = ts
            g["note"] = f"INVALIDATED ({args.change}): {args.reason}"
        if args.change == "browser_placement":
            state["manual_browser_edit"] = True
        state["last_manifest"] = None  # invalidate any manifest created before this change
        state["history"].append(
            {
                "at": ts,
                "action": "invalidate",
                "change": args.change,
                "reason": args.reason,
                "blocked_gates": targets,
            }
        )
        save_state(project, state)
    print(f"LOCKED ({args.change}): {', '.join(targets)}")
    return 0


def cmd_verify_evidence(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    with project_lock(project):
        state = load_state(project)
        bad, checked = _check_evidence(project, state, allow_external=args.allow_external)
    if bad:
        print("EVIDENCE CORRUPT:", file=sys.stderr)
        for line in bad:
            print(f"  - {line}", file=sys.stderr)
        return 1
    if not checked:
        print("UNCHECKABLE: no evidence file is recorded yet; nothing was verified.")
        return 2
    print(f"EVIDENCE CLEAN: {checked} file(s) verified.")
    return 0


def cmd_manifest(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    with project_lock(project):
        state = load_state(project)
        pre_release = GATE_IDS[:9]  # phase0..phase8
        not_pass = [
            f"{g}({state['gates'][g]['status']})"
            for g in pre_release
            if state["gates"][g]["status"] not in SATISFIED_STATUSES
        ]
        if not_pass:
            msg = f"Pre-release gates not PASS/NA: {', '.join(not_pass)}"
            if args.strict:
                print(f"REJECTED (--strict): {msg}", file=sys.stderr)
                return 2
            print(f"WARNING: {msg}", file=sys.stderr)

        forced_gates = [
            g for g in pre_release if bool(state["gates"][g].get("forced", False))
        ]
        unreviewed_pass = [
            g for g in pre_release
            if state["gates"][g].get("status") == "PASS"
            and not str(state["gates"][g].get("reviewer") or "").strip()
        ]
        if args.strict and (forced_gates or unreviewed_pass) and not args.allow_forced:
            details: list[str] = []
            if forced_gates:
                details.append(f"forced gates: {', '.join(forced_gates)}")
            if unreviewed_pass:
                details.append(f"PASS without reviewer: {', '.join(unreviewed_pass)}")
            print(
                f"REJECTED (--strict): Forced/unreviewed gates present ({'; '.join(details)}). "
                "Pass --allow-forced for explicit exceptions.",
                file=sys.stderr,
            )
            return 2

        if args.rev != state.get("rev") and not args.new_rev:
            print(
                f"REJECTED: Revision mismatch (state={state.get('rev')}, manifest={args.rev}). "
                "Pass --new-rev for an explicit revision transition.",
                file=sys.stderr,
            )
            return 2

        if args.strict and state["gates"]["phase9_fab_package"]["status"] == "FAIL":
            print("REJECTED (--strict): phase9_fab_package is FAIL; resolve and re-open it first.", file=sys.stderr)
            return 2

        if args.strict:
            ev_bad, _ = _check_evidence(project, state, allow_external=args.allow_external)
            if ev_bad:
                print("REJECTED (--strict): Recorded evidence integrity failed:", file=sys.stderr)
                for line in ev_bad:
                    print(f"  - {line}", file=sys.stderr)
                return 2

        resolved_files: list[Path] = []
        entries: list[dict[str, Any]] = []
        for raw in args.files:
            fp = resolve_project_file(project, raw, allow_external=args.allow_external)
            try:
                if not fp.is_file():
                    print(f"ERROR: Manifest file not found: {fp}", file=sys.stderr)
                    return 1
                size_bytes = fp.stat().st_size
            except OSError as exc:
                print(f"ERROR: Could not access manifest file ({raw}): {exc}", file=sys.stderr)
                return 2
            if args.strict and size_bytes == 0:
                print(f"REJECTED (--strict): Empty (0-byte) manifest file rejected: {raw}", file=sys.stderr)
                return 2
            resolved_files.append(fp)
            entries.append(
                {
                    "path": display_path(project, fp),
                    "sha256": sha256_file(fp),
                    "size_bytes": size_bytes,
                }
            )

        has_fab, has_bom, has_cpl, distinct_ok = _classify_artifacts(
            resolved_files, require_bom_cpl=not args.allow_partial
        )
        manual_flag = bool(state.get("manual_browser_edit", False))

        if manual_flag:
            if args.cpl_synced:
                if not has_cpl:
                    print(
                        "REJECTED: --cpl-synced given, but no valid CPL/pos/pnp file found in --files.",
                        file=sys.stderr,
                    )
                    return 2
                manual_flag = False
            elif args.strict:
                print(
                    "REJECTED (--strict): manual_browser_edit is active! After syncing CPL, "
                    "regenerate manifest with --cpl-synced and the updated CPL file.",
                    file=sys.stderr,
                )
                return 2

        if args.strict:
            missing_classes: list[str] = []
            if not has_fab:
                missing_classes.append("fab output (zip/gbr/drl/odb/ipc2581 xml/kicad_pcb)")
            if not args.allow_partial:
                if not has_bom:
                    missing_classes.append("BOM (*bom*.csv/.xlsx/.tsv/.xml/.json)")
                if not has_cpl:
                    missing_classes.append("CPL/placement (*cpl*/*pos*/*pnp*/*pickplace*/*centroid*)")
            if missing_classes:
                print(
                    f"REJECTED (--strict): Missing artifact classes: {', '.join(missing_classes)} "
                    "(for bare PCB only, --allow-partial skips BOM/CPL; fab output is always required).",
                    file=sys.stderr,
                )
                return 2
            if not distinct_ok:
                print(
                    "REJECTED (--strict): Each artifact class (fab/BOM/CPL) must be a distinct file; "
                    "one file cannot satisfy multiple classes.",
                    file=sys.stderr,
                )
                return 2

        fw_info: dict[str, Any] | None = None
        fw_path: Path | None = None
        if args.firmware_file and args.firmware:
            print("ERROR: Do not pass both --firmware-file and --firmware; choose one.", file=sys.stderr)
            return 2
        if args.firmware_file:
            fw_path = resolve_project_file(
                project, args.firmware_file, allow_external=args.allow_external
            )
            try:
                if not fw_path.is_file():
                    print(f"ERROR: Firmware file not found: {fw_path}", file=sys.stderr)
                    return 1
                fw_size = fw_path.stat().st_size
            except OSError as exc:
                print(f"ERROR: Could not access firmware file ({args.firmware_file}): {exc}", file=sys.stderr)
                return 2
            if args.strict and fw_size == 0:
                print(f"REJECTED (--strict): Firmware file is empty (0 bytes): {args.firmware_file}", file=sys.stderr)
                return 2
            fw_info = {
                "path": display_path(project, fw_path),
                "sha256": sha256_file(fw_path),
                "size_bytes": fw_size,
            }
        elif args.firmware:
            if "/" in args.firmware or "\\" in args.firmware or args.firmware.endswith((".bin", ".hex", ".elf")):
                print(
                    f"WARNING: --firmware stores a text label only ({args.firmware}); "
                    "use --firmware-file for SHA-256 verification.",
                    file=sys.stderr,
                )
            fw_info = {"ref": args.firmware}

        out_raw = args.out or ("design/release-manifest.json" if args.strict else "design/draft-manifest.json")
        out_path = resolve_project_file(project, out_raw, allow_external=args.allow_external)
        approved = (state.get("last_manifest") or {}).get("path")
        if not args.strict and approved and display_path(project, out_path) == approved:
            print(f"REJECTED: Draft manifest cannot overwrite approved manifest: {approved}", file=sys.stderr)
            return 2
        if out_path.exists() and out_path.is_dir():
            print(f"REJECTED: --out cannot be a directory: {out_path}", file=sys.stderr)
            return 2
        if out_path.resolve() == state_path(project).resolve():
            print("REJECTED: --out cannot overwrite program-state.json.", file=sys.stderr)
            return 2
        if out_path.resolve() in {fp.resolve() for fp in resolved_files}:
            print(f"REJECTED: --out cannot overwrite an input file in --files: {out_path}", file=sys.stderr)
            return 2
        if fw_path is not None and out_path.resolve() == fw_path.resolve():
            print(f"REJECTED: --out cannot overwrite the firmware file: {out_path}", file=sys.stderr)
            return 2

        ts = now_iso()
        manifest: dict[str, Any] = {
            "schema_version": 2,
            "name": state["name"],
            "rev": args.rev,
            "created_at": ts,
            "strict": bool(args.strict),
            "partial_bare_pcb": bool(args.allow_partial),
            "forced_gates": forced_gates,
            "manual_browser_edit": manual_flag,
            "gate_statuses": {gid: state["gates"][gid]["status"] for gid in pre_release},
            "evidence_digest": _compute_evidence_digest(state),
            "tool_versions": {
                "python": sys.version.split()[0],
                "gate_state_sha256": sha256_file(Path(__file__).resolve()),
                "kicad_cli": _detect_kicad_cli_version(),
            },
            "firmware": fw_info,
            "files": entries,
        }
        manifest_text = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(out_path, manifest_text)

        if args.strict:  # draft manifests never alter approved state or revision
            state["rev"] = args.rev
            state["manual_browser_edit"] = manual_flag
            state["last_manifest"] = {
                "path": display_path(project, out_path),
                "sha256": sha256_file(out_path),
                "rev": args.rev,
                "at": ts,
            }
        state["history"].append(
            {
                "at": ts,
                "action": "manifest",
                "rev": args.rev,
                "new_rev": bool(args.new_rev),
                "strict": bool(args.strict),
                "partial_bare_pcb": bool(args.allow_partial),
                "allow_forced": bool(args.allow_forced),
                "forced_gates": forced_gates,
                "cpl_synced": bool(args.cpl_synced),
                "out": display_path(project, out_path),
                "file_count": len(entries),
            }
        )
        save_state(project, state)

    print(f"MANIFEST WRITTEN: {out_path} ({len(entries)} files, rev {args.rev})")
    return 0


def cmd_verify_manifest(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    with project_lock(project):
        mp, mp_err = safe_resolve_project_file(
            project, args.manifest, allow_external=args.allow_external
        )
        if mp_err or mp is None:
            print(f"ERROR: {mp_err}", file=sys.stderr)
            return 2
        if not mp.is_file():
            print(f"ERROR: Manifest not found: {mp}", file=sys.stderr)
            return 1
        try:
            manifest = json.loads(mp.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            print(f"ERROR: Could not read/parse manifest: {exc}", file=sys.stderr)
            return 1
        if not isinstance(manifest, dict):
            print("ERROR: Manifest root JSON value must be an object.", file=sys.stderr)
            return 1

        state = load_state(project)
        bad: list[str] = []

        if not manifest.get("strict") and not args.allow_non_strict:
            bad.append(
                "NON-STRICT MANIFEST: regenerate with --strict before ordering "
                "(pass --allow-non-strict for inspection only)"
            )

        files = manifest.get("files", [])
        if not isinstance(files, list) or not files:
            bad.append("Manifest is empty or 'files' is not a list")
            files = []
        for item in files:
            if not isinstance(item, dict):
                bad.append("Invalid entry in manifest 'files'")
                continue
            raw_path = item.get("path", "")
            fp, err = safe_resolve_project_file(project, raw_path, allow_external=args.allow_external)
            if err or fp is None:
                bad.append(f"PATH: {err}")
                continue
            if not fp.is_file():
                bad.append(f"MISSING: {raw_path}")
                continue
            actual_hash = sha256_file(fp)
            if actual_hash != item.get("sha256"):
                bad.append(
                    f"MODIFIED: {raw_path} "
                    f"(expected {str(item.get('sha256', ''))[:12]}, actual {actual_hash[:12]})"
                )

        fw = manifest.get("firmware")
        if isinstance(fw, dict) and "path" in fw and "sha256" in fw:
            fw_fp, fw_err = safe_resolve_project_file(
                project, str(fw["path"]), allow_external=args.allow_external
            )
            if fw_err or fw_fp is None:
                bad.append(f"FIRMWARE PATH: {fw_err}")
            elif not fw_fp.is_file():
                bad.append(f"MISSING FIRMWARE: {fw['path']}")
            else:
                fw_actual = sha256_file(fw_fp)
                if fw_actual != fw["sha256"]:
                    bad.append(
                        f"MODIFIED FIRMWARE: {fw['path']} "
                        f"(expected {str(fw['sha256'])[:12]}, actual {fw_actual[:12]})"
                    )

        if manifest.get("rev") != state.get("rev"):
            bad.append(
                f"REV MISMATCH: manifest={manifest.get('rev')!r} != state={state.get('rev')!r}"
            )

        if manifest.get("manual_browser_edit") or state.get("manual_browser_edit"):
            bad.append(
                f"MANUAL PLACEMENT FLAG ACTIVE: manifest={manifest.get('manual_browser_edit')}, "
                f"state={state.get('manual_browser_edit')}"
            )

        if manifest.get("forced_gates") and not args.allow_forced:
            bad.append(f"FORCED GATES PRESENT: {', '.join(map(str, manifest['forced_gates']))} (accept explicitly with --allow-forced)")
        if manifest.get("partial_bare_pcb") and not args.allow_partial:
            bad.append("PARTIAL PACKAGE: BOM/CPL were not checked (for bare PCB orders pass --allow-partial)")
        if state["gates"]["phase9_fab_package"]["status"] == "FAIL":
            bad.append("phase9_fab_package is in FAIL status")

        state_statuses = {gid: state["gates"][gid]["status"] for gid in GATE_IDS[:9]}
        if manifest.get("gate_statuses") != state_statuses:
            bad.append("GATE STATUS MISMATCH: manifest gate_statuses != state")

        last_man = state.get("last_manifest")
        if not manifest.get("strict"):
            pass  # drafts are not stored in state; --allow-non-strict was enforced above
        elif not isinstance(last_man, dict) or not last_man.get("sha256"):
            bad.append(
                "NO VALID MANIFEST RECORD (invalidated or not generated by gate_state.py)"
            )
        else:
            actual_man_sha = sha256_file(mp)
            if actual_man_sha != last_man["sha256"]:
                bad.append(
                    f"MANIFEST METADATA MODIFIED (expected {last_man['sha256'][:12]}, "
                    f"actual {actual_man_sha[:12]})"
                )

        expected_digest = _compute_evidence_digest(state)
        if manifest.get("evidence_digest") != expected_digest:
            bad.append("EVIDENCE DIGEST does not match current state")

        ev_bad, _ = _check_evidence(project, state, allow_external=args.allow_external)
        bad.extend(ev_bad)

        if manifest.get("strict"):
            not_sat = [
                f"{g}({state_statuses[g]})"
                for g in GATE_IDS[:9]
                if state_statuses[g] not in SATISFIED_STATUSES
            ]
            if not_sat:
                bad.append(f"STRICT MANIFEST but pre-release gates incomplete: {', '.join(not_sat)}")

    if bad:
        print("MANIFEST CORRUPT:", file=sys.stderr)
        for line in bad:
            print(f"  - {line}", file=sys.stderr)
        return 1
    print(f"MANIFEST CLEAN: {len(files)} file(s) + state/evidence verified (rev {manifest.get('rev', '?')}).")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Create a new design/program-state.json.")
    p_init.add_argument("project", help="Project root directory")
    p_init.add_argument("--name", required=True, help="Board / product name")
    p_init.add_argument("--rev", default="0.1", help="Initial revision label")
    p_init.add_argument("--force", action="store_true", help="Back up and overwrite existing state")
    p_init.set_defaults(func=cmd_init)

    p_status = sub.add_parser("status", help="Show gate statuses.")
    p_status.add_argument("project", help="Project root directory")
    p_status.add_argument("--json", action="store_true", help="Emit JSON output")
    p_status.set_defaults(func=cmd_status)

    p_rec = sub.add_parser("record", help="Record a gate outcome with evidence hashes.")
    p_rec.add_argument("project", help="Project root directory")
    p_rec.add_argument("gate_id", help="Gate ID (e.g. phase0_requirements)")
    p_rec.add_argument("--status", required=True, choices=["PASS", "FAIL", "INCOMPLETE", "NA"])
    p_rec.add_argument("--evidence", nargs="*", default=[], help="Evidence files inside project")
    p_rec.add_argument("--note", default="", help="Short summary (rationale required for NA)")
    p_rec.add_argument("--designer", default=None, help="Designer name/agent")
    p_rec.add_argument("--reviewer", default=None, help="Reviewer name/agent (required for PASS/NA)")
    p_rec.add_argument("--force", action="store_true", help="Audited rule/prerequisite override")
    p_rec.add_argument("--force-reason", default="", help="Required rationale when using --force")
    p_rec.add_argument("--allow-external", action="store_true", help="Explicitly allow paths outside project root")
    p_rec.set_defaults(func=cmd_record)

    p_inv = sub.add_parser("invalidate", help="Mark downstream gates BLOCKED for a change type.")
    p_inv.add_argument("project", help="Project root directory")
    p_inv.add_argument("--change", required=True, choices=sorted(INVALIDATION_MAP.keys()))
    p_inv.add_argument("--reason", required=True, help="Reason for invalidation")
    p_inv.set_defaults(func=cmd_invalidate)

    p_ve = sub.add_parser("verify-evidence", help="Verify SHA-256 digests of satisfied-gate evidence.")
    p_ve.add_argument("project", help="Project root directory")
    p_ve.add_argument("--allow-external", action="store_true", help="Explicitly allow paths outside project root")
    p_ve.set_defaults(func=cmd_verify_evidence)

    p_man = sub.add_parser("manifest", help="Generate SHA-256 release manifest.")
    p_man.add_argument("project", help="Project root directory")
    p_man.add_argument("--rev", required=True, help="Revision label")
    p_man.add_argument("--new-rev", action="store_true", help="Explicitly allow transitioning to a new rev")
    p_man.add_argument("--files", nargs="+", required=True, help="Artifact files to hash (inside project)")
    p_man.add_argument("--out", default=None, help="Output path (strict: design/release-manifest.json, draft: design/draft-manifest.json)")
    p_man.add_argument("--strict", action="store_true", help="Enforce gates, evidence, flags, rev, and artifact classes")
    p_man.add_argument("--cpl-synced", action="store_true", help="Confirm manual browser edits were synced back to CPL")
    p_man.add_argument("--allow-partial", action="store_true", help="Skip BOM/CPL for bare PCB orders (fab output still required)")
    p_man.add_argument("--allow-forced", action="store_true", help="Allow forced/unreviewed gates in --strict mode")
    p_man.add_argument("--firmware", default=None, help="Optional firmware version/commit label")
    p_man.add_argument("--firmware-file", default=None, help="Optional in-project firmware binary (SHA-256 hashed)")
    p_man.add_argument("--allow-external", action="store_true", help="Explicitly allow paths outside project root")
    p_man.set_defaults(func=cmd_manifest)

    p_ver = sub.add_parser("verify-manifest", help="Verify manifest SHA-256 and state integrity.")
    p_ver.add_argument("project", help="Project root directory")
    p_ver.add_argument("--manifest", default="design/release-manifest.json", help="Manifest path")
    p_ver.add_argument("--allow-forced", action="store_true", help="Explicitly accept forced-gate manifest")
    p_ver.add_argument("--allow-partial", action="store_true", help="Explicitly accept bare-PCB manifest without BOM/CPL")
    p_ver.add_argument("--allow-non-strict", action="store_true", help="Allow non-strict draft manifest for inspection")
    p_ver.add_argument("--allow-external", action="store_true", help="Explicitly allow paths outside project root")
    p_ver.set_defaults(func=cmd_verify_manifest)

    return ap


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
