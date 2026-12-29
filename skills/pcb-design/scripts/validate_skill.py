#!/usr/bin/env python3
"""agentskills.io + Claude Code / Codex / Antigravity compatible skill package validator.

Uses Python 3.10+ standard library only (prefers PyYAML if installed).
"""
from __future__ import annotations

import argparse
import os
import py_compile
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

ALLOWED_KEYS = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
REF_DEF_RE = re.compile(r"^\s*\[[^\]]+\]:\s*(.+?)\s*$", re.MULTILINE)
BROKEN_REF_RE = re.compile(r"\[\]\d+|\[\[\]")
PLACEHOLDER_RE = re.compile(
    r"<repo-" r"url>|\[TO" r"DO:[^\]]*\]|TO" r"DO\(|FIX" r"ME\(|\bT" r"BD\b"
)
CODEX_DESC_CAP = 1024
DESC_WARN_CAP = 650
SKILL_LINE_CAP = 500
SKILL_WARN_LINES = 250


def _is_escaped(text: str, idx: int) -> bool:
    bs = 0
    j = idx - 1
    while j >= 0 and text[j] == "\\":
        bs += 1
        j -= 1
    return (bs % 2) == 1


def strip_fenced_code(text: str) -> str:
    out: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        s = line.lstrip()
        m = re.match(r"^(`{3,}|~{3,})", s)
        if m:
            tok = m.group(1)
            if not in_fence:
                in_fence = True
                fence_char = tok[0]
                fence_len = len(tok)
            elif tok[0] == fence_char and len(tok) >= fence_len:
                in_fence = False
            continue
        if not in_fence:
            out.append(line)
    return "\n".join(out)


def _strip_inline_code(text: str) -> str:
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "`" and not _is_escaped(text, i):
            j = i
            while j < n and text[j] == "`":
                j += 1
            tick_len = j - i
            k = j
            found_end = -1
            while k < n:
                if text[k] == "`":
                    m = k
                    while m < n and text[m] == "`":
                        m += 1
                    if (m - k) == tick_len:
                        found_end = m
                        break
                    k = m
                else:
                    k += 1
            if found_end != -1:
                i = found_end
                continue
            out.append(text[i:j])
            i = j
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def strip_code(text: str) -> str:
    return _strip_inline_code(strip_fenced_code(text))


def _parse_frontmatter_stdlib(raw_fm: str) -> dict[str, Any]:
    data: dict[str, Any] = {}
    lines = raw_fm.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        if line.startswith((" ", "\t", "-")) or ":" not in line:
            raise ValueError(f"Invalid frontmatter line (strict stdlib subset, install PyYAML for full YAML): {line!r}")
        key, val = line.split(":", 1)
        key, val = key.strip(), val.strip()
        if not key:
            raise ValueError(f"Empty frontmatter key: {line!r}")
        i += 1
        if val in {">", ">-", "|", "|-"}:
            folded: list[str] = []
            while i < len(lines) and (lines[i].startswith(" ") or not lines[i].strip()):
                if lines[i].strip():
                    folded.append(lines[i].strip())
                i += 1
            data[key] = " ".join(folded) if val.startswith(">") else "\n".join(folded)
        elif val == "":
            nested: dict[str, str] = {}
            while i < len(lines) and (lines[i].startswith(" ") or not lines[i].strip()):
                sub = lines[i].strip()
                if not sub or sub.startswith("#"):
                    i += 1
                    continue
                if sub.startswith("-") or ":" not in sub:
                    raise ValueError(f"Unsupported nested YAML (PyYAML required): {sub!r}")
                sk, sv = sub.split(":", 1)
                nested[sk.strip()] = sv.strip().strip('"').strip("'")
                i += 1
            data[key] = nested
        else:
            if val.startswith(("[", "{")):
                raise ValueError(f"Flow collections require PyYAML: {line!r}")
            data[key] = val.strip('"').strip("'")
    return data


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    m = re.match(r"^---\r?\n(.*?)\r?\n---(?:\r?\n(.*))?$", text, re.DOTALL)
    if not m:
        raise ValueError("SKILL.md must begin with YAML frontmatter (--- ... ---).")
    raw_fm, body = m.group(1), m.group(2) or ""
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        return _parse_frontmatter_stdlib(raw_fm), body
    loaded = yaml.safe_load(raw_fm)
    if not isinstance(loaded, dict) or not all(isinstance(k, str) for k in loaded.keys()):
        raise ValueError("YAML frontmatter must be a mapping with string keys.")
    return loaded, body


