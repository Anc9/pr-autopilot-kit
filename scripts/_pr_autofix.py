#!/usr/bin/env python3
"""Bounded, fail-closed PR auto-fix helpers for `scripts/pr_auto_review.py`."""
from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import hashlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Sequence
import urllib.parse

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import merge_gate  # noqa: E402

DEFAULT_AUTOFIX_TIMEOUT_SEC = 480
DEFAULT_VERIFY_TIMEOUT_SEC = 180
DEFAULT_MAX_VERIFY_RETRIES = 1
DEFAULT_REVIEWER_BOT = "pr-reviewer[bot]"
DEFAULT_CODER_BOT = "pr-coder[bot]"
DEFAULT_GIT_FETCH_TIMEOUT_SEC = 120
DEFAULT_GIT_CLONE_TIMEOUT_SEC = 240
DEFAULT_GIT_CHECKOUT_TIMEOUT_SEC = 180
DEFAULT_GIT_PUSH_TIMEOUT_SEC = 120
DEFAULT_MAX_LOG_BYTES = 24000
DEFAULT_PRIOR_DIFF_MAX_BYTES = 12000
DEFAULT_RUN_LOG_RETRY_DELAYS: tuple[float, ...] = (4.0, 8.0, 15.0)
MAX_CI_LOG_EXTRA_FILES = 3
AUTOFIX_ROUND_SCHEMA = "autofix-round/1"
VALID_AUTOFIX_TRIGGERS: frozenset[str] = frozenset({"p0-review", "ci-failed"})
SUPPORTED_AUTOFIX_ENGINES: tuple[str, ...] = ("agy", "codex")
DEFAULT_AGY_FALLBACK_MODELS: tuple[str, ...] = ("gemini-4-carbon-medium", "gemini-helium-medium")
_AUTOFIX_AGY_DENY_RULES: tuple[str, ...] = (
    "command(*)",
    "mcp(*)",
    "read_url(*)",
    "execute_url(*)",
    "download_url(*)",
)
_AGY_EFFORT_SUFFIXES: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
_LF_STRICT_EXTS: frozenset[str] = frozenset({".py", ".md", ".json", ".yml", ".yaml"})
_PRUNE_DIRS: frozenset[str] = frozenset({".git", ".venv", "venv", "node_modules"})
_COMPANION_TEST_DIRS: frozenset[str] = frozenset({"tests", "devtools/tests"})
_GENERIC_STEMS: frozenset[str] = frozenset({
    "init", "main", "cli", "utils", "helpers", "common", "base",
    "types", "models", "config", "index", "facade", "registry", "runtime", "app", "api",
})
_GENERIC_CONTAINERS: frozenset[str] = frozenset({
    "", ".", "src", "app", "lib", "pkg", "core", "scripts",
    "tools", "devtools", "domains", "workflows", "platforms", "tests",
})
_SHA_40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_SHA_SHORT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_AUTOFIX_MARKER_RE = re.compile(r"<!--\s*pr-autopilot-autofix:pr=(\d+):round=(\d+):base_sha=([0-9a-fA-F]{40}):trigger=([a-zA-Z0-9._-]+)\s*-->")
_AUTOFIX_META_RE = re.compile(r"<!--\s*pr-autopilot-autofix-meta:(\{.*?\})\s*-->", re.DOTALL)
_LEGACY_FIX_SHA_RE = re.compile(r"修复\s*SHA\*\*[：:]\s*`([0-9a-fA-F]{7,40})`")
_REVIEW_FINDING_MD_RE = re.compile(
    r"^\s*\d+\.\s+\*\*\[([A-Za-z0-9_-]+)\]\[([A-Za-z0-9_.-]+)\]\s+(.+?)\*\*\s+[—–-]+\s+`([^`:\r\n]+):(\d+)`",
    re.MULTILINE,
)
_FALLBACK_P0_PATH_RE = re.compile(r"`([A-Za-z0-9_./\\-]+):(\d+)`")
_QUOTED_FILE_RE = re.compile(r'File\s+"([^"\r\n]+)"')
_GENERIC_QUOTED_PATH_RE = re.compile(r"""["']([^"'\r\n]*[./\\][^"'\r\n]*)["']""")
_BACKTICK_TOKEN_RE = re.compile(r"`([^`\r\n]+)`")
_LOG_PATH_TOKEN_RE = re.compile(r"""(?:[A-Za-z]:/+|/+|\./+)?[^\s"'`:;,()\[\]{}<>|*?]+""")
_RUNNER_WS_PREFIX_RE = re.compile(r"^(?:[A-Za-z]:)?/+(?:home/runner/work|__w|[^/\s]+/_work)/[^/\s]+/[^/\s]+/", re.IGNORECASE)
_TRAILING_LINE_COL_RE = re.compile(r"(?::\d+)+$")
_EXIT_CODE_RE = re.compile(
    r"(?:process completed with exit code|exited with code|\b(?:rc|returncode|exit_code|exit)\s*=)\s*(-?\d+)",
    re.IGNORECASE,
)
_UNITTEST_FAIL_RE = re.compile(r"^(?:FAIL|ERROR):\s+([A-Za-z0-9_.-]+)", re.MULTILINE)
_PYTEST_FAIL_RE = re.compile(r"^FAILED\s+([^\s:]+(?:::[^\s]+)+)", re.MULTILINE)
_SUITE_FAIL_RE = re.compile(r"\[FAIL\]\s+suite=([A-Za-z0-9_.-]+)|dev_check\s*\(([^)]+)\):\s*FAIL", re.IGNORECASE)
_GHA_STEP_LINE_RE = re.compile(r"^[^\t\r\n]+\t([^\t\r\n]+)\t\d{4}-\d{2}-\d{2}T[^\r\n]*(?:FAIL|ERROR|Traceback|Exception|exit code)", re.IGNORECASE | re.MULTILINE)
_GUARD_CODE_RE = re.compile(r"\[((?:GUARD|LINT)-[A-Za-z0-9_.-]+|BOM|CRLF|UTF8|JSON|SECRET(?:-FILE)?|LEAK)\]")
_PY_EXC_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*(?:Error|Exception|Expired))\b")
_VOLATILE_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b")
_VOLATILE_HEX_RE = re.compile(r"\b[0-9a-fA-F]{7,40}\b")
_L1_STEP_FAIL_RE = re.compile(r"\|\s*`([A-Za-z0-9_.-]+)`\s*\|\s*\*\*FAIL\*\*\s*\|")
_NON_DRIFT_ERROR_RE = re.compile(r"\[FAIL\]\s+suite=|Traceback \(most recent call last\):|dev_check\s*\([^)]*\):\s*FAIL|FAILED\s*\(", re.IGNORECASE)
_QUOTA_ERROR_RE = re.compile(r"\b429\b|resource_exhausted|quota\s+exceeded|rate[_\s-]?limit|too\s+many\s+requests", re.IGNORECASE)
_TRANSIENT_RUN_LOG_ERR_RE = re.compile(
    r"\blog\s+not\s+found\b|\bhttp\s*(?:404|502|503|504)\b|\bbad\s+gateway\b|\bservice\s+unavailable\b|\btls\s+handshake\s+timeout\b",
    re.IGNORECASE,
)
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_GIT_GH_CRED_ARGS: tuple[str, ...] = (
    "-c",
    "http.https://github.com/.extraheader=",
    "-c",
    "credential.helper=",
    "-c",
    "credential.helper=!gh auth git-credential",
)


def _github_https_remote_url(repo: str) -> str:
    """Return canonical GitHub HTTPS clone URL for a validated `owner/repo` slug."""
    slug = str(repo or "").strip()
    return f"https://github.com/{slug}.git" if _REPO_SLUG_RE.fullmatch(slug) else ""


def resolve_verify_command(af_cfg: dict[str, Any]) -> list[str]:
    """Resolve `review.auto_fix.verify_command` argv array (no shell concatenation)."""
    raw = af_cfg.get("verify_command")
    if isinstance(raw, list) and raw and all(isinstance(t, str) and t.strip() for t in raw):
        return [sys.executable if t.strip() == "{python}" else t for t in raw]
    return [sys.executable, "-X", "utf8", "-B", "tests/run_tests.py"]


def _resolve_temp_dir() -> str | None:
    """Prefer `RUNNER_TEMP` so isolated clones stay on the same drive (NTFS hardlinks)."""
    raw = str(os.environ.get("RUNNER_TEMP") or "").strip()
    return raw if raw and Path(raw).is_dir() else None


def _safe_rmtree(path: Path, *, max_retries: int = 5, retry_delay: float = 0.25, warn_only: bool = False) -> bool:
    """Remove a directory tree safely on Windows/POSIX (chmod read-only .git files + bounded WinError 32 retry)."""
    if not os.path.lexists(str(path)):
        return True

    def _on_error(func: Callable[..., Any], p: str, exc: Any) -> None:
        err = exc if isinstance(exc, BaseException) else exc[1]
        if isinstance(err, FileNotFoundError):
            return
        if func not in (os.unlink, os.remove, os.rmdir):
            raise err
        try:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        try:
            parent = os.path.dirname(p)
            if parent:
                os.chmod(parent, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        except OSError:
            pass
        try:
            func(p)
        except FileNotFoundError:
            return
        except OSError:
            raise err

    last_exc: OSError | None = None
    attempts = max(1, int(max_retries))
    for attempt in range(1, attempts + 1):
        if not os.path.lexists(str(path)):
            return True
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=_on_error)
            else:
                shutil.rmtree(path, onerror=_on_error)
            return True
        except OSError as exc:
            last_exc = exc
            if attempt < attempts and retry_delay > 0:
                time.sleep(retry_delay * attempt)
    if warn_only:
        print(f"[autofix] warning: failed to remove temp dir {path.name}: {last_exc}", file=sys.stderr, flush=True)
        return False
    if last_exc is not None:
        raise last_exc
    return False


def _run_cmd_safe(runner: Callable[..., subprocess.CompletedProcess[str]], cmd: Sequence[str], *, label: str, timeout: int, cwd: Path | None = None) -> tuple[subprocess.CompletedProcess[str] | None, str]:
    kw: dict[str, Any] = {"timeout": timeout}
    if cwd is not None:
        kw["cwd"] = cwd
    try:
        return runner(list(cmd), **kw), ""
    except subprocess.TimeoutExpired:
        return None, f"{label} timed out after {timeout}s"
    except OSError as exc:
        return None, f"{label} failed to launch: {exc}"


def _build_agy_cmd(agy_bin: str, *, mode: str, model: str, effort: str, add_dir: Path, timeout_sec: int, print_msg: str, schema_path: Path | None = None, settings_path: Path | None = None, no_server: bool = True) -> list[str]:
    cmd = [agy_bin]
    if no_server:
        cmd.append("--no-server")
    cmd.extend(["--model", model, "--mode", mode, "--sandbox", "--add-dir", str(add_dir)])
    if settings_path is not None:
        cmd.extend(["--settings", str(settings_path)])
    cmd.extend(["--output-format", "json"])
    if schema_path is not None:
        cmd.extend(["--json-schema", str(schema_path)])
    cmd.extend(["--print-timeout", f"{timeout_sec}s"])
    eff, mlow = effort.strip().lower(), model.strip().lower()
    if eff in _AGY_EFFORT_SUFFIXES and not any(mlow.endswith(f"-{s}") for s in _AGY_EFFORT_SUFFIXES):
        cmd.extend(["--effort", eff])
    cmd.append(f"--print={print_msg}")
    return cmd


def post_pr_comment(repo: str, pr_number: int, body: str, *, bot_role: str = "", gh_bot_path: Path | None = None, prefix: str = "autopilot-note-", runner: Callable[..., subprocess.CompletedProcess[str]]) -> tuple[bool, str]:
    """Post a PR comment via `gh_bot.py pr-comment --as <role>` when given, falling back to `gh pr comment`."""
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", prefix=prefix, suffix=".md", delete=False) as cf:
        cf.write(body)
        cpath = Path(cf.name)
    try:
        role = bot_role.strip()
        if role and gh_bot_path is not None:
            bp = runner([sys.executable, "-X", "utf8", "-B", str(gh_bot_path), "pr-comment", "--as", role, "--pr", str(pr_number), "--body-file", str(cpath)], timeout=30)
            if bp.returncode == 0:
                return True, ""
        proc = runner(["gh", "pr", "comment", str(pr_number), "-R", repo, "--body-file", str(cpath)], timeout=30)
        return (True, "") if proc.returncode == 0 else (False, (proc.stderr or proc.stdout or "").strip()[-240:])
    finally:
        cpath.unlink(missing_ok=True)


