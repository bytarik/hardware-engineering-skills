#!/usr/bin/env python3
"""Source-embedded adversarial review packet & audit-log generator.

Uses Python 3.10+ standard library only.
Expands {file:rel/path} placeholders from --root (rejecting absolute and escaping paths).
Expands {cmd:...} only when --allow-cmd is passed explicitly.
Refuses names that usually hold credentials (.env, *.key, *secrets*), binary files, and any text with a private key or a
known token format in it, because a packet is meant to be sent to somebody else. This is a net, not a guarantee.
Exit codes: 0 ok | 2 missing file, security violation, or malformed input.
"""
from __future__ import annotations

import argparse
import datetime as dt
import re
import subprocess
import sys
from pathlib import Path

ROLES = {
    "adversarial": """Role: senior adversarial reviewer looking for evidence-backed reasons to reject this work. Rules:
- Lead with the 3 weakest spots; omit praise, summaries, and generic advice.
- Never trust supplied numbers: independently recompute at least 2 critical values and show your math.
- Re-question anything approved in earlier rounds; state clearly if a prior approval was wrong.
- Attach location, metric, and "how to falsify" to every finding. Say "uncertain" when unsure; never invent defects.
- If no real defect exists, explain what you tried to break. Grant APPROVAL only after failing to falsify.
""",
    "signoff": """CLOSURE review: prior findings were fixed. Be critical and answer two questions:
(1) Did each fix genuinely close the original issue?
(2) Did any fix introduce a NEW bug?
Do not repeat closed findings or comment on style. "No real defect found" is a valid answer.
Format each finding on one line: [CRITICAL/MEDIUM/LOW] | location | scenario/number | fix | confidence %. End with VERDICT: SHIP or FIX FIRST.
""",
    "architecture": """ARCHITECTURE & ECOSYSTEM review: hunt cross-layer contradictions, single-point-of-failure
blind spots, unnecessary complexity, and cost/supply-chain risks. Challenge at least two assumptions with counter-evidence.
""",
}

MACRO_RE = re.compile(r"\{(file|cmd):([^}]+)\}")

SECRET_NAME_RE = re.compile(
    r"(.+)?\.env(\..+)?|\.netrc|\.npmrc|\.pypirc|(.*[._-])?id_(rsa|dsa|ecdsa|ed25519)([._-](?!pub$).*)?|(.*[._-])?(ht)?passwd([._-].*)?|(.*[._-])?(credentials?|secrets?)([._-].*)?|.+\.(key|p8|p12|pfx|jks|keystore)",
    re.IGNORECASE,
)
SECRET_SAMPLE_RE = re.compile(r".*\.(example|sample|template)(\.(h|hpp|c|py|json|ya?ml|toml|ini|cfg|txt|md))?", re.IGNORECASE)
SECRET_TEXT_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY( BLOCK)?-----|\bA[KS]IA[0-9A-Z]{16}\b|\bAIza[0-9A-Za-z_-]{35}|\bgh[pousr]_[A-Za-z0-9]{36,}"
    r"|\bgithub_pat_[A-Za-z0-9_]{40,}|\bglpat-[A-Za-z0-9_-]{20,}|\bxox[abprs]-[A-Za-z0-9-]{10,}|\bsk-[A-Za-z0-9_-]{32,}|\b[sr]k_live_[A-Za-z0-9]{16,}|://[^/\s:@\"'<>{}$]+:[^/\s@\"'<>{}$]{6,}@"
)


def _err(msg: str) -> int:
    print(f"ERROR: {msg}", file=sys.stderr)
    return 2


def _resolve_safe(root: Path, rel: str) -> Path:
    raw = rel.strip()
    if not raw or Path(raw).is_absolute():
        raise ValueError(f"Absolute or empty file path forbidden: {rel!r}")
    p = (root / raw).resolve()
    if not p.is_relative_to(root):
        raise ValueError(f"Path escaping project root forbidden: {rel!r}")
    if not p.is_file():
        raise FileNotFoundError(f"Missing source file: {raw}")
    return p