def _clean_target(raw: str) -> str:
    s = raw.strip()
    if not s:
        return ""
    if s.startswith("<"):
        end = s.find(">")
        if end == -1:
            return s
        s = s[1:end].strip()
    else:
        m = re.match(r"^(\S+)(?:\s+[\"'(].*)?$", s)
        if m:
            s = m.group(1)
    if not s:
        return ""
    if s.lower().startswith("file://") or s.startswith("#"):
        return s
    return s.split("#", 1)[0].split("?", 1)[0].strip()


def _extract_inline_links(text: str) -> tuple[list[str], int]:
    """Parse balanced [...] and (...) / <...> inline Markdown links."""
    targets: list[str] = []
    empty_count = 0
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "[" and not _is_escaped(text, i):
            depth_b = 1
            j = i + 1
            while j < n and depth_b > 0:
                if text[j] == "[" and not _is_escaped(text, j):
                    depth_b += 1
                elif text[j] == "]" and not _is_escaped(text, j):
                    depth_b -= 1
                j += 1
            if depth_b == 0 and j < n and text[j] == "(":
                k = j + 1
                while k < n and text[k].isspace():
                    k += 1
                if k < n and text[k] == "<":
                    gt = text.find(">", k + 1)
                    if gt != -1:
                        raw_dest = text[k + 1:gt].strip()
                        end_p = gt + 1
                        while end_p < n and text[end_p] != ")":
                            end_p += 1
                        if end_p < n:
                            if not raw_dest:
                                empty_count += 1
                            else:
                                targets.append(raw_dest)
                            i = end_p + 1
                            continue
                dest_start = k
                depth_p = 0
                in_quote: str | None = None
                end_p = -1
                while k < n:
                    c = text[k]
                    if in_quote:
                        if c == in_quote and not _is_escaped(text, k):
                            in_quote = None
                        k += 1
                        continue
                    if c in {'"', "'"} and k > dest_start and text[k - 1].isspace():
                        in_quote = c
                        k += 1
                        continue
                    if c == "(" and not _is_escaped(text, k):
                        depth_p += 1
                    elif c == ")" and not _is_escaped(text, k):
                        if depth_p == 0:
                            end_p = k
                            break
                        depth_p -= 1
                    k += 1
                if end_p != -1:
                    raw_inner = text[dest_start:end_p].strip()
                    if not raw_inner:
                        empty_count += 1
                    else:
                        targets.append(raw_inner)
                    i = end_p + 1
                    continue
        i += 1
    return targets, empty_count


def _extract_ref_links(text: str) -> tuple[list[str], int]:
    targets: list[str] = []
    empty_count = 0
    for m in REF_DEF_RE.finditer(text):
        raw = m.group(1).strip()
        if raw.startswith("<>"):
            empty_count += 1
        elif raw:
            targets.append(raw)
    return targets, empty_count


def _gh_slug(heading: str) -> str:
    s = heading.strip().lower().replace("`", "")
    s = re.sub(r"[^\w\- ]", "", s)
    return s.replace(" ", "-")