def _is_external_golden_drift_only(failure_context: str) -> bool:
    """Return True iff CI failure log shows only external `golden_drift_compare` drift."""
    cleaned = _ANSI_RE.sub("", str(failure_context or "")).strip()
    if not cleaned or cleaned.startswith("... (truncated to last ") or _NON_DRIFT_ERROR_RE.search(cleaned):
        return False
    steps = _L1_STEP_FAIL_RE.findall(cleaned)
    return bool(steps) and all(s == "golden_drift_compare" for s in steps)


def autofix_marker(pr_number: int, round_num: int, base_sha: str, trigger: str) -> str:
    safe_trig = re.sub(r"[^a-zA-Z0-9._-]", "_", trigger.strip() or "unknown")
    return f"<!-- pr-autopilot-autofix:pr={int(pr_number)}:round={int(round_num)}:base_sha={base_sha.lower()}:trigger={safe_trig} -->"


def build_round_metadata(*, pr_number: int, round_num: int, base_sha: str, fix_sha: str, trigger: str, finding_ids: Sequence[str] = (), changed_files: Sequence[str] = (), verify_command: str = "", verify_result: str = "", failure_fingerprint: str = "", supersedes: str | None = None) -> dict[str, Any]:
    norm_files = sorted({nc for raw in changed_files for nc, err in (merge_gate._normalize_repo_rel_path(raw),) if not err and nc})
    norm_fids = [str(f).strip()[:200] for f in finding_ids if str(f).strip()][:20]
    fsha = str(fix_sha or "").strip().lower()
    sup = str(supersedes or "").strip().lower()
    return {
        "schema": AUTOFIX_ROUND_SCHEMA,
        "pr": int(pr_number),
        "round": int(round_num),
        "base_sha": str(base_sha or "").strip().lower(),
        "fix_sha": fsha if _SHA_SHORT_RE.fullmatch(fsha) else "",
        "trigger": re.sub(r"[^a-zA-Z0-9._-]", "_", str(trigger or "").strip() or "unknown"),
        "finding_ids": norm_fids,
        "changed_files": norm_files,
        "verify_command": str(verify_command or "").strip()[:200],
        "verify_result": str(verify_result or "").strip()[:120],
        "failure_fingerprint": str(failure_fingerprint or "").strip()[:320],
        "supersedes": sup if _SHA_SHORT_RE.fullmatch(sup) else None,
    }


def autofix_round_meta_marker(meta: dict[str, Any]) -> str:
    encoded = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c").replace(">", "\\u003e")
    return f"<!-- pr-autopilot-autofix-meta:{encoded} -->"


def trusted_marker_authors(repo: str, *, bot_login: str = DEFAULT_REVIEWER_BOT, coder_login: str = DEFAULT_CODER_BOT) -> frozenset[str]:
    names: set[str] = {"github-actions", "github-actions[bot]"}
    if "/" in repo and (owner := repo.split("/", 1)[0].strip().lower()):
        names.add(owner)
    for raw in (bot_login, coder_login):
        if str(raw or "").strip():
            names.update(merge_gate.reviewer_logins_for(str(raw)))
    return frozenset(names)


def parse_autofix_rounds_from_comments(comments: Sequence[dict[str, Any]], pr_number: int, *, trusted_authors: frozenset[str]) -> list[dict[str, Any]]:
    records: list[tuple[int, int, dict[str, Any]]] = []
    for c_idx, item in enumerate(comments):
        if not isinstance(item, dict):
            continue
        login = str(((item.get("user") or item.get("author") or {}).get("login")) or "").strip().lower()
        if login not in trusted_authors:
            continue
        body = str(item.get("body") or "")
        comment_pairs: set[tuple[int, str]] = set()
        for mm in _AUTOFIX_META_RE.finditer(body):
            try:
                obj = json.loads(mm.group(1))
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(obj, dict) or obj.get("pr") != int(pr_number):
                continue
            rnum = obj.get("round")
            bsha = str(obj.get("base_sha") or "").strip().lower()
            if not (isinstance(rnum, int) and not isinstance(rnum, bool) and rnum >= 1 and _SHA_40_RE.fullmatch(bsha)):
                continue
            rec = build_round_metadata(
                pr_number=int(pr_number),
                round_num=rnum,
                base_sha=bsha,
                fix_sha=str(obj.get("fix_sha") or ""),
                trigger=str(obj.get("trigger") or "unknown"),
                finding_ids=obj.get("finding_ids") if isinstance(obj.get("finding_ids"), list) else (),
                changed_files=obj.get("changed_files") if isinstance(obj.get("changed_files"), list) else (),
                verify_command=str(obj.get("verify_command") or ""),
                verify_result=str(obj.get("verify_result") or ""),
                failure_fingerprint=str(obj.get("failure_fingerprint") or ""),
                supersedes=obj.get("supersedes") if isinstance(obj.get("supersedes"), str) else None,
            )
            comment_pairs.add((rnum, bsha))
            records.append((rnum, c_idx, rec))
        legacy_fix_m = _LEGACY_FIX_SHA_RE.search(body)
        legacy_fix_sha = legacy_fix_m.group(1).lower() if legacy_fix_m else ""
        for lm in _AUTOFIX_MARKER_RE.finditer(body):
            if int(lm.group(1)) != int(pr_number):
                continue
            rnum, bsha = int(lm.group(2)), lm.group(3).lower()
            if rnum < 1 or (rnum, bsha) in comment_pairs:
                continue
            comment_pairs.add((rnum, bsha))
            records.append((
                rnum,
                c_idx,
                build_round_metadata(
                    pr_number=int(pr_number),
                    round_num=rnum,
                    base_sha=bsha,
                    fix_sha=legacy_fix_sha,
                    trigger=lm.group(4),
                    verify_result="unknown",
                ),
            ))
    records.sort(key=lambda entry: (entry[0], entry[1]))
    return [entry[2] for entry in records]


def parse_autofix_markers_from_comments(comments: Sequence[dict[str, Any]], pr_number: int, *, trusted_authors: frozenset[str]) -> tuple[int, set[str]]:
    records = parse_autofix_rounds_from_comments(comments, pr_number, trusted_authors=trusted_authors)
    seen_shas = {r["base_sha"] for r in records}
    max_round = max((int(r["round"]) for r in records), default=0)
    return max(len(seen_shas), max_round), seen_shas


def fetch_autofix_round_history(repo: str, pr_number: int, *, trusted_authors: frozenset[str], runner: Callable[..., subprocess.CompletedProcess[str]]) -> tuple[int | None, set[str], list[dict[str, Any]], str]:
    proc, run_err = _run_cmd_safe(runner, ["gh", "api", "--paginate", f"repos/{repo}/issues/{pr_number}/comments?per_page=100"], label="gh api PR comments", timeout=30)
    if run_err or proc is None:
        return None, set(), [], f"failed to query PR comments for auto-fix round count: {run_err}"
    if proc.returncode != 0:
        return None, set(), [], f"failed to query PR comments for auto-fix round count: {(proc.stderr or proc.stdout or '').strip()[-300:]}"
    items, err = merge_gate._parse_paginated_json_arrays(proc.stdout)
    if err or items is None:
        return None, set(), [], f"invalid PR comments JSON for auto-fix round count: {err}"
    records = parse_autofix_rounds_from_comments(items, pr_number, trusted_authors=trusted_authors)
    seen_shas = {r["base_sha"] for r in records}
    max_round = max((int(r["round"]) for r in records), default=0)
    return max(len(seen_shas), max_round), seen_shas, records, ""


def count_autofix_rounds(repo: str, pr_number: int, *, trusted_authors: frozenset[str], runner: Callable[..., subprocess.CompletedProcess[str]]) -> tuple[int | None, set[str], str]:
    used, seen_shas, _, err = fetch_autofix_round_history(repo, pr_number, trusted_authors=trusted_authors, runner=runner)
    return used, seen_shas, err


