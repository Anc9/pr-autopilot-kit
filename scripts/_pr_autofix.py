#!/usr/bin/env python3
"""Bounded, fail-closed PR auto-fix helpers for `scripts/pr_auto_review.py`."""
from __future__ import annotations

import json
import os
from pathlib import Path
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
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_AUTOFIX_MARKER_RE = re.compile(r"<!--\s*pr-autopilot-autofix:pr=(\d+):round=(\d+):base_sha=([0-9a-fA-F]{40}):trigger=([a-zA-Z0-9._-]+)\s*-->")
_L1_STEP_FAIL_RE = re.compile(r"\|\s*`([A-Za-z0-9_.-]+)`\s*\|\s*\*\*FAIL\*\*\s*\|")
_NON_DRIFT_ERROR_RE = re.compile(r"\[FAIL\]\s+suite=|Traceback \(most recent call last\):|dev_check\s*\([^)]*\):\s*FAIL|FAILED\s*\(", re.IGNORECASE)
_QUOTA_ERROR_RE = re.compile(r"\b429\b|resource_exhausted|quota\s+exceeded|rate[_\s-]?limit|too\s+many\s+requests", re.IGNORECASE)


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
    """Remove a directory tree safely on Windows (chmod read-only .git files + bounded WinError 32 retry)."""
    if not path.exists():
        return True

    def _on_error(func: Callable[..., Any], p: str, exc: Any) -> None:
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
        except OSError:
            err = exc if isinstance(exc, BaseException) else exc[1]
            raise err

    last_exc: OSError | None = None
    attempts = max(1, int(max_retries))
    for attempt in range(1, attempts + 1):
        if not path.exists():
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


def trusted_marker_authors(repo: str, *, bot_login: str = DEFAULT_REVIEWER_BOT, coder_login: str = DEFAULT_CODER_BOT) -> frozenset[str]:
    names: set[str] = {"github-actions", "github-actions[bot]"}
    if "/" in repo and (owner := repo.split("/", 1)[0].strip().lower()):
        names.add(owner)
    for raw in (bot_login, coder_login):
        if str(raw or "").strip():
            names.update(merge_gate.reviewer_logins_for(str(raw)))
    return frozenset(names)


def parse_autofix_markers_from_comments(comments: Sequence[dict[str, Any]], pr_number: int, *, trusted_authors: frozenset[str]) -> tuple[int, set[str]]:
    seen_shas: set[str] = set()
    max_round = 0
    for item in comments:
        if not isinstance(item, dict):
            continue
        login = str(((item.get("user") or item.get("author") or {}).get("login")) or "").strip().lower()
        if login not in trusted_authors:
            continue
        for m in _AUTOFIX_MARKER_RE.finditer(str(item.get("body") or "")):
            if int(m.group(1)) == int(pr_number):
                max_round = max(max_round, int(m.group(2)))
                seen_shas.add(m.group(3).lower())
    return max(len(seen_shas), max_round), seen_shas


def count_autofix_rounds(repo: str, pr_number: int, *, trusted_authors: frozenset[str], runner: Callable[..., subprocess.CompletedProcess[str]]) -> tuple[int | None, set[str], str]:
    proc = runner(["gh", "api", "--paginate", f"repos/{repo}/issues/{pr_number}/comments?per_page=100"], timeout=30)
    if proc.returncode != 0:
        return None, set(), f"failed to query PR comments for auto-fix round count: {(proc.stderr or proc.stdout or '').strip()[-300:]}"
    items, err = merge_gate._parse_paginated_json_arrays(proc.stdout)
    if err or items is None:
        return None, set(), f"invalid PR comments JSON for auto-fix round count: {err}"
    return (*parse_autofix_markers_from_comments(items, pr_number, trusted_authors=trusted_authors), "")