def _collect_anchors(cleaned_md: str) -> set[str]:
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    for line in cleaned_md.splitlines():
        m = re.match(r"^#{1,6}\s+(.+?)\s*$", line)
        if not m:
            continue
        base = _gh_slug(m.group(1))
        if not base:
            continue
        n = counts.get(base, 0)
        counts[base] = n + 1
        anchors.add(base if n == 0 else f"{base}-{n}")
    return anchors


def _is_external(target: str) -> bool:
    return target.lower().startswith(("http://", "https://", "mailto:"))


def _scan_symlinks(skill_dir: Path) -> tuple[list[str], set[Path]]:
    errors: list[str] = []
    bad_paths: set[Path] = set()
    for root, dirs, files in os.walk(skill_dir, followlinks=False):
        root_p = Path(root)
        keep_dirs: list[str] = []
        for d in dirs:
            dp = root_p / d
            if dp.is_symlink():
                rel = dp.relative_to(skill_dir)
                errors.append(f"Directory symlink forbidden inside skill: {rel}")
                bad_paths.add(dp)
                continue
            keep_dirs.append(d)
        dirs[:] = keep_dirs
        for fname in files:
            fp = root_p / fname
            if fp.is_symlink():
                rel = fp.relative_to(skill_dir)
                try:
                    resolved = fp.resolve(strict=True)
                except OSError:
                    errors.append(f"Broken symlink: {rel}")
                    bad_paths.add(fp)
                    continue
                if not resolved.is_relative_to(skill_dir):
                    errors.append(f"Symlink escaping skill root forbidden: {rel}")
                    bad_paths.add(fp)
    return errors, bad_paths