def _norm_fp_slug(text: Any, limit: int = 64) -> str:
    cleaned = _VOLATILE_HEX_RE.sub("<hex>", _VOLATILE_TS_RE.sub("<ts>", _ANSI_RE.sub("", str(text or ""))))
    cleaned = re.sub(r"\bline\s+\d+\b", "line", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().lower()
    return cleaned[:limit]


def _fallback_log_sig(text: str) -> str:
    scrubbed = _VOLATILE_HEX_RE.sub("<hex>", _VOLATILE_TS_RE.sub("<ts>", _ANSI_RE.sub("", str(text or ""))))
    scrubbed = re.sub(r"(?::\d+)+", ":<line>", scrubbed)
    scrubbed = re.sub(r"\bline\s+\d+\b", "line", scrubbed, flags=re.IGNORECASE)
    scrubbed = re.sub(r"\brun[s/ #_-]*\d+\b", "run", scrubbed, flags=re.IGNORECASE)
    scrubbed = re.sub(r"\b\d+(?:\.\d+)?s\b", "<dur>", scrubbed)
    scrubbed = re.sub(r"\s+", " ", scrubbed).strip().lower()
    return hashlib.sha256(scrubbed.encode("utf-8", errors="replace")).hexdigest()[:12]


def parse_p0_findings_from_review(failure_context: str, *, review_findings: Sequence[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Extract normalized P0 findings (`severity`, `category`, `path`, `line`, `title`, `finding_id`, `match_key`)."""
    parsed: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _record(sev_raw: Any, cat_raw: Any, path_raw: Any, line_raw: Any, title_raw: Any) -> None:
        norm_p, err = merge_gate._normalize_repo_rel_path(path_raw)
        if err or not norm_p:
            return
        sev = str(sev_raw or "P0").strip().upper() or "P0"
        cat = re.sub(r"[^A-Za-z0-9_.-]", "_", str(cat_raw or "blocking").strip()) or "blocking"
        try:
            line_no = max(0, int(line_raw))
        except (TypeError, ValueError):
            line_no = 0
        title = re.sub(r"\s+", " ", str(title_raw or "").strip())[:160]
        fid = f"{sev}:{cat}:{norm_p}:{line_no}" if line_no > 0 else f"{sev}:{cat}:{norm_p}"
        if fid in seen_ids:
            return
        seen_ids.add(fid)
        parsed.append({
            "severity": sev,
            "category": cat,
            "path": norm_p,
            "line": line_no,
            "title": title,
            "finding_id": fid,
            "match_key": f"{sev}:{cat}:{norm_p}",
        })

    if isinstance(review_findings, Sequence) and not isinstance(review_findings, (str, bytes)):
        for item in review_findings:
            if isinstance(item, dict):
                _record(item.get("severity"), item.get("category"), item.get("path"), item.get("line"), item.get("title"))
    if not parsed:
        cleaned = _ANSI_RE.sub("", str(failure_context or ""))
        for m in _REVIEW_FINDING_MD_RE.finditer(cleaned):
            _record(m.group(1), m.group(2), m.group(4), m.group(5), m.group(3))
        if not parsed:
            for line in cleaned.splitlines():
                if "p0" not in line.lower():
                    continue
                for fm in _FALLBACK_P0_PATH_RE.finditer(line):
                    _record("P0", "review", fm.group(1), fm.group(2), line)
    return parsed


def _iter_raw_log_path_tokens(slash_log: str) -> list[str]:
    out: list[str] = []
    for rx in (_QUOTED_FILE_RE, _BACKTICK_TOKEN_RE, _GENERIC_QUOTED_PATH_RE):
        for m in rx.finditer(slash_log):
            tok = _TRAILING_LINE_COL_RE.sub("", m.group(1).strip())
            if tok and len(tok) <= 300:
                out.append(tok)
    for m in _LOG_PATH_TOKEN_RE.finditer(slash_log):
        tok = _TRAILING_LINE_COL_RE.sub("", m.group(0).strip().rstrip("."))
        if tok:
            out.append(tok)
    return out


def _extract_fingerprint_file_hints(cleaned_log: str) -> list[str]:
    slash_log = cleaned_log.replace("\\", "/")
    hints: set[str] = set()
    for raw_tok in _iter_raw_log_path_tokens(slash_log):
        cand = _RUNNER_WS_PREFIX_RE.sub("", raw_tok).strip()
        if cand.startswith(("a/", "b/")):
            cand = cand[2:]
        if cand.startswith("./"):
            cand = cand[2:]
        if cand.startswith("/") or (len(cand) >= 2 and cand[1] == ":"):
            continue
        norm, err = merge_gate._normalize_repo_rel_path(cand)
        if err or not norm or norm.startswith(".git"):
            continue
        ext = PurePosixPath(norm).suffix.lower()
        if ext in {".py", ".json", ".md", ".yml", ".yaml", ".toml", ".cfg", ".ini", ".sh", ".ps1", ".c", ".h", ".cpp", ".hpp", ".ts", ".js"} or norm in {"VERSION", "CHANGELOG.md", "README.md", "Makefile"}:
            hints.add(norm)
    return sorted(hints)[:8]


def _extract_ci_signal_parts(failure_context: str) -> tuple[list[str], str, list[str], list[str]]:
    cleaned = _ANSI_RE.sub("", str(failure_context or ""))
    steps = sorted(set(_L1_STEP_FAIL_RE.findall(cleaned)))
    if not steps:
        suite_hits = [a or b for a, b in _SUITE_FAIL_RE.findall(cleaned) if (a or b).strip()]
        steps = sorted({s.strip() for s in suite_hits})
    if not steps:
        test_hits = [*_UNITTEST_FAIL_RE.findall(cleaned), *_PYTEST_FAIL_RE.findall(cleaned)]
        steps = sorted({t.strip() for t in test_hits if t.strip()})
    if not steps:
        gha_steps = [s.strip() for s in _GHA_STEP_LINE_RE.findall(cleaned) if s.strip()]
        steps = sorted(set(gha_steps))
    if not steps:
        steps = ["ci-check"]

    raw_rcs = [m.group(1) for m in _EXIT_CODE_RE.finditer(cleaned)]
    nonzero_rcs = [c for c in raw_rcs if c != "0"]
    rc = nonzero_rcs[-1] if nonzero_rcs else (raw_rcs[-1] if raw_rcs else "1")

    err_codes = sorted({*(_GUARD_CODE_RE.findall(cleaned)), *(_PY_EXC_RE.findall(cleaned))})[:6]
    files = _extract_fingerprint_file_hints(cleaned)
    return steps[:5], rc, err_codes, files


def compute_failure_fingerprint(trigger: str, failure_context: str, *, review_findings: Sequence[dict[str, Any]] | None = None) -> str:
    """Compute normalized `failure_fingerprint` (trigger + failed step + exit code + error code / finding-file set)."""
    trig = str(trigger or "unknown").strip().lower()
    if trig == "p0-review":
        findings = parse_p0_findings_from_review(failure_context, review_findings=review_findings)
        if findings:
            sigs = sorted({f"{f['severity']}:{f['category']}:{f['path']}:{_norm_fp_slug(f['title'])}" for f in findings})
            joined = ",".join(sigs)
            if len(joined) > 220:
                joined = f"{joined[:180]}#{hashlib.sha256(joined.encode('utf-8')).hexdigest()[:12]}"
            return f"p0-review|step=ai-review|rc=1|findings={joined}"
        return f"p0-review|step=ai-review|rc=1|sig={_fallback_log_sig(failure_context)}"

    steps, rc, err_codes, files = _extract_ci_signal_parts(failure_context)
    base = f"{trig}|step={','.join(steps)}|rc={rc}|err={','.join(err_codes) or 'none'}|files={','.join(files) or 'none'}"
    if steps == ["ci-check"] and not err_codes and not files:
        base = f"{base}|sig={_fallback_log_sig(failure_context)}"
    if len(base) > 280:
        base = f"{base[:240]}#{hashlib.sha256(base.encode('utf-8')).hexdigest()[:12]}"
    return base


def extract_round_finding_ids(trigger: str, failure_context: str, *, review_findings: Sequence[dict[str, Any]] | None = None) -> list[str]:
    trig = str(trigger or "").strip().lower()
    if trig == "p0-review":
        return [f["finding_id"] for f in parse_p0_findings_from_review(failure_context, review_findings=review_findings)][:20]
    steps, _, err_codes, files = _extract_ci_signal_parts(failure_context)
    ids: list[str] = [*(f"step:{s}" for s in steps if s != "ci-check"), *(f"err:{e}" for e in err_codes), *(f"file:{p}" for p in files)]
    return ids[:20] or [f"ci:{_fallback_log_sig(failure_context)}"]


def compute_unclosed_findings(prior_finding_ids: Sequence[str], current_finding_ids: Sequence[str]) -> list[str]:
    prior_exact = {str(x).strip() for x in prior_finding_ids if str(x).strip()}
    prior_keys = {":".join(p.split(":")[:3]) for p in prior_exact if p.count(":") >= 2}
    unclosed: list[str] = []
    for cur in current_finding_ids:
        c = str(cur).strip()
        if not c:
            continue
        ckey = ":".join(c.split(":")[:3]) if c.count(":") >= 2 else ""
        if c in prior_exact or (ckey and ckey in prior_keys):
            unclosed.append(c)
    return unclosed


def fetch_failed_run_log(
    repo: str,
    run_id: int | str,
    *,
    max_bytes: int = DEFAULT_MAX_LOG_BYTES,
    retry_delays: Sequence[float] = DEFAULT_RUN_LOG_RETRY_DELAYS,
    sleep_fn: Callable[[float], None] = time.sleep,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[str, str]:
    rid = str(run_id or "").strip()
    if not rid.isdigit():
        return "", "missing numeric workflow_run id for failed log retrieval"
    proc: subprocess.CompletedProcess[str] | None = None
    for delay in (*retry_delays, None):
        proc, err = _run_cmd_safe(runner, ["gh", "run", "view", rid, "-R", repo, "--log-failed"], label="gh run view --log-failed", timeout=45)
        if err or proc is None:
            return "", err or "gh run view --log-failed failed"
        if proc.returncode == 0:
            break
        detail = (proc.stderr or proc.stdout or "").strip()[-300:]
        if delay is not None and _TRANSIENT_RUN_LOG_ERR_RE.search(detail):
            sleep_fn(float(delay))
            continue
        return "", f"gh run view --log-failed failed (rc={proc.returncode}): {detail}"
    assert proc is not None
    cleaned = _ANSI_RE.sub("", proc.stdout or "")
    raw, limit = cleaned.encode("utf-8", errors="replace"), max(2048, int(max_bytes))
    if len(raw) > limit:
        tail = raw[-limit:].decode("utf-8", errors="ignore")
        nl = tail.find("\n")
        cleaned = f"... (truncated to last {limit} bytes) ...\n{tail[nl + 1:] if 0 <= nl < 512 else tail}"
    return cleaned.strip(), ""


def parse_porcelain_z_paths(raw: str) -> list[str]:
    tokens, paths, idx = raw.split("\x00"), [], 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if len(entry) < 4:
            continue
        if p1 := entry[3:]:
            paths.append(p1)
        if ("R" in entry[:2] or "C" in entry[:2]):
            if idx < len(tokens) and tokens[idx]:
                paths.append(tokens[idx])
            idx += 1
    return paths


def _has_symlink(root: Path, rel_posix: str) -> bool:
    cur = root
    for part in rel_posix.split("/"):
        if part in ("", "."):
            continue
        cur = cur / part
        try:
            if cur.is_symlink():
                return True
        except OSError:
            return True
    return False


def normalize_fix_workspace_lf(fix_dir: Path, protected_paths: Sequence[str], *, allow_protected_paths: bool = False, runner: Callable[..., subprocess.CompletedProcess[str]]) -> list[str]:
    """Auto-normalize UTF-8 BOM and CRLF/CR to UTF-8 no-BOM LF on modified non-protected text files."""
    proc = runner(["git", "-c", "core.quotepath=false", "-C", str(fix_dir), "status", "--porcelain=v1", "-z", "-uall"], timeout=30)
    if proc.returncode != 0:
        return []
    normalized: list[str] = []
    for raw_p in parse_porcelain_z_paths(proc.stdout or ""):
        norm, err = merge_gate._normalize_repo_rel_path(raw_p)
        if err or norm == ".git" or norm.startswith(".git/") or _has_symlink(fix_dir, norm):
            continue
        if not allow_protected_paths and merge_gate.matches_protected_path(norm, protected_paths) is not None:
            continue
        fp = fix_dir / norm
        if not fp.is_file() or fp.suffix.lower() not in _LF_STRICT_EXTS:
            continue
        try:
            data = fp.read_bytes()
        except OSError:
            continue
        if not (data.startswith(b"\xef\xbb\xbf") or b"\r" in data):
            continue
        fixed = data.removeprefix(b"\xef\xbb\xbf").replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        if fixed == data:
            continue
        try:
            fixed.decode("utf-8", errors="strict")
            fp.write_bytes(fixed)
            normalized.append(norm)
        except (UnicodeDecodeError, OSError):
            continue
    if normalized:
        print(f"[autofix] normalized UTF-8/LF in {len(normalized)} file(s): {', '.join(normalized[:10])}", file=sys.stderr, flush=True)
    return normalized


def _has_workspace_changes(fix_dir: Path, runner: Callable[..., subprocess.CompletedProcess[str]]) -> bool:
    proc = runner(["git", "-c", "core.quotepath=false", "-C", str(fix_dir), "status", "--porcelain=v1", "-z", "-uall"], timeout=30)
    return proc.returncode == 0 and bool(parse_porcelain_z_paths(proc.stdout or ""))


def _list_head_tracked_files(fix_dir: Path, *, runner: Callable[..., subprocess.CompletedProcess[str]]) -> tuple[set[str], str]:
    proc, err = _run_cmd_safe(runner, ["git", "-c", "core.quotepath=false", "-C", str(fix_dir), "ls-tree", "-r", "--name-only", "-z", "HEAD"], label="git ls-tree HEAD", timeout=30)
    if err or proc is None:
        return set(), err or "git ls-tree HEAD failed"
    if proc.returncode != 0:
        return set(), f"git ls-tree HEAD failed: {(proc.stderr or proc.stdout or '').strip()[-200:]}"
    tracked: set[str] = set()
    for raw in (proc.stdout or "").split("\x00"):
        if not raw:
            continue
        norm, nerr = merge_gate._normalize_repo_rel_path(raw)
        if not nerr and norm:
            tracked.add(norm)
    return tracked, ""


def is_companion_test_path(rel_path: str) -> bool:
    """Return True iff `rel_path` normalizes to `tests/test_*.py` or `devtools/tests/test_*.py`."""
    norm, err = merge_gate._normalize_repo_rel_path(rel_path)
    if err or not norm:
        return False
    p = PurePosixPath(norm)
    if p.parent.as_posix() not in _COMPANION_TEST_DIRS:
        return False
    return bool(re.fullmatch(r"test_[A-Za-z0-9_.-]+\.py", p.name)) and len(p.stem) > len("test_")


def _matches_companion_test_stem(test_norm: str, anchor_files: Sequence[str] | set[str]) -> bool:
    tbody = PurePosixPath(test_norm).stem.lower()[len("test_"):]
    if not tbody:
        return False
    wrapped_tbody = f"_{tbody}_"
    for raw_anchor in anchor_files:
        norm_a, err = merge_gate._normalize_repo_rel_path(raw_anchor)
        if err or not norm_a:
            continue
        if norm_a == test_norm:
            return True
        ap = PurePosixPath(norm_a)
        raw_stem = ap.stem.lower()
        stem = raw_stem.lstrip("_")
        if stem.startswith("test_") and len(stem) > 5:
            stem = stem[5:]
        parent_seg = ap.parent.name.lstrip("_").lower()
        if stem and stem not in _GENERIC_STEMS and len(stem) >= 2 and f"_{stem}_" in wrapped_tbody:
            return True
        if stem and tbody == stem:
            return True
        if parent_seg and stem and f"_{parent_seg}_{stem}_" in wrapped_tbody:
            return True
        if parent_seg and parent_seg not in _GENERIC_CONTAINERS and len(parent_seg) >= 3 and f"_{parent_seg}_" in wrapped_tbody:
            return True
    return False


def is_deterministic_companion_test(
    rel_path: str,
    anchor_files: Sequence[str] | set[str],
    *,
    fix_dir: Path,
    protected_paths: Sequence[str],
    allow_protected_paths: bool = False,
    head_files: set[str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> bool:
    norm, err = merge_gate._normalize_repo_rel_path(rel_path)
    if err or not is_companion_test_path(norm) or not anchor_files:
        return False
    if not allow_protected_paths and merge_gate.matches_protected_path(norm, protected_paths) is not None:
        return False
    if not (fix_dir / norm).is_file():
        return False
    if _matches_companion_test_stem(norm, anchor_files):
        return True
    if runner is None or (head_files is not None and norm not in head_files):
        return False
    proc, perr = _run_cmd_safe(runner, ["git", "-C", str(fix_dir), "show", f"HEAD:{norm}"], label=f"git show HEAD:{norm}", timeout=15)
    if perr or proc is None or proc.returncode != 0 or not proc.stdout:
        return False
    head_text = proc.stdout
    for raw_anchor in anchor_files:
        norm_a, aerr = merge_gate._normalize_repo_rel_path(raw_anchor)
        if aerr or not norm_a:
            continue
        if norm_a in head_text:
            return True
        ap = PurePosixPath(norm_a)
        if norm_a.endswith(".py") and "/" in norm_a:
            dotted = norm_a[:-3].replace("/", ".")
            if dotted in head_text:
                return True
        raw_stem = ap.stem
        clean_stem = raw_stem.lstrip("_").lower()
        if len(clean_stem) >= 4 and clean_stem not in _GENERIC_STEMS and re.search(rf"\b{re.escape(raw_stem)}\b", head_text):
            return True
    return False


def extract_ci_log_repo_files(
    failure_context: str,
    head_files: set[str],
    protected_paths: Sequence[str],
    *,
    allow_protected_paths: bool = False,
    fix_dir: Path | None = None,
    repo_name: str = "",
) -> set[str]:
    """Extract normalized, non-protected, `HEAD`-verified in-repo files explicitly cited in CI failure logs."""
    if not failure_context or not head_files:
        return set()
    allowed_head: dict[str, str] = {}
    by_basename: dict[str, list[str]] = {}
    for hf in head_files:
        if not allow_protected_paths and merge_gate.matches_protected_path(hf, protected_paths) is not None:
            continue
        allowed_head[hf.lower()] = hf
        bname = PurePosixPath(hf).name.lower()
        by_basename.setdefault(bname, []).append(hf)
    for cands in by_basename.values():
        cands.sort(key=len, reverse=True)

    known_roots: set[str] = set()
    if fix_dir is not None:
        known_roots.add(fix_dir.name.lower())
        for resolved in (fix_dir,):
            try:
                known_roots.add(resolved.resolve().as_posix().rstrip("/").lower())
            except OSError:
                pass
    if repo_name:
        slug_tail = repo_name.strip().rstrip("/").split("/")[-1].lower()
        if slug_tail:
            known_roots.add(slug_tail)

    cleaned = _ANSI_RE.sub("", failure_context).replace("\\", "/")
    matched: set[str] = set()
    for raw_tok in _iter_raw_log_path_tokens(cleaned):
        collapsed = re.sub(r"/+", "/", raw_tok).rstrip("/")
        if not collapsed:
            continue
        is_abs = collapsed.startswith("/") or (len(collapsed) >= 3 and collapsed[1] == ":" and collapsed[2] == "/")
        if not is_abs:
            rel_cand = collapsed[2:] if collapsed.startswith("./") else collapsed
            norm, err = merge_gate._normalize_repo_rel_path(rel_cand)
            if not err and norm.lower() in allowed_head:
                matched.add(allowed_head[norm.lower()])
                continue
            if rel_cand.startswith(("a/", "b/")):
                norm2, err2 = merge_gate._normalize_repo_rel_path(rel_cand[2:])
                if not err2 and norm2.lower() in allowed_head:
                    matched.add(allowed_head[norm2.lower()])
            continue

        stripped_runner = _RUNNER_WS_PREFIX_RE.sub("", collapsed)
        if stripped_runner != collapsed:
            norm_r, err_r = merge_gate._normalize_repo_rel_path(stripped_runner)
            if not err_r and norm_r.lower() in allowed_head:
                matched.add(allowed_head[norm_r.lower()])
                continue

        tok_low = collapsed.lower()
        bname = tok_low.rsplit("/", 1)[-1]
        for cand in by_basename.get(bname, ()):
            cand_low = cand.lower()
            suffix = "/" + cand_low
            if not tok_low.endswith(suffix):
                continue
            if "/" in cand:
                matched.add(cand)
                break
            prefix = tok_low[: -len(suffix)]
            parent_dir = prefix.rsplit("/", 1)[-1] if "/" in prefix else prefix
            if prefix in known_roots or (parent_dir and parent_dir in known_roots):
                matched.add(cand)
                break
    return matched


def compute_prior_round_diff(
    fix_dir: Path,
    base_sha: str,
    fix_sha: str,
    *,
    head_sha: str = "",
    remote_url: str = "",
    max_bytes: int = DEFAULT_PRIOR_DIFF_MAX_BYTES,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> str:
    bsha = str(base_sha or "").strip().lower()
    fsha = str(fix_sha or head_sha or "").strip().lower()
    if not (_SHA_SHORT_RE.fullmatch(bsha) and _SHA_SHORT_RE.fullmatch(fsha)) or bsha == fsha:
        return ""
    proc, err = _run_cmd_safe(
        runner,
        ["git", "-c", "core.quotepath=false", "-C", str(fix_dir), "diff", "--stat", "--patch", "--no-renames", "--unified=3", f"{bsha}..{fsha}"],
        label="git diff prior autofix round",
        timeout=30,
    )
    if (err or proc is None or proc.returncode != 0):
        fp, ferr = _run_cmd_safe(runner, ["git", *_GIT_GH_CRED_ARGS, "-C", str(fix_dir), "fetch", "--no-tags", "origin", bsha], label="git fetch prior base_sha", timeout=45)
        if (ferr or fp is None or fp.returncode != 0) and remote_url:
            _run_cmd_safe(runner, ["git", *_GIT_GH_CRED_ARGS, "-C", str(fix_dir), "fetch", "--no-tags", "--", remote_url, bsha], label="git fetch prior base_sha via remote URL", timeout=45)
        proc, err = _run_cmd_safe(
            runner,
            ["git", "-c", "core.quotepath=false", "-C", str(fix_dir), "diff", "--stat", "--patch", "--no-renames", "--unified=3", f"{bsha}..{fsha}"],
            label="git diff prior autofix round",
            timeout=30,
        )
    if err or proc is None or proc.returncode != 0:
        return ""
    raw = (proc.stdout or "").strip().encode("utf-8", errors="replace")
    cap = max(1024, int(max_bytes))
    if len(raw) <= cap:
        return raw.decode("utf-8", errors="replace")
    cut = raw.rfind(b"\n", 0, cap)
    sliced = raw[: cut + 1] if cut >= cap // 2 else raw[:cap]
    return sliced.decode("utf-8", errors="replace") + f"\n... [prior round diff truncated at {len(sliced)} of {len(raw)} bytes] ..."


def inspect_fix_workspace(
    fix_dir: Path,
    protected_paths: Sequence[str],
    *,
    allow_protected_paths: bool = False,
    trigger: str = "",
    changed_files: Sequence[str] | None = None,
    finding_files: Sequence[str] | None = None,
    failure_context: str = "",
    repo_name: str = "",
    max_ci_extra_files: int = MAX_CI_LOG_EXTRA_FILES,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[list[str], list[str]]:
    """Validate candidate auto-fix changes inside `fix_dir` (fail-closed, including allowed-file whitelist)."""
    proc = runner(["git", "-c", "core.quotepath=false", "-C", str(fix_dir), "status", "--porcelain=v1", "-z", "-uall"], timeout=30)
    if proc.returncode != 0:
        return [], [f"git status failed in fix workspace: {(proc.stderr or proc.stdout).strip()}"]
    raw_paths = parse_porcelain_z_paths(proc.stdout or "")
    if not raw_paths:
        return [], ["auto-fix produced no file changes"]
    errors: list[str] = []
    touched: set[str] = set()
    for raw_p in raw_paths:
        norm, err = merge_gate._normalize_repo_rel_path(raw_p)
        if err:
            errors.append(f"unsafe changed path: {err}")
            continue
        if norm == ".git" or norm.startswith(".git/"):
            errors.append(f"refusing internal .git mutation: {norm}")
            continue
        touched.add(norm)
        if _has_symlink(fix_dir, norm):
            errors.append(f"symlink path forbidden in auto-fix: {norm}")
            continue
        if not allow_protected_paths and (hit := merge_gate.matches_protected_path(norm, protected_paths)) is not None:
            errors.append(f"auto-fix modified protected path: {norm} (rule: {hit})")
        fp = fix_dir / norm
        if fp.is_file() and fp.suffix.lower() in _LF_STRICT_EXTS:
            try:
                data = fp.read_bytes()
            except OSError as exc:
                errors.append(f"cannot read modified file {norm}: {exc}")
                continue
            if data.startswith(b"\xef\xbb\xbf"):
                errors.append(f"UTF-8 BOM introduced in {norm}")
            if b"\r\n" in data:
                errors.append(f"CRLF line endings introduced in {norm}")
    raw_diff = runner(["git", "-C", str(fix_dir), "diff", "HEAD", "--raw"], timeout=30)
    if raw_diff.returncode != 0:
        errors.append("git diff HEAD --raw failed in fix workspace")
    else:
        for line in (raw_diff.stdout or "").splitlines():
            if line.startswith(":") and "160000" in line.split("\t", 1)[0]:
                errors.append(f"submodule gitlink change forbidden in auto-fix: {line[:100]}")

    sorted_touched = sorted(touched)
    if changed_files is not None or trigger:
        trig = str(trigger or "").strip().lower()
        base_allowed = {
            nc
            for raw in (changed_files or ())
            for nc, nerr in (merge_gate._normalize_repo_rel_path(raw),)
            if not nerr and nc and (allow_protected_paths or merge_gate.matches_protected_path(nc, protected_paths) is None)
        }
        for norm in sorted_touched:
            if merge_gate.is_test_file_path(norm) and not (fix_dir / norm).is_file():
                errors.append(f"auto-fix is forbidden from deleting test file: {norm}")
        remaining = [p for p in sorted_touched if p not in base_allowed]
        if remaining:
            for norm in remaining:
                if not (fix_dir / norm).is_file():
                    errors.append(f"auto-fix cannot delete baseline repository file outside PR changed_files: {norm}")
            if trig == "p0-review":
                p0_allowed = {
                    nc
                    for raw in (finding_files or ())
                    for nc, nerr in (merge_gate._normalize_repo_rel_path(raw),)
                    if not nerr and nc and (allow_protected_paths or merge_gate.matches_protected_path(nc, protected_paths) is None)
                }
                anchors = base_allowed | p0_allowed
                head_files: set[str] | None = None
                for norm in remaining:
                    if norm in p0_allowed:
                        continue
                    if is_companion_test_path(norm) and not _matches_companion_test_stem(norm, anchors) and head_files is None:
                        head_files, ls_err = _list_head_tracked_files(fix_dir, runner=runner)
                        if ls_err:
                            errors.append(f"failed to inspect HEAD file tree for scope validation: {ls_err}")
                    if is_deterministic_companion_test(norm, anchors, fix_dir=fix_dir, protected_paths=protected_paths, allow_protected_paths=allow_protected_paths, head_files=head_files, runner=runner):
                        continue
                    errors.append(
                        f"out-of-scope file modified for p0-review: {norm} "
                        "(allowed: PR changed_files, P0 finding target files, or deterministic companion test under tests/test_*.py or devtools/tests/test_*.py)"
                    )
            elif trig == "ci-failed":
                cap = max(0, int(max_ci_extra_files))
                head_files_ci, ls_err = _list_head_tracked_files(fix_dir, runner=runner)
                if ls_err:
                    errors.append(f"failed to inspect HEAD file tree for ci-failed scope validation: {ls_err}")
                ci_log_hits = extract_ci_log_repo_files(
                    failure_context,
                    head_files_ci,
                    protected_paths,
                    allow_protected_paths=allow_protected_paths,
                    fix_dir=fix_dir,
                    repo_name=repo_name,
                )
                ci_extra: list[str] = []
                deferred: list[str] = []
                for norm in remaining:
                    if is_deterministic_companion_test(norm, base_allowed, fix_dir=fix_dir, protected_paths=protected_paths, allow_protected_paths=allow_protected_paths, head_files=head_files_ci, runner=runner):
                        continue
                    if norm in ci_log_hits:
                        ci_extra.append(norm)
                    else:
                        deferred.append(norm)
                extended_anchors = base_allowed | set(ci_extra)
                for norm in deferred:
                    if ci_extra and is_deterministic_companion_test(norm, extended_anchors, fix_dir=fix_dir, protected_paths=protected_paths, allow_protected_paths=allow_protected_paths, head_files=head_files_ci, runner=runner):
                        continue
                    errors.append(
                        f"out-of-scope file modified for ci-failed without CI failure log evidence: {norm} "
                        f"(allowed: PR changed_files, <= {cap} in-repo non-protected files explicitly cited in CI failure log, or deterministic companion test under tests/test_*.py or devtools/tests/test_*.py)"
                    )
                if len(ci_extra) > cap:
                    errors.append(
                        f"ci-failed auto-fix modified {len(ci_extra)} extra CI-referenced files (max {cap} allowed): {', '.join(ci_extra)}"
                    )
            else:
                errors.append(f"unsupported auto-fix trigger {trigger!r} for workspace scope validation (fail-closed)")
    return sorted_touched, errors


def build_autofix_prompt(*, pr_number: int, title: str, head_sha: str, round_num: int, max_rounds: int, trigger: str, changed_files: Sequence[str], protected_paths: Sequence[str], failure_context: str, reviewer_login: str = DEFAULT_REVIEWER_BOT, coder_login: str = DEFAULT_CODER_BOT, verify_cmd_display: str = "configured local verification command", engine: str = "agy", verify_failure_context: str = "", finding_files: Sequence[str] = (), prior_round_context: dict[str, Any] | None = None) -> str:
    files_md = "\n".join(f"- `{f}`" for f in changed_files[:80]) or "(none)"
    prot_md = "\n".join(f"- `{p}`" for p in protected_paths) or "(none)"
    desc = f"blocking `P0` review finding(s) from `{reviewer_login}`" if trigger == "p0-review" else "failing `PR Check` CI step(s)"
    if trigger == "p0-review":
        extra_p0 = [f for f in finding_files if f not in set(changed_files)]
        p0_hint = f", explicit P0 finding file(s) ({', '.join(f'`{p}`' for p in extra_p0)})" if extra_p0 else ", explicit P0 finding file(s)"
        scope_rule = (
            f"8. **STRICT FILE WHITELIST (`p0-review`)**: Modify ONLY PR Changed Files{p0_hint}, or their deterministic companion test files "
            "(`tests/test_*.py` or `devtools/tests/test_*.py`). Touching any other file will be hard-rejected (`autofix-rejected`).\n"
        )
    else:
        scope_rule = (
            f"8. **STRICT FILE WHITELIST (`ci-failed`)**: Modify ONLY PR Changed Files, at most {MAX_CI_LOG_EXTRA_FILES} existing non-protected in-repo files "
            "explicitly cited in the CI failure log below, or their deterministic companion test files (`tests/test_*.py` or `devtools/tests/test_*.py`). "
            "Touching any other file will be hard-rejected (`autofix-rejected`).\n"
        )
    if str(engine or "agy").strip().lower() == "codex":
        tool_rule = (
            "6. Edit ONLY repository files inside the workspace using direct file read/patch tools; do NOT run shell/test/verification commands or MCP tools, "
            "and NEVER run `git commit`, `git push`, or modify `.git/`. "
            f"The harness will run `{verify_cmd_display}`, verify the diff, commit, and push automatically.\n"
        )
    else:
        tool_rule = (
            "6. Shell/command, MCP (including `agy-fast` / `mcp_*`), and web/URL tools are DISABLED in headless auto-fix mode "
            "(do NOT invoke Bash, terminal commands, MCP tools, or web fetch tools, even read-only ones); use ONLY built-in file read/search/edit tools. "
            f"The harness will run `{verify_cmd_display}`, verify the diff, commit, and push automatically.\n"
        )
    prior_sec = ""
    if round_num >= 2 and isinstance(prior_round_context, dict) and prior_round_context:
        p_round = prior_round_context.get("round", round_num - 1)
        p_base = str(prior_round_context.get("base_sha") or "")[:12] or "unknown"
        p_fix = str(prior_round_context.get("fix_sha") or head_sha)[:12] or "unknown"
        p_trig = str(prior_round_context.get("trigger") or "unknown")
        p_verify = str(prior_round_context.get("verify_result") or "unknown")
        p_vcmd = str(prior_round_context.get("verify_command") or "").strip()
        p_vdisp = f"`{p_verify}` (`{p_vcmd}`)" if p_vcmd else f"`{p_verify}`"
        p_files = ", ".join(f"`{p}`" for p in (prior_round_context.get("changed_files") or ())) or "(not recorded)"
        p_fids = ", ".join(f"`{fid}`" for fid in (prior_round_context.get("finding_ids") or ())) or "(none)"
        unclosed = prior_round_context.get("unclosed_findings") or ()
        active = prior_round_context.get("current_finding_ids") or ()
        unclosed_md = ", ".join(f"`{fid}`" for fid in (unclosed or active)) or "(see Failure Evidence below)"
        carry_label = "Carry-Over Unclosed Findings" if unclosed else "Active Blocking Findings"
        p_diff = str(prior_round_context.get("diff_summary") or "").strip()
        diff_block = f"```diff\n{p_diff}\n```" if p_diff else "*(prior commit diff unavailable; inspect current files directly)*"
        prior_sec = (
            f"## Prior Auto-Fix Round Summary (Round {p_round})\n"
            f"- **Prior Trigger**: `{p_trig}` | **Commits**: `{p_base}..{p_fix}`\n"
            f"- **Prior Changed Files**: {p_files}\n"
            f"- **Prior Local Verification**: {p_vdisp}\n"
            f"- **Prior Finding IDs**: {p_fids}\n"
            f"- **{carry_label}**: {unclosed_md}\n"
            "- **Anti-Oscillation Rule**: Do NOT revert valid fixes from the prior round or repeat an ineffective patch; resolve the remaining root cause within the allowed file whitelist, or exit without edits if human design changes are required.\n\n"
            f"### Prior Round Diff (`{p_base}..{p_fix}`)\n{diff_block}\n\n"
        )
    verify_sec = (
        f"\n## Previous Local Verification Failure (Repair Existing Workspace Edits)\n"
        f"Your previous edit in this workspace failed `{verify_cmd_display}`. Inspect the current uncommitted diff/files, keep valid parts of the fix, and resolve the remaining failure:\n"
        f"```text\n{verify_failure_context.strip()}\n```\n"
        if verify_failure_context.strip()
        else ""
    )
    return (
        f"You are `{coder_login}`, performing bounded automated fix **round {round_num}/{max_rounds}** "
        f"for PR #{pr_number} (`{title}`, head `{head_sha[:12]}`).\n\n"
        f"## Failure Trigger\nFix ONLY the verified root cause behind the {desc} below.\n\n"
        "## Hard Rules (Fail-Closed)\n"
        "1. Make the **minimal, surgical KISS edit** directly addressing the root cause. Do NOT refactor unrelated code.\n"
        f"2. **NEVER modify, create, or delete any protected path**:\n{prot_md}\n"
        "3. Keep `.py`, `.md`, `.json`, `.yml`, `.yaml` files strictly **UTF-8 without BOM** and **LF (`\\n`)** line endings.\n"
        "4. Respect the repository's existing dependency policy and runtime constraints.\n"
        "5. Do NOT weaken assertions, delete tests, or suppress real lint checks to hide a bug.\n"
        f"{tool_rule}"
        "7. If a real fix requires editing a protected path or human product decision, exit WITHOUT editing files and explain why.\n"
        f"{scope_rule}\n"
        f"{prior_sec}"
        f"## PR Changed Files ({len(changed_files)})\n{files_md}\n\n"
        f"## Failure Evidence\n```text\n{failure_context.strip()}\n```\n"
        f"{verify_sec}"
    )


def _compact_snippet(raw: Any, limit: int, *, tail: bool = False, both: bool = False) -> str:
    txt = re.sub(r"\s+", " ", _ANSI_RE.sub("", str(raw or ""))).strip()
    if len(txt) <= limit:
        return txt
    if both:
        head_n = limit // 2
        return f"{txt[:head_n]} ... {txt[-(limit - head_n):]}"
    return f"...{txt[-limit:]}" if tail else f"{txt[:limit]}..."


def _summarize_agy_output(stdout: str, stderr: str) -> tuple[bool, str]:
    raw_out = (stdout or "").strip()
    err_snip = _compact_snippet(stderr, 200, tail=True)
    if not raw_out:
        return True, f"empty stdout, stderr={err_snip}" if err_snip else "empty stdout"
    try:
        env = json.loads(raw_out)
    except json.JSONDecodeError:
        out_snip = _compact_snippet(raw_out, 300, tail=True)
        return True, f"non-json stdout={out_snip}" + (f", stderr={err_snip}" if err_snip else "")
    if not isinstance(env, dict):
        out_snip = _compact_snippet(raw_out, 300)
        return True, f"unexpected json={out_snip}" + (f", stderr={err_snip}" if err_snip else "")
    meta: list[str] = []
    status = str(env.get("status") or "").strip().upper()
    if status:
        meta.append(f"status={status}")
    if (turns := env.get("num_turns")) is not None and not isinstance(turns, bool):
        meta.append(f"turns={turns}")
    if isinstance(dur := env.get("duration_seconds"), (int, float)) and not isinstance(dur, bool):
        meta.append(f"duration={dur:.1f}s")
    if cid := str(env.get("conversation_id") or "").strip():
        meta.append(f"cid={cid}")
    if isinstance(denied := env.get("denied_actions"), list) and denied:
        labels = [
            f"{d.get('action')}:{d.get('display_name')}" if isinstance(d, dict) and d.get("display_name") else (str(d.get("action")) if isinstance(d, dict) else str(d))
            for d in denied[:5]
        ]
        meta.append(f"denied=[{', '.join(labels)}]")
    resp = _compact_snippet(env.get("response") or "", 700, both=True)
    if status and status != "SUCCESS":
        head = f"agy auto-fix {', '.join(meta)}" if meta else f"agy auto-fix status={status}"
        detail = resp or (f"stderr={err_snip}" if err_snip else "(empty response)")
        return False, f"{head}: {detail}"
    parts = [*meta, f"response={resp}" if resp else "response=(empty)"]
    if err_snip:
        parts.append(f"stderr={err_snip}")
    return True, ", ".join(parts)


def _agy_output_needs_retry(stdout: str) -> bool:
    raw = (stdout or "").strip()
    if not raw:
        return True
    try:
        env = json.loads(raw)
    except json.JSONDecodeError:
        return False
    if not isinstance(env, dict):
        return False
    status = str(env.get("status") or "").strip().upper()
    if status and status != "SUCCESS":
        return False
    resp = str(env.get("response") or "").strip()
    denied = env.get("denied_actions")
    return (not resp) or (isinstance(denied, list) and bool(denied) and not resp)


def _is_engine_noop_glitch(diag: str) -> bool:
    txt = str(diag or "")
    return "empty stdout" in txt or ("denied=[" in txt and "response=(empty)" in txt)


def _is_quota_error(text: str) -> bool:
    return bool(_QUOTA_ERROR_RE.search(str(text or "")))


def resolve_autofix_candidates(af_cfg: dict[str, Any], *, agy_bin: str = "", codex_bin: str = "") -> tuple[list[dict[str, str]], str]:
    """Resolve ordered deduplicated auto-fix engine/model fallback chain."""
    af_engine = str(af_cfg.get("engine") or "agy").strip().lower()
    if af_engine not in SUPPORTED_AUTOFIX_ENGINES:
        return [], f"unsupported auto_fix.engine {af_engine!r} (expected one of {list(SUPPORTED_AUTOFIX_ENGINES)})"
    primary_model = str(af_cfg.get("model") or ("gemini-4-neon-medium" if af_engine == "agy" else "")).strip()
    primary_effort = str(af_cfg.get("effort") or "medium").strip()

    candidates: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(eng: str, mod: str, eff: str) -> None:
        if eng == "agy" and not agy_bin:
            return
        if eng == "codex" and not codex_bin:
            return
        key = (eng, mod.lower())
        if key in seen:
            return
        seen.add(key)
        candidates.append({"engine": eng, "model": mod, "effort": eff})

    _add(af_engine, primary_model, primary_effort)
    if "fallback_models" in af_cfg:
        raw_fbs = af_cfg.get("fallback_models") or []
        fb_models = [str(m).strip() for m in raw_fbs if isinstance(m, str) and m.strip()] if isinstance(raw_fbs, (list, tuple)) else []
    elif af_engine == "agy" and primary_model.lower().startswith("gemini-"):
        fb_models = list(DEFAULT_AGY_FALLBACK_MODELS)
    else:
        fb_models = []
    for fb_mod in fb_models:
        _add(af_engine, fb_mod, primary_effort)

    if "fallback_engine" in af_cfg:
        raw_fe = af_cfg.get("fallback_engine")
        fb_engine = "" if (raw_fe is False or raw_fe is None) else str(raw_fe).strip().lower()
    else:
        fb_engine = "codex" if af_engine == "agy" else ""
    if fb_engine and fb_engine not in ("none", "false", "off") and fb_engine in SUPPORTED_AUTOFIX_ENGINES and fb_engine != af_engine:
        if fb_engine == "codex":
            fb_mod = str(af_cfg.get("fallback_codex_model") or "").strip()
            fb_eff = str(af_cfg.get("fallback_codex_effort") or primary_effort or "medium").strip()
        else:
            fb_mod = str(af_cfg.get("fallback_agy_model") or "gemini-4-neon-medium").strip()
            fb_eff = str(af_cfg.get("fallback_agy_effort") or primary_effort or "medium").strip()
        _add(fb_engine, fb_mod, fb_eff)

    if not candidates:
        return [], f"`{af_engine}` executable not found for auto-fix."
    return candidates, ""


def run_agy_fix(agy_bin: str, prompt: str, *, work_dir: Path, model: str, effort: str, timeout_sec: int = DEFAULT_AUTOFIX_TIMEOUT_SEC, max_attempts: int = 2, has_changes_fn: Callable[[], bool] | None = None, clock_fn: Callable[[], float] = time.monotonic, runner: Callable[..., subprocess.CompletedProcess[str]]) -> tuple[bool, str]:
    tmp = Path(tempfile.mkdtemp(prefix="autopilot-agy-fix-"))
    try:
        prompt_path = tmp / "autofix-prompt.md"
        prompt_path.write_text(prompt, encoding="utf-8", newline="\n")
        settings_path = tmp / "agy-settings.json"
        # Explicitly deny shell/MCP/web tools so headless `accept-edits` returns a tool error
        # instead of auto-denying an interactive prompt and exiting rc=0 with empty output.
        settings_path.write_text(json.dumps({"permissions": {"deny": list(_AUTOFIX_AGY_DENY_RULES)}}), encoding="utf-8", newline="\n")
        tsec = max(60, int(timeout_sec))
        attempts = max(1, int(max_attempts))
        deadline = clock_fn() + tsec
        last_diag = ""
        for attempt in range(1, attempts + 1):
            remaining = tsec if attempt == 1 else int(deadline - clock_fn())
            if attempt > 1 and remaining < 60:
                break
            retry_hint = (
                " Previous attempt exited with empty output or a tool permission soft-deny without modifying files; "
                "NEVER call Bash/shell/command, MCP (`agy-fast` / `mcp_*`), or web tools — use ONLY built-in file read/search/edit tools inside the workspace."
                if attempt > 1
                else ""
            )
            msg = (
                f"Read and apply the minimal auto-fix instructions in {prompt_path}. "
                "Use ONLY built-in file read/search/edit tools inside the workspace; NEVER call Bash/shell/command, MCP (`agy-fast` / `mcp_*`), or web/URL tools (even read-only ones) or git commit/push. "
                f"Finish within {max(60, remaining - 60)}s (at most ~20 targeted reads/edits) and summarize what you changed.{retry_hint}"
            )
            cmd = _build_agy_cmd(agy_bin, mode="accept-edits", model=model, effort=effort, add_dir=tmp, settings_path=settings_path, timeout_sec=remaining, print_msg=msg)
            try:
                proc = runner(cmd, cwd=work_dir, input_text="", timeout=remaining + 30)
            except subprocess.TimeoutExpired:
                return False, f"agy auto-fix timed out after {remaining}s"
            except (FileNotFoundError, OSError) as exc:
                return False, f"failed to launch agy auto-fix: {exc}"
            if proc.returncode != 0:
                return False, f"agy auto-fix exited rc={proc.returncode}: {(proc.stderr or proc.stdout or '').strip()[-400:]}"
            ok, diag = _summarize_agy_output(proc.stdout or "", proc.stderr or "")
            if not ok:
                return False, diag
            last_diag = diag
            if attempt < attempts and _agy_output_needs_retry(proc.stdout or "") and (has_changes_fn is None or not has_changes_fn()):
                print(f"[autofix] agy attempt {attempt}/{attempts} returned empty/soft-denied output ({diag}); retrying within budget", file=sys.stderr, flush=True)
                continue
            return True, diag
        return True, last_diag
    finally:
        _safe_rmtree(tmp, warn_only=True)


def run_codex_fix(codex_bin: str, prompt: str, *, work_dir: Path, model: str = "", effort: str = "medium", timeout_sec: int = DEFAULT_AUTOFIX_TIMEOUT_SEC, runner: Callable[..., subprocess.CompletedProcess[str]]) -> tuple[bool, str]:
    tmp = Path(tempfile.mkdtemp(prefix="autopilot-codex-fix-"))
    try:
        out_path = tmp / "codex-fix-last.txt"
        tsec = max(60, int(timeout_sec))
        cmd = [codex_bin, "exec"]
        if model.strip():
            cmd.extend(["-m", model.strip()])
        if effort.strip():
            cmd.extend(["-c", f"model_reasoning_effort={effort.strip()}"])
        cmd.extend([
            "-c", "approval_policy=never",
            "-s", "workspace-write",
            "--ephemeral",
            "--skip-git-repo-check",
            "--color", "never",
            "-o", str(out_path),
            "-C", str(work_dir),
            "-",
        ])
        try:
            proc = runner(cmd, cwd=work_dir, input_text=prompt, timeout=tsec + 30)
        except subprocess.TimeoutExpired:
            return False, f"codex auto-fix timed out after {tsec}s"
        except (FileNotFoundError, OSError) as exc:
            return False, f"failed to launch codex auto-fix: {exc}"
        if proc.returncode != 0:
            return False, f"codex auto-fix exited rc={proc.returncode}: {(proc.stderr or proc.stdout or '').strip()[-400:]}"
        msg = ""
        if out_path.is_file():
            try:
                msg = out_path.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                msg = ""
        snip = _compact_snippet(msg or proc.stdout or "", 700, both=True)
        err_snip = _compact_snippet(proc.stderr or "", 200, tail=True)
        parts = [f"response={snip}" if snip else "response=(empty)"]
        if err_snip:
            parts.append(f"stderr={err_snip}")
        return True, ", ".join(parts)
    finally:
        _safe_rmtree(tmp, warn_only=True)


def _esc(reason: str, blockers: list[str], **extra: Any) -> tuple[str, dict[str, Any]]:
    return "escalate", {"reason": reason, **extra, "blockers": blockers}


def _clean_pycache_tree(root: Path) -> None:
    for dp, dns, _ in os.walk(root):
        if "__pycache__" in dns:
            _safe_rmtree(Path(dp) / "__pycache__", max_retries=2, retry_delay=0.1, warn_only=True)
            dns.remove("__pycache__")
        dns[:] = [d for d in dns if d not in _PRUNE_DIRS]


def _reset_fix_workspace(fix_dir: Path, head_sha: str, runner: Callable[..., subprocess.CompletedProcess[str]]) -> None:
    if not (fix_dir / ".git").exists():
        return
    if not _has_workspace_changes(fix_dir, runner):
        return
    _run_cmd_safe(runner, ["git", "-C", str(fix_dir), "reset", "--hard", head_sha], label="git reset fix workspace", timeout=30)
    _run_cmd_safe(runner, ["git", "-C", str(fix_dir), "clean", "-fd"], label="git clean fix workspace", timeout=30)


def attempt_bounded_autofix(*, repo: str, pr_number: int, pr_meta: dict[str, Any], pr_files: Sequence[dict[str, Any]] | None, head_sha: str, trigger: str, failure_context: str, review_findings: Sequence[dict[str, Any]] | None = None, policy: dict[str, Any], repo_root: Path, agy_bin: str = "", codex_bin: str = "", gh_bot_path: Path, dry_run: bool = False, run_url: str = "", runner: Callable[..., subprocess.CompletedProcess[str]]) -> tuple[str, dict[str, Any]]:
    """Attempt one bounded auto-fix round; returns `(pushed|superseded|dry-run|escalate, info)`."""
    rev_cfg = policy.get("review") or {}
    raw_max = rev_cfg.get("max_auto_fix_rounds", 0)
    if not merge_gate._is_non_negative_int(raw_max) or raw_max == 0:
        return _esc(trigger, ["auto-fix disabled (max_auto_fix_rounds=0)"])
    max_rounds = int(raw_max)
    af_cfg = rev_cfg.get("auto_fix") or {}
    if not isinstance(af_cfg, dict) or af_cfg.get("enabled") is not True:
        return _esc(trigger, ["review.auto_fix.enabled is not true"])
    af_engine = str(af_cfg.get("engine") or "agy").strip().lower()
    if af_engine not in SUPPORTED_AUTOFIX_ENGINES:
        return _esc("autofix-error", [f"unsupported auto_fix.engine {af_engine!r} (expected one of {list(SUPPORTED_AUTOFIX_ENGINES)})"])
    triggers = {str(t).strip().lower() for t in (af_cfg.get("triggers") or []) if str(t).strip()}
    if trigger not in VALID_AUTOFIX_TRIGGERS or trigger not in triggers:
        return _esc(trigger, [f"auto-fix trigger {trigger!r} is disabled in policy"])
    if pr_meta.get("isCrossRepository") is not False:
        return _esc("fork-pr", ["cross-repository/unknown fork PR excluded from auto-fix"])
    default_branch = str(policy.get("default_branch") or "main").strip() or "main"
    head_branch = str(pr_meta.get("headRefName") or "").strip()
    if not head_branch or head_branch == default_branch or head_branch.startswith("-") or default_branch.startswith("-"):
        return _esc(trigger, [f"unsafe/missing PR headRefName: {head_branch!r}"])

    am_cfg = ((policy.get("merge_gate") or {}).get("auto_merge")) or {}
    blk_labels = {str(x).strip().lower() for x in (am_cfg.get("block_labels") or []) if str(x).strip()}
    if hits := sorted({l for l in merge_gate._extract_label_names(pr_meta.get("labels")) if l.lower() in blk_labels}):
        return _esc("guardrail-blocked", [f"auto-fix blocked by label(s): {', '.join(hits)}"])
    protected_paths = list(am_cfg.get("protected_paths") or [])
    allow_prot = bool(af_cfg.get("allow_protected_paths", False))
    if not protected_paths and not allow_prot:
        return _esc(trigger, ["missing auto_merge.protected_paths (fail-closed)"])
    if not isinstance(pr_files, (list, tuple)) or not pr_files:
        return _esc(trigger, ["PR changed file list missing/empty (fail-closed)"])
    rep_cnt = pr_meta.get("changedFiles")
    if rep_cnt is not None and (not merge_gate._is_non_negative_int(rep_cnt) or rep_cnt > len(pr_files)):
        return _esc(trigger, ["truncated PR file list (fail-closed)"])

    changed_paths: list[str] = []
    for entry in pr_files:
        if not isinstance(entry, dict):
            return _esc(trigger, ["invalid PR file entry (fail-closed)"])
        for key in ("filename", "previous_filename"):
            raw_ep = entry.get(key) or (entry.get("path") if key == "filename" else None)
            if not raw_ep:
                continue
            norm, err = merge_gate._normalize_repo_rel_path(raw_ep)
            if err:
                return _esc(trigger, [f"unsafe PR path: {err}"])
            changed_paths.append(norm)
            if not allow_prot and (hit := merge_gate.matches_protected_path(norm, protected_paths)) is not None:
                return _esc("guardrail-blocked", [f"PR touches protected meta-path `{norm}` (rule: `{hit}`); auto-fix skipped for human review."])

    bot_login = str(rev_cfg.get("bot_login") or DEFAULT_REVIEWER_BOT).strip()
    coder_role = str(af_cfg.get("coder_role") or "coder").strip()
    coder_login = str(af_cfg.get("coder_login") or DEFAULT_CODER_BOT).strip()
    trusted = trusted_marker_authors(repo, bot_login=bot_login, coder_login=coder_login)
    used, seen_shas, round_records, cnt_err = fetch_autofix_round_history(repo, pr_number, trusted_authors=trusted, runner=runner)
    if used is None:
        return _esc("autofix-error", [cnt_err])
    head_low = head_sha.lower()
    if existing_claim := next((r for r in round_records if r["base_sha"] == head_low), None):
        c_round = int(existing_claim["round"])
        return "superseded", {
            "reason": f"superseded: idempotent base_sha+round check matched existing claim (round={c_round}, base_sha={head_low[:12]})",
            "round": c_round,
            "base_sha": head_low,
            "fix_sha": existing_claim.get("fix_sha", ""),
        }
    if used >= max_rounds:
        return _esc("autofix-exhausted", [f"auto-fix round budget exhausted ({used}/{max_rounds} rounds used); manual fix required."], rounds_used=used, max_rounds=max_rounds)
    next_round = used + 1
    if (head_low, next_round) in {(r["base_sha"], int(r["round"])) for r in round_records} or any(int(r["round"]) == next_round for r in round_records):
        return "superseded", {
            "reason": f"superseded: auto-fix round {next_round} already claimed before execution",
            "round": next_round,
            "base_sha": head_low,
        }

    p0_findings = parse_p0_findings_from_review(failure_context, review_findings=review_findings) if trigger == "p0-review" else []
    p0_finding_files = sorted({
        f["path"]
        for f in p0_findings
        if allow_prot or merge_gate.matches_protected_path(f["path"], protected_paths) is None
    })
    current_fingerprint = compute_failure_fingerprint(trigger, failure_context, review_findings=review_findings) if failure_context.strip() else ""
    current_finding_ids = extract_round_finding_ids(trigger, failure_context, review_findings=review_findings) if failure_context.strip() else []
    prior_round = round_records[-1] if round_records else None
    if prior_round is not None and current_fingerprint and prior_round.get("failure_fingerprint") == current_fingerprint:
        return _esc(
            "autofix-circuit-breaker",
            [
                f"auto-fix circuit breaker triggered: consecutive rounds hit identical normalized failure fingerprint `{current_fingerprint}`; "
                f"escalating directly to needs-human without spending round {next_round}/{max_rounds} budget."
            ],
            failure_fingerprint=current_fingerprint,
            rounds_used=used,
            max_rounds=max_rounds,
        )

    if dry_run:
        return "dry-run", {"round": next_round, "max_rounds": max_rounds, "trigger": trigger, "head_branch": head_branch, "failure_fingerprint": current_fingerprint}
    candidates, cand_err = resolve_autofix_candidates(af_cfg, agy_bin=agy_bin, codex_bin=codex_bin)
    if not candidates:
        return _esc("autofix-error", [cand_err])
    if not failure_context.strip():
        return _esc("autofix-error", [f"empty failure context for trigger {trigger!r}."])
    if trigger == "ci-failed" and _is_external_golden_drift_only(failure_context):
        return _esc("external-golden-drift", ["CI 仅在仓外 L1 黄金基线漂移检查（`golden_drift_compare`）失败；预期文件位于仓外回归目录（`golden/expected.json`），自动修复无法改动仓外基线，已按保守策略跳过自动修复以避免误回滚，请人工核对漂移后按需执行 `--update-golden` 并重跑 `PR Check`。"])

    def _step(cmd: Sequence[str], label: str, timeout: int, desc: str) -> tuple[subprocess.CompletedProcess[str] | None, str]:
        p, e = _run_cmd_safe(runner, cmd, label=label, timeout=timeout)
        if e or p is None:
            return None, f"{desc}: {e}"
        if p.returncode != 0:
            return None, f"{desc}: {(p.stderr or p.stdout).strip()[-240:]}"
        return p, ""

    refspec = f"+refs/heads/{head_branch}:refs/remotes/origin/{head_branch}"
    remote_url = _github_https_remote_url(repo)
    use_remote_url_in_fix_dir = False
    initial_fetch_err = ""
    _, err = _step(["git", "-C", str(repo_root), "fetch", "--no-tags", "origin", refspec], f"git fetch `{head_branch}`", DEFAULT_GIT_FETCH_TIMEOUT_SEC, f"failed to fetch PR branch `{head_branch}`")
    if err and remote_url:
        use_remote_url_in_fix_dir = True
        initial_fetch_err = err
        err = ""
    if err:
        return _esc("autofix-error", [err])
    if not use_remote_url_in_fix_dir:
        oid_p, oid_err = _run_cmd_safe(runner, ["git", "-C", str(repo_root), "rev-parse", f"refs/remotes/origin/{head_branch}"], label="git rev-parse PR branch", timeout=15)
        if oid_err or oid_p is None:
            return _esc("autofix-error", [f"failed to verify fetched PR branch tip: {oid_err}"])
        fetched_oid = (oid_p.stdout or "").strip()
        if oid_p.returncode != 0 or fetched_oid.lower() != head_sha.lower():
            return "superseded", {"reason": f"PR branch moved during fetch: expected {head_sha[:12]}, got {fetched_oid[:12]}"}

    timeout_sec = int(af_cfg.get("timeout_sec") or DEFAULT_AUTOFIX_TIMEOUT_SEC)
    run_verify = bool(af_cfg.get("run_verify", af_cfg.get("run_dev_check", True)))
    verify_cmd = resolve_verify_command(af_cfg)
    verify_to = int(af_cfg.get("verify_timeout_sec") or DEFAULT_VERIFY_TIMEOUT_SEC)
    raw_vret = af_cfg.get("max_verify_retries", DEFAULT_MAX_VERIFY_RETRIES)
    max_verify_retries = min(2, int(raw_vret)) if merge_gate._is_non_negative_int(raw_vret) else DEFAULT_MAX_VERIFY_RETRIES
    verify_disp = " ".join("python" if t == sys.executable else t for t in verify_cmd)
    sorted_changed = sorted(set(changed_paths))
    pr_title = str(pr_meta.get("title") or "").strip()

    td_path = Path(tempfile.mkdtemp(prefix="pr-autopilot-fix-", dir=_resolve_temp_dir()))
    try:
        empty_hooks, fix_dir = td_path / "empty-hooks", td_path / "repo"
        empty_hooks.mkdir()
        if use_remote_url_in_fix_dir:
            default_refspec = f"+refs/heads/{default_branch}:refs/remotes/origin/{default_branch}"
            _, local_clone_err = _step(
                ["git", "-c", f"core.hooksPath={empty_hooks}", "clone", "--no-checkout", str(repo_root), str(fix_dir)],
                "git clone isolated fix repo",
                DEFAULT_GIT_CLONE_TIMEOUT_SEC,
                "failed to create isolated fix clone",
            )
            if local_clone_err:
                _safe_rmtree(fix_dir, max_retries=2, retry_delay=0.05, warn_only=True)
                _, rem_clone_err = _step(
                    ["git", "-c", f"core.hooksPath={empty_hooks}", *_GIT_GH_CRED_ARGS, "clone", "--no-checkout", "--filter=blob:none", "--", remote_url, str(fix_dir)],
                    "git clone isolated fix repo from remote",
                    DEFAULT_GIT_CLONE_TIMEOUT_SEC,
                    "failed to create isolated fix clone from remote",
                )
                if rem_clone_err:
                    return _esc("autofix-error", [rem_clone_err, f"initial repo_root fetch error: {initial_fetch_err}"])
            for cmd, lbl, to, desc in (
                (["git", "-C", str(fix_dir), "config", "--local", "core.hooksPath", str(empty_hooks)], "git config core.hooksPath", 15, "failed to isolate hooksPath in fix clone"),
                (["git", *_GIT_GH_CRED_ARGS, "-C", str(fix_dir), "fetch", "--no-tags", "--", remote_url, default_refspec, refspec], f"git fetch `{head_branch}` in isolated clone", DEFAULT_GIT_FETCH_TIMEOUT_SEC, f"failed to fetch PR branch `{head_branch}` in isolated clone"),
            ):
                _, err = _step(cmd, lbl, to, desc)
                if err:
                    return _esc("autofix-error", [err, f"initial repo_root fetch error: {initial_fetch_err}"])
            oid_p, oid_err = _run_cmd_safe(runner, ["git", "-C", str(fix_dir), "rev-parse", f"refs/remotes/origin/{head_branch}"], label="git rev-parse PR branch", timeout=15)
            if oid_err or oid_p is None:
                return _esc("autofix-error", [f"failed to verify fetched PR branch tip: {oid_err}"])
            fetched_oid = (oid_p.stdout or "").strip()
            if oid_p.returncode != 0 or fetched_oid.lower() != head_sha.lower():
                return "superseded", {"reason": f"PR branch moved during fetch: expected {head_sha[:12]}, got {fetched_oid[:12]}"}
            _, err = _step(["git", "-C", str(fix_dir), "checkout", "-B", head_branch, head_sha], f"git checkout {head_sha[:12]}", DEFAULT_GIT_CHECKOUT_TIMEOUT_SEC, f"failed to checkout {head_sha[:12]} in fix clone")
            if err:
                return _esc("autofix-error", [err])
        else:
            for cmd, lbl, to, desc in (
                (["git", "-c", f"core.hooksPath={empty_hooks}", "clone", "--no-checkout", str(repo_root), str(fix_dir)], "git clone isolated fix repo", DEFAULT_GIT_CLONE_TIMEOUT_SEC, "failed to create isolated fix clone"),
                (["git", "-C", str(fix_dir), "config", "--local", "core.hooksPath", str(empty_hooks)], "git config core.hooksPath", 15, "failed to isolate hooksPath in fix clone"),
                (["git", "-C", str(fix_dir), "checkout", "-B", head_branch, head_sha], f"git checkout {head_sha[:12]}", DEFAULT_GIT_CHECKOUT_TIMEOUT_SEC, f"failed to checkout {head_sha[:12]} in fix clone"),
            ):
                _, err = _step(cmd, lbl, to, desc)
                if err:
                    return _esc("autofix-error", [err])

        prior_round_ctx: dict[str, Any] | None = None
        if next_round >= 2 and prior_round is not None:
            prior_diff = compute_prior_round_diff(
                fix_dir,
                prior_round["base_sha"],
                prior_round.get("fix_sha") or head_sha,
                head_sha=head_sha,
                remote_url=remote_url,
                runner=runner,
            )
            prior_round_ctx = {
                **prior_round,
                "diff_summary": prior_diff,
                "unclosed_findings": compute_unclosed_findings(prior_round.get("finding_ids") or (), current_finding_ids),
                "current_finding_ids": current_finding_ids,
            }

        scope_kw: dict[str, Any] = {
            "allow_protected_paths": allow_prot,
            "trigger": trigger,
            "changed_files": sorted_changed,
            "finding_files": p0_finding_files,
            "failure_context": failure_context,
            "repo_name": repo,
            "runner": runner,
        }

        total_budget = max(timeout_sec, min(timeout_sec * 2, 900))
        overall_deadline = time.monotonic() + total_budget

        def _exec_candidate(cand: dict[str, str], prompt_text: str, *, allow_agy_retry: bool = True) -> tuple[bool, str]:
            rem = max(60, min(timeout_sec, int(overall_deadline - time.monotonic())))
            if cand["engine"] == "codex":
                return run_codex_fix(codex_bin, prompt_text, work_dir=fix_dir, model=cand["model"], effort=cand["effort"], timeout_sec=rem, runner=runner)
            return run_agy_fix(
                agy_bin,
                prompt_text,
                work_dir=fix_dir,
                model=cand["model"],
                effort=cand["effort"],
                timeout_sec=rem,
                max_attempts=2 if allow_agy_retry else 1,
                has_changes_fn=lambda: _has_workspace_changes(fix_dir, runner),
                runner=runner,
            )

        active_cand: dict[str, str] | None = None
        active_idx = 0
        touched: list[str] = []
        failed_traces: list[str] = []
        last_fix_detail = ""

        for idx, cand in enumerate(candidates):
            if idx > 0 and (overall_deadline - time.monotonic()) < 60:
                failed_traces.append(f"fallback {cand['engine']}/{cand['model'] or 'default'} skipped: wall-clock budget exhausted")
                break
            cand_label = f"{cand['engine']}/{cand['model'] or 'default'}"
            prompt = build_autofix_prompt(pr_number=pr_number, title=pr_title, head_sha=head_sha, round_num=next_round, max_rounds=max_rounds, trigger=trigger, changed_files=sorted_changed, protected_paths=protected_paths, failure_context=failure_context, reviewer_login=bot_login, coder_login=coder_login, verify_cmd_display=verify_disp, engine=cand["engine"], finding_files=p0_finding_files, prior_round_context=prior_round_ctx)
            ok_fix, fix_detail = _exec_candidate(cand, prompt)
            last_fix_detail = fix_detail
            if not ok_fix:
                failed_traces.append(f"{cand_label}: {fix_detail}")
                if idx + 1 < len(candidates):
                    print(f"[autofix] {cand_label} failed ({_compact_snippet(fix_detail, 180)}); falling back to next candidate", file=sys.stderr, flush=True)
                    _reset_fix_workspace(fix_dir, head_sha, runner)
                    continue
                blockers = [f"auto-fix round {next_round}/{max_rounds} failed: {fix_detail}"]
                if len(failed_traces) > 1:
                    blockers.append(f"fallback attempts: {' ; '.join(failed_traces)}")
                return _esc("autofix-failed", blockers, round=next_round, max_rounds=max_rounds)

            normalize_fix_workspace_lf(fix_dir, protected_paths, allow_protected_paths=allow_prot, runner=runner)
            touched, diff_errs = inspect_fix_workspace(fix_dir, protected_paths, **scope_kw)
            if diff_errs:
                no_changes = any("no file changes" in e for e in diff_errs)
                if no_changes and _is_engine_noop_glitch(fix_detail) and idx + 1 < len(candidates):
                    failed_traces.append(f"{cand_label}: {fix_detail}")
                    print(f"[autofix] {cand_label} produced no edits after soft-deny/empty output ({fix_detail}); falling back to next candidate", file=sys.stderr, flush=True)
                    continue
                blockers = [f"auto-fix round {next_round}/{max_rounds} rejected: {e}" for e in diff_errs]
                if fix_detail and no_changes:
                    print(f"[autofix] round {next_round}/{max_rounds} produced no file changes ({fix_detail})", file=sys.stderr)
                    blockers.append(f"{cand['engine']} summary: {fix_detail}")
                if failed_traces:
                    blockers.append(f"prior fallback attempts: {' ; '.join(failed_traces)}")
                return _esc("autofix-rejected", blockers, round=next_round, max_rounds=max_rounds)

            active_cand = cand
            active_idx = idx
            break

        if active_cand is None:
            blockers = [f"auto-fix round {next_round}/{max_rounds} failed: {last_fix_detail or 'no candidate succeeded'}"]
            if failed_traces:
                blockers.append(f"fallback attempts: {' ; '.join(failed_traces)}")
            return _esc("autofix-failed", blockers, round=next_round, max_rounds=max_rounds)

        verify_retries_used = 0
        if run_verify:
            for v_attempt in range(max_verify_retries + 1):
                prev_pyc = os.environ.get("PYTHONDONTWRITEBYTECODE")
                os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
                try:
                    dc, dc_err = _run_cmd_safe(runner, verify_cmd, label=verify_disp, cwd=fix_dir, timeout=verify_to)
                finally:
                    os.environ.pop("PYTHONDONTWRITEBYTECODE", None) if prev_pyc is None else os.environ.__setitem__("PYTHONDONTWRITEBYTECODE", prev_pyc)
                _clean_pycache_tree(fix_dir)
                if dc_err or dc is None:
                    return _esc("autofix-check-failed", [f"auto-fix round {next_round}/{max_rounds} aborted: {dc_err}; commit discarded."], round=next_round, max_rounds=max_rounds)
                if dc.returncode == 0:
                    break
                full_tail = ((dc.stdout or "") + "\n" + (dc.stderr or "")).strip()
                short_tail = full_tail[-500:]
                if v_attempt < max_verify_retries and (overall_deadline - time.monotonic()) >= 60:
                    verify_retries_used += 1
                    print(f"[autofix] round {next_round}/{max_rounds} local verify failed (rc={dc.returncode}); running in-sandbox self-repair {verify_retries_used}/{max_verify_retries} with {active_cand['engine']}/{active_cand['model'] or 'default'}", file=sys.stderr, flush=True)
                    retry_prompt = build_autofix_prompt(pr_number=pr_number, title=pr_title, head_sha=head_sha, round_num=next_round, max_rounds=max_rounds, trigger=trigger, changed_files=sorted_changed, protected_paths=protected_paths, failure_context=failure_context, reviewer_login=bot_login, coder_login=coder_login, verify_cmd_display=verify_disp, engine=active_cand["engine"], verify_failure_context=full_tail[-3000:], finding_files=p0_finding_files, prior_round_context=prior_round_ctx)
                    ok_ret, ret_detail = _exec_candidate(active_cand, retry_prompt, allow_agy_retry=False)
                    if not ok_ret and _is_quota_error(ret_detail) and active_idx + 1 < len(candidates):
                        next_cand = candidates[active_idx + 1]
                        print(f"[autofix] in-sandbox repair hit quota on {active_cand['engine']}/{active_cand['model'] or 'default'}; switching to {next_cand['engine']}/{next_cand['model'] or 'default'}", file=sys.stderr, flush=True)
                        active_cand = next_cand
                        active_idx += 1
                        retry_prompt = build_autofix_prompt(pr_number=pr_number, title=pr_title, head_sha=head_sha, round_num=next_round, max_rounds=max_rounds, trigger=trigger, changed_files=sorted_changed, protected_paths=protected_paths, failure_context=failure_context, reviewer_login=bot_login, coder_login=coder_login, verify_cmd_display=verify_disp, engine=active_cand["engine"], verify_failure_context=full_tail[-3000:], finding_files=p0_finding_files, prior_round_context=prior_round_ctx)
                        ok_ret, ret_detail = _exec_candidate(active_cand, retry_prompt, allow_agy_retry=False)
                    if not ok_ret:
                        return _esc("autofix-check-failed", [f"auto-fix round {next_round}/{max_rounds} failed local `{verify_disp}` (rc={dc.returncode}) and in-sandbox repair failed: {ret_detail}; commit discarded.", f"tail: {short_tail}"], round=next_round, max_rounds=max_rounds)
                    normalize_fix_workspace_lf(fix_dir, protected_paths, allow_protected_paths=allow_prot, runner=runner)
                    touched, diff_errs = inspect_fix_workspace(fix_dir, protected_paths, **scope_kw)
                    if diff_errs:
                        return _esc("autofix-rejected", [f"auto-fix round {next_round}/{max_rounds} rejected after verify self-repair: {e}" for e in diff_errs], round=next_round, max_rounds=max_rounds)
                    continue
                return _esc("autofix-check-failed", [f"auto-fix round {next_round}/{max_rounds} failed local `{verify_disp}` (rc={dc.returncode}); commit discarded.", f"tail: {short_tail}"], round=next_round, max_rounds=max_rounds)

        enc_br = urllib.parse.quote(head_branch, safe="/")
        ref_p = runner(["gh", "api", f"repos/{repo}/git/ref/heads/{enc_br}"], timeout=20)
        if ref_p.returncode != 0:
            return _esc("autofix-error", [f"failed to confirm remote branch tip before push: {(ref_p.stderr or ref_p.stdout or '').strip()[-200:]}"])
        try:
            ref_obj = json.loads(ref_p.stdout)
            live_oid = str(((ref_obj.get("object") or {}).get("sha")) or "").strip() if isinstance(ref_obj, dict) else ""
        except json.JSONDecodeError as exc:
            return _esc("autofix-error", [f"failed to confirm remote branch tip before push: {exc}"])
        if not live_oid:
            return _esc("autofix-error", ["failed to confirm remote branch tip before push: missing object.sha"])
        if live_oid.lower() != head_sha.lower():
            return "superseded", {"reason": f"PR head moved before push: reviewed {head_sha[:12]}, remote {live_oid[:12]}"}

        live_used, _, live_records, live_cnt_err = fetch_autofix_round_history(repo, pr_number, trusted_authors=trusted, runner=runner)
        if live_used is None:
            return _esc("autofix-error", [f"failed pre-push idempotency check: {live_cnt_err}"])
        if any(r["base_sha"] == head_low or int(r["round"]) >= next_round for r in live_records):
            return "superseded", {
                "reason": f"superseded: concurrent auto-fix claim detected for base_sha={head_low[:12]} / round={next_round} before push",
                "round": next_round,
                "base_sha": head_low,
            }

        commit_msg = f"fix(autopilot): 自动修复 PR #{pr_number} 的 {trigger}（第 {next_round}/{max_rounds} 轮）"
        _, err = _step(["git", "-C", str(fix_dir), "add", "-A", "--", *touched], "git add", 30, "git add failed")
        if err:
            return _esc("autofix-error", [err])
        _, err = _step([sys.executable, "-X", "utf8", "-B", str(gh_bot_path), "commit", "--as", coder_role, "--repo", str(fix_dir), "-m", commit_msg], "gh_bot commit", 60, "gh_bot commit failed")
        if err:
            return _esc("autofix-error", [err])
        sha_p, _ = _run_cmd_safe(runner, ["git", "-C", str(fix_dir), "rev-parse", "HEAD"], label="git rev-parse HEAD", timeout=15)
        new_sha = (sha_p.stdout or "").strip() if sha_p is not None else ""

        used_engine = active_cand["engine"]
        used_model = active_cand["model"] or "default"
        fallback_used = active_idx > 0
        mode_desc = "--mode accept-edits --sandbox --no-server" if used_engine == "agy" else "-s workspace-write"
        fb_note = f"（已降级，前序失败 {len(failed_traces)} 次）" if fallback_used else ""
        vr_note = f"（含 {verify_retries_used} 次沙盒自纠）" if verify_retries_used else ""
        verify_res_str = (
            (f"passed (verify_retries={verify_retries_used})" if verify_retries_used else "passed")
            if run_verify
            else "skipped"
        )
        round_meta = build_round_metadata(
            pr_number=pr_number,
            round_num=next_round,
            base_sha=head_sha,
            fix_sha=new_sha,
            trigger=trigger,
            finding_ids=current_finding_ids,
            changed_files=touched,
            verify_command=verify_disp if run_verify else "",
            verify_result=verify_res_str,
            failure_fingerprint=current_fingerprint,
            supersedes=prior_round.get("fix_sha") if prior_round else None,
        )

        # Record persistent round-claim comment + structured metadata BEFORE push (fail-closed)
        files_md = ", ".join(f"`{p}`" for p in touched[:15]) + (f"（另含 {len(touched) - 15} 个文件）" if len(touched) > 15 else "")
        note = [
            autofix_marker(pr_number, next_round, head_sha, trigger),
            autofix_round_meta_marker(round_meta),
            f"### PR Autopilot 自动修复：第 `{next_round}/{max_rounds}` 轮（`{trigger}`）",
            "",
            f"- **引擎 / 模型**：`{used_engine}` / `{used_model}`（`{mode_desc}`）{fb_note} | **提交者**：`{coder_login}`",
            f"- **基准 SHA**：`{head_sha[:12]}` → **修复 SHA**：`{new_sha[:12] or '待生成'}`",
            f"- **改动文件（{len(touched)}）**：{files_md}",
            f"- **失败指纹**：`{current_fingerprint}`",
            f"- **本地门禁**：`{verify_disp}` **通过**{vr_note}" if run_verify else "- **本地门禁**：策略配置跳过",
            *([f"- **运行日志**：{run_url}"] if run_url else []),
            "",
            "正在推送修复提交，以触发下一轮 `PR Check` + `PR Autopilot` 闭环检查。",
        ]
        ok_note, note_err = post_pr_comment(repo, pr_number, "\n".join(note) + "\n", bot_role=coder_role, gh_bot_path=gh_bot_path, prefix="autopilot-autofix-note-", runner=runner)
        if not ok_note:
            return _esc("autofix-error", [f"failed to record persistent auto-fix round marker before push (fail-closed): {note_err}"])

        _, err = _step([sys.executable, "-X", "utf8", "-B", str(gh_bot_path), "push", "--as", coder_role, "--repo", str(fix_dir), "--branch", head_branch], "gh_bot push", DEFAULT_GIT_PUSH_TIMEOUT_SEC, f"gh_bot push failed after round {next_round}/{max_rounds} claim")
        if err:
            return _esc("autofix-error", [err], round=next_round, max_rounds=max_rounds)
        return "pushed", {
            "round": next_round,
            "max_rounds": max_rounds,
            "trigger": trigger,
            "engine": used_engine,
            "model": used_model,
            "fallback_used": fallback_used,
            "verify_retries_used": verify_retries_used,
            "base_sha": head_sha,
            "fix_sha": new_sha,
            "head_branch": head_branch,
            "changed_files": touched,
            "finding_ids": current_finding_ids,
            "verify_result": verify_res_str,
            "failure_fingerprint": current_fingerprint,
            "round_meta": round_meta,
        }
    finally:
        _safe_rmtree(td_path, warn_only=True)