def fetch_failed_run_log(repo: str, run_id: int | str, *, max_bytes: int = DEFAULT_MAX_LOG_BYTES, runner: Callable[..., subprocess.CompletedProcess[str]]) -> tuple[str, str]:
    rid = str(run_id or "").strip()
    if not rid.isdigit():
        return "", "missing numeric workflow_run id for failed log retrieval"
    proc, err = _run_cmd_safe(runner, ["gh", "run", "view", rid, "-R", repo, "--log-failed"], label="gh run view --log-failed", timeout=45)
    if err or proc is None:
        return "", err or "gh run view --log-failed failed"
    if proc.returncode != 0:
        return "", f"gh run view --log-failed failed (rc={proc.returncode}): {(proc.stderr or proc.stdout or '').strip()[-300:]}"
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


def inspect_fix_workspace(fix_dir: Path, protected_paths: Sequence[str], *, allow_protected_paths: bool = False, runner: Callable[..., subprocess.CompletedProcess[str]]) -> tuple[list[str], list[str]]:
    """Validate candidate auto-fix changes inside `fix_dir` (fail-closed)."""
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
    return sorted(touched), errors


def build_autofix_prompt(*, pr_number: int, title: str, head_sha: str, round_num: int, max_rounds: int, trigger: str, changed_files: Sequence[str], protected_paths: Sequence[str], failure_context: str, reviewer_login: str = DEFAULT_REVIEWER_BOT, coder_login: str = DEFAULT_CODER_BOT, verify_cmd_display: str = "configured local verification command", engine: str = "agy", verify_failure_context: str = "") -> str:
    files_md = "\n".join(f"- `{f}`" for f in changed_files[:80]) or "(none)"
    prot_md = "\n".join(f"- `{p}`" for p in protected_paths) or "(none)"
    desc = f"blocking `P0` review finding(s) from `{reviewer_login}`" if trigger == "p0-review" else "failing `PR Check` CI step(s)"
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
        "7. If a real fix requires editing a protected path or human product decision, exit WITHOUT editing files and explain why.\n\n"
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