def _refuse_secret_name(*paths: str) -> None:
    for path in paths:
        for name in re.split(r"[\\/]", path):
            if SECRET_NAME_RE.fullmatch(name) and not SECRET_SAMPLE_RE.fullmatch(name):
                raise ValueError(f"Name usually holds credentials, not embedded: {name} (share a copy without the values, e.g. {name}.example)")


def _refuse_secret_text(text: str, where: str) -> str:
    if SECRET_TEXT_RE.search(text):
        raise ValueError(f"Private key or access token found, packet not written: {where}")
    return text


def expand_template(text: str, root: Path, allow_cmd: bool, max_file_bytes: int = 120_000) -> str:
    """Single-pass macro expansion over the original template only (never re-scans embedded file content)."""
    def rep_macro(m: re.Match[str]) -> str:
        kind = m.group(1)
        arg = m.group(2).strip()
        if kind == "file":
            p = _resolve_safe(root, arg)
            _refuse_secret_name(arg, str(p.relative_to(root)))
            raw = p.read_bytes()
            if len(raw) > max_file_bytes:
                raise ValueError(f"File exceeds size limit ({len(raw)} > {max_file_bytes} bytes): {arg}")
            if b"\0" in raw:
                raise ValueError(f"Binary file, not embedded: {arg}")
            body = raw.decode("utf-8", errors="replace")
            return f"\n--- {arg}\n{_refuse_secret_text(body, arg).rstrip()}\n"
        if not allow_cmd:
            raise ValueError(f"{{cmd:...}} requires --allow-cmd: {arg}")
        if re.search(r"(^|[|&;(`\s/])(printenv\b|(set|(env|export|declare)(\s+-\w+)*)\s*([|>;&)`]|$))", arg):
            raise ValueError(f"Lists the whole environment, which often holds credentials: {arg}")
        _refuse_secret_name(*re.split(r"[\s'\"<>|;&()=]+", arg))
        proc = subprocess.run(
            arg, shell=True, cwd=str(root), capture_output=True, text=True, timeout=60
        )
        out = (proc.stdout + ("\n" + proc.stderr if proc.stderr else "")).strip()
        return f"\n--- cmd: {arg} (rc={proc.returncode})\n{_refuse_secret_text(out, 'command output')}\n"

    return MACRO_RE.sub(rep_macro, _refuse_secret_text(text, "template"))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--template", required=True, help="Prompt template file")
    ap.add_argument("--root", default=".", help="Project root directory (default: .)")
    ap.add_argument("--role", choices=sorted(ROLES.keys()), default="adversarial", help="Reviewer role")
    ap.add_argument("--title", default=None, help="Audit log entry title")
    ap.add_argument("--allow-cmd", action="store_true", help="Allow expanding {cmd:...} macros")
    ap.add_argument("--print", dest="show", action="store_true", help="Print full packet to stdout")
    ap.add_argument("--log", default=None, help="Append timestamped packet to an audit log Markdown file")
    ap.add_argument("--out", default=None, help="Write packet to a single output file")
    return ap


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = build_parser().parse_args()
    tpl_p = Path(args.template)
    if not tpl_p.is_file():
        return _err(f"Template not found: {tpl_p}")
    root = Path(args.root).resolve()
    if not root.is_dir():
        return _err(f"Project root not found: {root}")

    try:
        raw = tpl_p.read_text(encoding="utf-8")
        expanded = expand_template(raw, root, allow_cmd=args.allow_cmd)
    except (OSError, UnicodeError, ValueError, subprocess.TimeoutExpired) as exc:
        return _err(str(exc))

    packet = f"{ROLES[args.role]}\n{expanded.strip()}\n"
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    title = args.title or f"{tpl_p.stem} ({args.role})"

    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(packet, encoding="utf-8")
    if args.log:
        log_p = Path(args.log)
        log_p.parent.mkdir(parents=True, exist_ok=True)
        mode = "a" if log_p.exists() else "w"
        with log_p.open(mode, encoding="utf-8") as f:
            f.write(f"\n## {ts} · {title}\n\n{packet}\n")
    if args.show or (not args.out and not args.log):
        sys.stdout.write(packet)
    print(f"PACKET READY: {len(packet)} chars | role={args.role}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
