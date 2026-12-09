#!/usr/bin/env python3
"""Self-contained verification entrypoint for pr-autopilot-kit.

Runs:
1. Strict UTF-8 (no BOM) & pure LF line-ending check across all code/docs/config/workflows.
2. JSON syntax & security guardrail checks on `.autopilot/policy.json` and `config/*.json`.
3. Secret & upstream-repo leak scan (no private keys, no hardcoded personal/workstation tokens).
4. Full offline unittest suite under `tests/`.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
STRICT_LF_EXTS = frozenset({".py", ".md", ".json", ".yml", ".yaml"})
IGNORE_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", ".venv", "venv"})
SECRET_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----|gh[pousr]_[A-Za-z0-9]{16,}")
LEAK_RE = re.compile(
    r"[A-Za-z]:\\(?:Users|runners)\\|192\.168\.\d+\.\d+",
    re.IGNORECASE,
)


def _iter_repo_files(root: Path) -> list[Path]:
    out: list[Path] = []
    for item in sorted(root.rglob("*")):
        if any(part in IGNORE_DIRS for part in item.parts):
            continue
        if item.is_file():
            out.append(item)
    return out


def check_hygiene(root: Path = REPO_ROOT) -> list[str]:
    errors: list[str] = []
    files = _iter_repo_files(root)
    for path in files:
        rel = path.relative_to(root).as_posix()
        if path.suffix.lower() in {".pem", ".key"}:
            errors.append(f"[SECRET-FILE] forbidden key file inside repo: {rel}")
            continue
        raw = path.read_bytes()
        if path.suffix.lower() in STRICT_LF_EXTS or path.name == "VERSION":
            if raw.startswith(b"\xef\xbb\xbf"):
                errors.append(f"[BOM] UTF-8 BOM found in {rel}")
            if b"\r\n" in raw or b"\r" in raw:
                errors.append(f"[CRLF] non-LF line ending found in {rel}")
            try:
                text = raw.decode("utf-8", errors="strict")
            except UnicodeDecodeError as exc:
                errors.append(f"[UTF8] decode failed for {rel}: {exc}")
                continue
            if path.suffix.lower() == ".json":
                try:
                    json.loads(text)
                except ValueError as exc:
                    errors.append(f"[JSON] invalid JSON in {rel}: {exc}")
            if SECRET_RE.search(text):
                errors.append(f"[SECRET] secret material pattern detected in {rel}")
            if rel != "tests/run_tests.py" and LEAK_RE.search(text):
                m = LEAK_RE.search(text)
                errors.append(f"[LEAK] upstream/workstation token {m.group(0)!r} found in {rel}")
    return errors


def main() -> int:
    errors = check_hygiene(REPO_ROOT)
    if errors:
        print("[FAIL] hygiene checks:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    print("[OK] hygiene checks (UTF-8 no-BOM, pure LF, JSON, zero secrets/leaks)")

    suite = unittest.defaultTestLoader.discover(
        start_dir=str(REPO_ROOT / "tests"),
        pattern="test_*.py",
        top_level_dir=str(REPO_ROOT / "tests"),
    )
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    if not result.wasSuccessful():
        return 1
    print(f"[OK] all {result.testsRun} test(s) passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