def attempt_bounded_autofix(*, repo: str, pr_number: int, pr_meta: dict[str, Any], pr_files: Sequence[dict[str, Any]] | None, head_sha: str, trigger: str, failure_context: str, policy: dict[str, Any], repo_root: Path, agy_bin: str = "", codex_bin: str = "", gh_bot_path: Path, dry_run: bool = False, run_url: str = "", runner: Callable[..., subprocess.CompletedProcess[str]]) -> tuple[str, dict[str, Any]]:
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
    if not head_branch or head_branch == default_branch:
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
    used, seen_shas, cnt_err = count_autofix_rounds(repo, pr_number, trusted_authors=trusted, runner=runner)
    if used is None:
        return _esc("autofix-error", [cnt_err])
    if head_sha.lower() in seen_shas:
        return _esc("autofix-exhausted", [f"auto-fix was already attempted on commit `{head_sha[:12]}` ({used}/{max_rounds} rounds used)."], rounds_used=used, max_rounds=max_rounds)
    if used >= max_rounds:
        return _esc("autofix-exhausted", [f"auto-fix round budget exhausted ({used}/{max_rounds} rounds used); manual fix required."], rounds_used=used, max_rounds=max_rounds)
    next_round = used + 1
    if dry_run:
        return "dry-run", {"round": next_round, "max_rounds": max_rounds, "trigger": trigger, "head_branch": head_branch}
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

    _, err = _step(["git", "-C", str(repo_root), "fetch", "--no-tags", "origin", f"+refs/heads/{head_branch}:refs/remotes/origin/{head_branch}"], f"git fetch `{head_branch}`", DEFAULT_GIT_FETCH_TIMEOUT_SEC, f"failed to fetch PR branch `{head_branch}`")
    if err:
        return _esc("autofix-error", [err])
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
        for cmd, lbl, to, desc in (
            (["git", "-c", f"core.hooksPath={empty_hooks}", "clone", "--no-checkout", str(repo_root), str(fix_dir)], "git clone isolated fix repo", DEFAULT_GIT_CLONE_TIMEOUT_SEC, "failed to create isolated fix clone"),
            (["git", "-C", str(fix_dir), "config", "--local", "core.hooksPath", str(empty_hooks)], "git config core.hooksPath", 15, "failed to isolate hooksPath in fix clone"),
            (["git", "-C", str(fix_dir), "checkout", "-B", head_branch, head_sha], f"git checkout {head_sha[:12]}", DEFAULT_GIT_CHECKOUT_TIMEOUT_SEC, f"failed to checkout {head_sha[:12]} in fix clone"),
        ):
            _, err = _step(cmd, lbl, to, desc)
            if err:
                return _esc("autofix-error", [err])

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
            prompt = build_autofix_prompt(pr_number=pr_number, title=pr_title, head_sha=head_sha, round_num=next_round, max_rounds=max_rounds, trigger=trigger, changed_files=sorted_changed, protected_paths=protected_paths, failure_context=failure_context, reviewer_login=bot_login, coder_login=coder_login, verify_cmd_display=verify_disp, engine=cand["engine"])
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
            touched, diff_errs = inspect_fix_workspace(fix_dir, protected_paths, allow_protected_paths=allow_prot, runner=runner)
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
                    retry_prompt = build_autofix_prompt(pr_number=pr_number, title=pr_title, head_sha=head_sha, round_num=next_round, max_rounds=max_rounds, trigger=trigger, changed_files=sorted_changed, protected_paths=protected_paths, failure_context=failure_context, reviewer_login=bot_login, coder_login=coder_login, verify_cmd_display=verify_disp, engine=active_cand["engine"], verify_failure_context=full_tail[-3000:])
                    ok_ret, ret_detail = _exec_candidate(active_cand, retry_prompt, allow_agy_retry=False)
                    if not ok_ret and _is_quota_error(ret_detail) and active_idx + 1 < len(candidates):
                        next_cand = candidates[active_idx + 1]
                        print(f"[autofix] in-sandbox repair hit quota on {active_cand['engine']}/{active_cand['model'] or 'default'}; switching to {next_cand['engine']}/{next_cand['model'] or 'default'}", file=sys.stderr, flush=True)
                        active_cand = next_cand
                        active_idx += 1
                        retry_prompt = build_autofix_prompt(pr_number=pr_number, title=pr_title, head_sha=head_sha, round_num=next_round, max_rounds=max_rounds, trigger=trigger, changed_files=sorted_changed, protected_paths=protected_paths, failure_context=failure_context, reviewer_login=bot_login, coder_login=coder_login, verify_cmd_display=verify_disp, engine=active_cand["engine"], verify_failure_context=full_tail[-3000:])
                        ok_ret, ret_detail = _exec_candidate(active_cand, retry_prompt, allow_agy_retry=False)
                    if not ok_ret:
                        return _esc("autofix-check-failed", [f"auto-fix round {next_round}/{max_rounds} failed local `{verify_disp}` (rc={dc.returncode}) and in-sandbox repair failed: {ret_detail}; commit discarded.", f"tail: {short_tail}"], round=next_round, max_rounds=max_rounds)
                    normalize_fix_workspace_lf(fix_dir, protected_paths, allow_protected_paths=allow_prot, runner=runner)
                    touched, diff_errs = inspect_fix_workspace(fix_dir, protected_paths, allow_protected_paths=allow_prot, runner=runner)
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

        # Record persistent round-claim comment BEFORE push (fail-closed)
        files_md = ", ".join(f"`{p}`" for p in touched[:15]) + (f"（另含 {len(touched) - 15} 个文件）" if len(touched) > 15 else "")
        note = [
            autofix_marker(pr_number, next_round, head_sha, trigger),
            f"### PR Autopilot 自动修复：第 `{next_round}/{max_rounds}` 轮（`{trigger}`）",
            "",
            f"- **引擎 / 模型**：`{used_engine}` / `{used_model}`（`{mode_desc}`）{fb_note} | **提交者**：`{coder_login}`",
            f"- **基准 SHA**：`{head_sha[:12]}` → **修复 SHA**：`{new_sha[:12] or '待生成'}`",
            f"- **改动文件（{len(touched)}）**：{files_md}",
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
        }
    finally:
        _safe_rmtree(td_path, warn_only=True)