def validate(skill_dir: Path) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []

    sym_errors, bad_symlinks = _scan_symlinks(skill_dir)
    errors.extend(sym_errors)

    skill_md = skill_dir / "SKILL.md"
    if skill_md in bad_symlinks:
        return errors, warnings
    if not skill_md.is_file():
        errors.append(f"Missing: {skill_md}")
        return errors, warnings

    try:
        text = skill_md.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        errors.append(f"Could not read SKILL.md: {exc}")
        return errors, warnings
    try:
        fm, body = parse_frontmatter(text)
    except Exception as exc:
        errors.append(f"Frontmatter error: {exc}")
        return errors, warnings

    unknown = sorted(set(fm.keys()) - ALLOWED_KEYS)
    if unknown:
        errors.append(f"Disallowed frontmatter keys: {', '.join(unknown)}")

    name = fm.get("name")
    if not isinstance(name, str) or not name:
        errors.append("Frontmatter 'name' field is missing or empty.")
    else:
        if len(name) > 64 or not NAME_RE.match(name):
            errors.append(f"Invalid 'name' format: {name!r}")
        if name != skill_dir.name:
            errors.append(f"'name' ({name}) does not match folder name ({skill_dir.name}).")

    desc = fm.get("description")
    if not isinstance(desc, str) or not desc.strip():
        errors.append("Frontmatter 'description' field is missing or empty.")
    else:
        dlen = len(desc.strip())
        if dlen > CODEX_DESC_CAP:
            errors.append(f"'description' is {dlen} chars (> {CODEX_DESC_CAP} hard cap).")
        elif dlen > DESC_WARN_CAP:
            warnings.append(f"'description' is {dlen} chars (> {DESC_WARN_CAP} recommended cap).")

    body_lines = len(body.splitlines())
    if body_lines >= SKILL_LINE_CAP:
        errors.append(f"SKILL.md body is {body_lines} lines (>= {SKILL_LINE_CAP} limit).")
    elif body_lines > SKILL_WARN_LINES:
        warnings.append(f"SKILL.md body is {body_lines} lines (> {SKILL_WARN_LINES} ideal target).")

    for md_file in sorted(skill_dir.rglob("*.md")):
        if md_file in bad_symlinks:
            continue
        rel = md_file.relative_to(skill_dir)
        if md_file == skill_md:
            raw_md = body
        else:
            try:
                raw_md = md_file.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                errors.append(f"Could not read Markdown (broken symlink or non-UTF-8) {rel}: {exc}")
                continue
        cleaned = strip_code(raw_md)

        if md_file.parent.name == "references" and len(raw_md.splitlines()) > 80:
            if "## Table of Contents" not in raw_md:
                warnings.append(f"{rel} ({len(raw_md.splitlines())} lines) is missing '## Table of Contents'.")

        inline_links, inline_empty = _extract_inline_links(cleaned)
        ref_links, ref_empty = _extract_ref_links(cleaned)
        anchors = _collect_anchors(strip_fenced_code(raw_md))
        for _ in range(inline_empty + ref_empty):
            errors.append(f"Empty link target: {rel}")

        ref_hit = BROKEN_REF_RE.search(cleaned)
        if ref_hit:
            errors.append(f"Broken reference artifact in {rel}: {ref_hit.group(0)!r}")

        for raw_t in inline_links + ref_links:
            target = _clean_target(raw_t)
            if not target:
                errors.append(f"Empty link target: {rel}")
                continue
            if target.startswith("#"):
                slug = target[1:]
                if slug not in anchors:
                    errors.append(f"Broken anchor link in {rel}: {target}")
                continue
            if _is_external(target):
                continue
            if target.lower().startswith("file://"):
                errors.append(f"Local file:// link forbidden: {rel} -> {target}")
                continue
            if Path(target).is_absolute():
                errors.append(f"Absolute path link forbidden: {rel} -> {target}")
                continue
            resolved = (md_file.parent / target).resolve()
            if not resolved.is_relative_to(skill_dir):
                errors.append(f"Link escaping skill root (including symlink): {rel} -> {target}")
                continue
            if not resolved.exists():
                errors.append(f"Broken link {rel} -> {target}")
            if md_file.parent.name == "references":
                if "references/" in target or target.startswith("..") or target.endswith(".md"):
                    errors.append(f"Nested/upward reference link forbidden: {rel} -> {target}")

    scripts_dir = skill_dir / "scripts"
    if scripts_dir.is_dir():
        with tempfile.TemporaryDirectory() as tmp:
            for py in sorted(scripts_dir.glob("*.py")):
                if py in bad_symlinks:
                    continue
                cfile = Path(tmp) / (py.stem + ".pyc")
                try:
                    py_compile.compile(str(py), cfile=str(cfile), doraise=True)
                except (py_compile.PyCompileError, OSError, UnicodeError) as exc:
                    errors.append(f"Python syntax/read error in {py.name}: {exc}")
                if os.name != "nt" and not os.access(py, os.X_OK):
                    warnings.append(f"Not executable (+x): scripts/{py.name}")

    for ext in ("*.md", "*.py"):
        for f in sorted(skill_dir.rglob(ext)):
            if f in bad_symlinks:
                continue
            try:
                content = f.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                errors.append(f"Could not read file {f.relative_to(skill_dir)}: {exc}")
                continue
            hit = PLACEHOLDER_RE.search(content)
            if hit:
                errors.append(f"Placeholder artifact in {f.relative_to(skill_dir)}: {hit.group(0)!r}")

    return errors, warnings


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("skill_dir", help="Skill directory to validate")
    args = ap.parse_args()
    skill_dir = Path(args.skill_dir).resolve()
    errors, warnings = validate(skill_dir)

    skill_md = skill_dir / "SKILL.md"
    if skill_md.is_file() and not skill_md.is_symlink():
        try:
            fm, body = parse_frontmatter(skill_md.read_text(encoding="utf-8"))
            print(
                f"INFO: name={fm.get('name')} | desc={len(str(fm.get('description', '')).strip())}/{CODEX_DESC_CAP} chars | body={len(body.splitlines())}/{SKILL_LINE_CAP} lines"
            )
        except Exception:
            pass

    for w in warnings:
        print(f"WARNING: {w}")
    if errors:
        print("ERRORS:", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
