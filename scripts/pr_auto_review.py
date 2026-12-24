#!/usr/bin/env python3
"""Unattended PR read-only review, bounded auto-fix, & fail-closed autopilot.

Runs strictly from trusted `main` (via `.github/workflows/pr-autopilot.yml` `workflow_run`):
- Deterministic fast-track PRs skip AI review when explicitly enabled in policy: pure release PRs
  (`release.allowed_files` incl. `VERSION`/`CHANGELOG.md`), pure version-pin sync PRs
  (`auto_merge.fast_track_version_sync`), and pure non-instruction doc PRs (`auto_merge.fast_track_doc_pr`).
- Ordinary PRs run 1-round SHA-idempotent read-only AI review (`agy` or `codex`) on a clean
  `git archive` snapshot with strict JSON Schema + file/line evidence validation.
- Same-repo non-protected `ci-failed` or `P0` `CHANGES_REQUESTED` triggers bounded auto-fix
  via `scripts/_pr_autofix.py`; any guardrail block, budget exhaustion, or failure applies
  `needs-human` + `@owner` comment (authored by `reviewer_role` bot) and stops fail-closed.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
_WIN_NO_WINDOW: dict[str, object] = {"startupinfo": subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=subprocess.SW_HIDE)} if hasattr(subprocess, "STARTF_USESHOWWINDOW") else {}
_WIN_CREATE_NO_WINDOW: dict[str, object] = {**_WIN_NO_WINDOW, "creationflags": subprocess.CREATE_NO_WINDOW} if hasattr(subprocess, "CREATE_NO_WINDOW") else _WIN_NO_WINDOW
_AGY_BIN_NAMES: frozenset[str] = frozenset({"agy", "agy.exe", "agy.cmd", "agy.bat"})
_WIN_HIDDEN_DESKTOP = "pr-autopilot-hidden"
import sys
import tarfile
import tempfile
import time
from typing import Any, Callable, Sequence

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import _pr_autofix  # noqa: E402
import merge_gate  # noqa: E402

DEFAULT_POLICY_PATH = REPO_ROOT / ".autopilot" / "policy.json"
DEFAULT_REVIEWER_BOT = "pr-reviewer[bot]"
DEFAULT_GH_BOT_PATH = TOOLS_DIR / "gh_bot.py"
DEFAULT_REVIEW_TIMEOUT_SEC = 600
DEFAULT_MAX_INLINE_DIFF_BYTES = 60000
SHA_40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
KNOWN_SEVERITIES: tuple[str, ...] = ("P0", "P1", "P2")
DEFAULT_BLOCK_SEVERITIES: tuple[str, ...] = ("P0",)
SUPPORTED_REVIEW_ENGINES: tuple[str, ...] = ("codex", "agy")
ALLOWED_FINDING_KEYS = frozenset({"severity", "category", "path", "line", "title", "evidence", "repro_input", "minimal_fix"})
ALLOWED_PAYLOAD_KEYS = frozenset({"verdict", "summary", "blocking_findings", "advisory_notes"})
PR_OVERVIEW_FIELDS = "number,title,url,state,isDraft,headRefName,headRefOid,baseRefName,isCrossRepository,author,labels,changedFiles,reviews"
CANCELLED_CONCLUSIONS = frozenset({"CANCELLED", "SKIPPED", "STALE"})
_FAST_TRACK_LABELS: dict[str, str] = {
    "release-fast-track": "纯发版快道",
    "version-sync-fast-track": "纯版本文件同步快道",
    "doc-fast-track": "纯说明文档快道",
}


def _is_positive_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 1


def _reviewer_logins(bot_login: str) -> frozenset[str]:
    return merge_gate.reviewer_logins_for(bot_login or DEFAULT_REVIEWER_BOT)


def _normalize_block_severities(raw_sevs: Sequence[str] | None) -> list[str]:
    if raw_sevs is None:
        return list(DEFAULT_BLOCK_SEVERITIES)
    if isinstance(raw_sevs, (str, bytes)) or not isinstance(raw_sevs, Sequence):
        raise ValueError("block_on_severities must be a non-empty array")
    cleaned: list[str] = []
    for item in raw_sevs:
        if not isinstance(item, str) or (s := item.strip().upper()) not in KNOWN_SEVERITIES:
            raise ValueError(f"unsupported severity {item!r}; expected subset of {list(KNOWN_SEVERITIES)}")
        if s not in cleaned:
            cleaned.append(s)
    if not cleaned:
        raise ValueError("block_on_severities must be non-empty")
    return cleaned


def build_output_schema(blocking_categories: Sequence[str], *, block_severities: Sequence[str] | None = None) -> dict[str, Any]:
    cats = [str(c).strip() for c in blocking_categories if str(c).strip()]
    if not cats:
        raise ValueError("blocking_categories must be non-empty")
    sevs = _normalize_block_severities(block_severities)
    return {
        "type": "object",
        "additionalProperties": False,
        "required": sorted(ALLOWED_PAYLOAD_KEYS),
        "properties": {
            "verdict": {"type": "string", "enum": ["APPROVE", "REQUEST_CHANGES"]},
            "summary": {"type": "string", "minLength": 1, "maxLength": 1200},
            "blocking_findings": {
                "type": "array",
                "maxItems": 10,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["severity", "category", "path", "line", "title", "evidence", "repro_input", "minimal_fix"],
                    "properties": {
                        "severity": {"type": "string", "enum": sevs},
                        "category": {"type": "string", "enum": cats},
                        "path": {"type": "string", "minLength": 1, "maxLength": 400},
                        "line": {"type": "integer", "minimum": 1},
                        "title": {"type": "string", "minLength": 1, "maxLength": 200},
                        "evidence": {"type": "string", "minLength": 1, "maxLength": 600},
                        "repro_input": {"type": "string", "minLength": 1, "maxLength": 400},
                        "minimal_fix": {"type": "string", "minLength": 1, "maxLength": 400},
                    },
                },
            },
            "advisory_notes": {"type": "array", "maxItems": 8, "items": {"type": "string", "minLength": 1, "maxLength": 300}},
        },
    }


def _is_file_strictly_inside(root: Path, rel_posix: str) -> bool:
    try:
        resolved_root = root.resolve(strict=True)
    except OSError:
        return False
    cur = resolved_root
    for part in rel_posix.split("/"):
        cur = cur / part
        if cur.is_symlink():
            return False
    if not cur.is_file():
        return False
    try:
        cur.resolve(strict=True).relative_to(resolved_root)
        return True
    except (OSError, ValueError):
        return False


def validate_review_payload(raw_data: Any, *, blocking_categories: Sequence[str], repo_root: Path, changed_files: Sequence[str], block_severities: Sequence[str] | None = None) -> tuple[dict[str, Any] | None, list[str]]:
    """Strictly validate structured JSON review output with path & line-count evidence gate."""
    if not isinstance(raw_data, dict):
        return None, [f"review output must be a JSON object, got {type(raw_data).__name__}"]
    extra, missing = set(raw_data) - ALLOWED_PAYLOAD_KEYS, ALLOWED_PAYLOAD_KEYS - set(raw_data)
    if extra or missing:
        return None, ([f"unexpected top-level key(s): {sorted(extra)}"] if extra else []) + ([f"missing top-level key(s): {sorted(missing)}"] if missing else [])
    try:
        allowed_sevs = set(_normalize_block_severities(block_severities))
    except ValueError as exc:
        return None, [str(exc)]

    errors: list[str] = []
    verdict = raw_data.get("verdict")
    if verdict not in ("APPROVE", "REQUEST_CHANGES"):
        errors.append(f"invalid verdict {verdict!r} (expected APPROVE or REQUEST_CHANGES)")
    summary = raw_data.get("summary")
    summary_clean = summary.strip() if isinstance(summary, str) else ""
    if not summary_clean:
        errors.append("summary must be a non-empty string")
    raw_findings = raw_data.get("blocking_findings")
    if not isinstance(raw_findings, list):
        errors.append("blocking_findings must be an array")
        raw_findings = []
    elif len(raw_findings) > 10:
        errors.append(f"blocking_findings exceeds max 10 items (got {len(raw_findings)})")
    raw_notes = raw_data.get("advisory_notes")
    notes_clean: list[str] = []
    if not isinstance(raw_notes, list) or len(raw_notes) > 8:
        errors.append("advisory_notes must be an array of at most 8 items")
    else:
        for i, note in enumerate(raw_notes):
            if isinstance(note, str) and note.strip():
                notes_clean.append(note.strip())
            else:
                errors.append(f"advisory_notes[{i}] must be a non-empty string")

    allowed_cats = {str(c).strip() for c in blocking_categories if str(c).strip()}
    norm_changed = {nc.lower() for cf in changed_files for nc, err in (merge_gate._normalize_repo_rel_path(cf),) if not err and nc}
    line_cache: dict[str, int] = {}
    validated: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_findings):
        pfx = f"blocking_findings[{idx}]"
        if not isinstance(item, dict) or set(item) != ALLOWED_FINDING_KEYS:
            errors.append(f"{pfx} must be an object with exact keys {sorted(ALLOWED_FINDING_KEYS)}")
            continue
        sev, cat = str(item.get("severity") or "").strip().upper(), str(item.get("category") or "").strip()
        if sev not in allowed_sevs:
            errors.append(f"{pfx}.severity {item.get('severity')!r} is not in allowed blocking severities {sorted(allowed_sevs)}")
        if cat not in allowed_cats:
            errors.append(f"{pfx}.category {cat!r} is not in policy blocking_categories")
        norm_p, perr = merge_gate._normalize_repo_rel_path(item.get("path"))
        in_diff = exists = False
        if perr:
            errors.append(f"{pfx}.path invalid: {perr}")
        else:
            in_diff, exists = norm_p.lower() in norm_changed, _is_file_strictly_inside(repo_root, norm_p)
            if not in_diff and not exists:
                errors.append(f"{pfx}.path {norm_p!r} does not exist in PR snapshot or changed files")
        line_no = item.get("line")
        line_ok = _is_positive_int(line_no)
        if not line_ok:
            errors.append(f"{pfx}.line must be a positive integer (got {line_no!r})")
        elif not perr and exists:
            if norm_p not in line_cache:
                try:
                    line_cache[norm_p] = max(1, len((repo_root / Path(*norm_p.split("/"))).read_bytes().splitlines()))
                except OSError:
                    line_cache[norm_p] = 0
            if line_cache[norm_p] > 0 and int(line_no) > line_cache[norm_p]:
                line_ok = False
                errors.append(f"{pfx}.line {line_no} exceeds line count ({line_cache[norm_p]}) of {norm_p!r}")
        sfields = {k: item[k].strip() for k in ("title", "evidence", "repro_input", "minimal_fix") if isinstance(item.get(k), str) and item[k].strip()}
        for missing_k in ("title", "evidence", "repro_input", "minimal_fix"):
            if missing_k not in sfields:
                errors.append(f"{pfx}.{missing_k} must be a non-empty string")
        if len(sfields) == 4 and not perr and line_ok and cat in allowed_cats and sev in allowed_sevs:
            validated.append({"severity": sev, "category": cat, "path": norm_p, "line": int(line_no), "in_diff": in_diff, **sfields})

    if verdict == "APPROVE" and raw_findings:
        errors.append("contradictory output: verdict=APPROVE requires blocking_findings=[]")
    if verdict == "REQUEST_CHANGES" and not raw_findings:
        errors.append("ungrounded output: verdict=REQUEST_CHANGES requires at least 1 blocking finding")
    return (None, errors) if errors else ({"verdict": verdict, "summary": summary_clean, "blocking_findings": validated, "advisory_notes": notes_clean}, [])


def build_review_prompt(pr_meta: dict[str, Any], diff_stat: str, changed_files: Sequence[str], diff_text: str, policy: dict[str, Any], *, truncated: bool = False, prior_review: dict[str, str] | None = None, incremental_diff: str = "", incremental_truncated: bool = False, incremental_available: bool = True) -> str:
    rev = policy.get("review") or {}
    block_sevs = _normalize_block_severities(rev.get("block_on_severities"))
    sevs_lbl = "/".join(block_sevs)
    non_block = [s for s in KNOWN_SEVERITIES if s not in block_sevs]
    non_block_note = f" (`{'/'.join(non_block)}` MUST NEVER block — record only in `advisory_notes` and return `APPROVE`)" if non_block else ""
    head_sha = str(pr_meta.get("headRefOid") or "").strip()
    extras = []
    if layers := rev.get("layers") or policy.get("layers") or []:
        extras.append(f"- Architecture layer isolation: {', '.join(str(x) for x in layers)}\n")
    if policy.get("enforce_offline_stdlib_whitelist") or policy.get("enforce_32bit_offline_whitelist"):
        extras.append("- Enforce offline Python stdlib whitelist where configured.\n")
    if oos := rev.get("out_of_scope_skills") or []:
        extras.append(f"- Out-of-scope paths/skills (DO NOT apply to repo PRs): {', '.join(str(x) for x in oos)}\n")
    realistic = (
        "   - **REALISTIC TRIGGER BAR**: Block ONLY when realistic repository inputs, production data, or default CLI "
        "invocations trigger the failure. Do NOT reject for synthetic/contrived corner cases (e.g. dead/disabled code "
        "branches, deliberately crafted adversarial inputs outside the trust boundary, or manual file edits performed "
        "mid-transaction) — classify those as `P2`, put them in `advisory_notes`, and return `APPROVE`.\n"
        if bool(rev.get("require_realistic_trigger", True))
        else ""
    )
    rereview = ""
    if prior_review:
        psha, pbody = str(prior_review.get("commit_oid") or "")[:12] or "unknown", str(prior_review.get("body") or "").strip()
        if incremental_available:
            inc = f"```diff\n{incremental_diff}\n```" if incremental_diff else "*(empty diff)*"
            rereview = (
                f"\n## Re-Review Mode (Strict Anti-Churn)\nYou previously returned `CHANGES_REQUESTED` on `{psha}`.\n"
                f"- Verify prior blocking findings are closed and check incremental changes for new `{sevs_lbl}` regressions only.\n"
                "- **DO NOT** reopen unchanged code to hunt for new synthetic corner cases.\n\n"
                f"### Prior `CHANGES_REQUESTED` Review (`{psha}`)\n```markdown\n{pbody}\n```\n\n"
                f"### Incremental Diff (`{psha}..{head_sha[:12]}`){' *(truncated)*' if incremental_truncated else ''}\n{inc}\n"
            )
        else:
            rereview = (
                f"\n## Re-Review Context (Full Diff Fallback)\nPreviously returned `CHANGES_REQUESTED` on `{psha}`, "
                f"but incremental diff is unavailable. Verify all prior findings are resolved using the `{sevs_lbl}` bar{non_block_note}.\n\n"
                f"### Prior `CHANGES_REQUESTED` Review (`{psha}`)\n```markdown\n{pbody}\n```\n"
            )
    trunc_note = "\nNOTE: Inline unified diff was truncated. Read remaining changed files in cwd (exact PR snapshot) as needed.\n" if truncated else ""
    reviewer_login = str(rev.get("bot_login") or DEFAULT_REVIEWER_BOT).strip()
    repo_slug = str(policy.get("repository") or "owner/repo").strip()
    return (
        f"You are `{reviewer_login}`, the independent READ-ONLY PR reviewer for `{repo_slug}`.\n"
        "You MUST NOT modify, create, or delete any file in the working directory.\n"
        "Use ONLY built-in file read/search tools; do NOT invoke Bash/shell/command tools (even read-only commands).\n\n"
        f"## Review Policy (Trusted `main` SSOT)\n{''.join(extras)}"
        f"- Allowed BLOCKING severities ONLY: {', '.join(block_sevs)}{non_block_note} "
        "(`P0` = guaranteed crash/data loss/security redline/CI break; `P1` = realistic non-fatal bug; `P2` = rare corner case)\n"
        f"- Allowed BLOCKING categories ONLY: {', '.join(str(x) for x in (rev.get('blocking_categories') or []))}\n"
        f"- NON-BLOCKING allowlist (NEVER reject; `advisory_notes` only): {', '.join(str(x) for x in (rev.get('non_blocking_categories') or []))}\n\n"
        "## Evidence Gate & Anti-Bloat Rules (Strict)\n"
        f"1. Return `APPROVE` with `blocking_findings: []` if there are no verified {sevs_lbl} bugs in the blocking categories.\n"
        "2. Return `REQUEST_CHANGES` ONLY when every item includes valid `severity`, repository-relative POSIX `path`, "
        "verified positive `line`, concrete `evidence`, realistic `repro_input`, and minimal KISS `minimal_fix`.\n"
        f"{realistic}"
        "3. ANTI-BLOAT: Do NOT request speculative abstractions, extra regex stacks, or out-of-scope refactoring.\n"
        "4. Check cross-file consistency (code vs policy vs tests vs docs) and Windows PowerShell 5.1 / path compatibility.\n"
        "5. Output MUST conform strictly to the provided JSON Schema.\n"
        "6. LANGUAGE (REQUIRED): Write all human-readable JSON text fields in concise Simplified Chinese (简体中文). "
        "Keep enums, file paths, symbols, CLI flags, and code snippets verbatim.\n"
        f"{rereview}\n## PR Context\n- PR: #{pr_meta.get('number')}\n- Title: {str(pr_meta.get('title') or '').strip()}\n"
        f"- Base: `{str(pr_meta.get('baseRefName') or 'main').strip()}`\n- Head SHA: `{head_sha}`\n\n"
        f"### Changed Files ({len(changed_files)})\n{chr(10).join(f'- `{p}`' for p in changed_files) or '(none)'}\n\n"
        f"### Diff Stat\n```text\n{diff_stat.strip()}\n```\n{trunc_note}\n"
        f"### Unified Diff\n```diff\n{diff_text}\n```\n"
    )


def render_review_markdown(validated: dict[str, Any], *, head_sha: str, model: str, effort: str, is_rereview: bool = False, bot_login: str = DEFAULT_REVIEWER_BOT) -> str:
    verdict = validated["verdict"]
    lines = [
        f"### 自动只读审阅：{'批准通过' if verdict == 'APPROVE' else '请求修改'} · `{verdict}` (`{head_sha[:12] or 'unknown'}`)",
        "",
        f"> 审阅者：`{(bot_login or DEFAULT_REVIEWER_BOT).strip()}` | 模型：`{model}` | 推理档位：`{effort}` | 模式：{'只读增量复审' if is_rereview else '只读证据门禁审阅'}",
        "",
        validated["summary"],
    ]
    if findings := validated["blocking_findings"]:
        lines.extend(["", "#### 阻塞项（Blocking Findings）"])
        for i, f in enumerate(findings, 1):
            tag = "" if f.get("in_diff", True) else " *（diff 外受影响调用方）*"
            lines.extend([
                f"{i}. **[{f.get('severity') or 'P0'}][{f['category']}] {f['title']}** — `{f['path']}:{f['line']}`{tag}",
                f"   - **依据**：{f['evidence']}",
                f"   - **复现输入**：{f['repro_input']}",
                f"   - **最小修复**：{f['minimal_fix']}",
            ])
    if notes := validated["advisory_notes"]:
        lines.extend(["", "#### 非阻塞建议（Advisory Notes）", *(f"- {n}" for n in notes)])
    return "\n".join(lines).strip() + "\n"


def _bot_decisive_reviews(reviews: Any, bot_login: str) -> list[tuple[str, int, str, str, str]]:
    if not isinstance(reviews, list):
        return []
    allowed = _reviewer_logins(bot_login)
    out: list[tuple[str, int, str, str, str]] = []
    for idx, rev in enumerate(reviews):
        if not isinstance(rev, dict):
            continue
        if str(((rev.get("author") or {}).get("login")) or "").strip().lower() not in allowed:
            continue
        oid = str(((rev.get("commit") or {}).get("oid")) or "").strip()
        state = str(rev.get("state") or "").strip().upper()
        if oid and state in ("APPROVED", "CHANGES_REQUESTED"):
            out.append((str(rev.get("submittedAt") or ""), idx, state, oid, str(rev.get("body") or "").strip()))
    out.sort(key=lambda e: (e[0], e[1]))
    return out


def find_existing_bot_review(reviews: Any, head_oid: str, bot_login: str = DEFAULT_REVIEWER_BOT) -> str | None:
    hits = [e[2] for e in _bot_decisive_reviews(reviews, bot_login) if head_oid and e[3] == head_oid]
    return hits[-1] if hits else None


def find_latest_prior_changes_requested(reviews: Any, current_head_oid: str, bot_login: str = DEFAULT_REVIEWER_BOT) -> dict[str, str] | None:
    prior = [e for e in _bot_decisive_reviews(reviews, bot_login) if e[3] != current_head_oid]
    if not prior or prior[-1][2] != "CHANGES_REQUESTED":
        return None
    ts, _, _, oid, body = prior[-1]
    return {"commit_oid": oid, "submitted_at": ts, "body": body}


def _truncate_utf8_lines(raw: bytes, max_bytes: int, label: str) -> tuple[str, bool]:
    cap = max(1024, int(max_bytes))
    if len(raw) <= cap:
        return raw.decode("utf-8", errors="replace"), False
    cut = raw.rfind(b"\n", 0, cap)
    sliced = raw[: cut + 1] if cut >= cap // 2 else raw[:cap]
    return sliced.decode("utf-8", errors="replace") + f"\n... [{label} truncated at {len(sliced)} bytes of {len(raw)} total bytes] ...", True


def compute_incremental_diff(repo_root: Path, prior_sha: str, head_sha: str, *, max_bytes: int = 30000) -> tuple[str, bool, bool]:
    if not (SHA_40_RE.match(prior_sha) and SHA_40_RE.match(head_sha)) or prior_sha == head_sha:
        return "", False, False
    try:
        if subprocess.run(["git", "-C", str(repo_root), "cat-file", "-e", f"{prior_sha}^{{commit}}"], capture_output=True, timeout=15, check=False, **_WIN_NO_WINDOW).returncode != 0:
            if subprocess.run(["git", "-C", str(repo_root), "fetch", "--no-tags", "origin", prior_sha], capture_output=True, timeout=60, check=False, **_WIN_NO_WINDOW).returncode != 0:
                return "", False, False
        proc = subprocess.run(["git", "-c", "core.quotepath=false", "-C", str(repo_root), "diff", "--no-renames", "--unified=3", f"{prior_sha}..{head_sha}"], capture_output=True, timeout=30, check=False, **_WIN_NO_WINDOW)
    except (subprocess.TimeoutExpired, OSError):
        return "", False, False
    return (*_truncate_utf8_lines(proc.stdout, max_bytes, "incremental diff"), True) if proc.returncode == 0 else ("", False, False)


def comment_marker(pr_number: int, head_sha: str, status: str) -> str:
    return f"<!-- pr-autopilot:pr={pr_number}:sha={head_sha}:status={re.sub(r'[^a-zA-Z0-9._-]', '_', status.strip() or 'unknown')} -->"


def format_escalation_comment(pr_number: int, head_sha: str, status: str, blockers: Sequence[str], *, run_url: str = "", dry_run: bool = False, ready_to_merge: bool = False, mention_login: str = "") -> str:
    short = head_sha[:12] if head_sha else "unknown"
    mention = f"@{m} " if (not dry_run and (m := mention_login.strip().lstrip("@"))) else ""
    if dry_run:
        heading = f"### PR Autopilot 演练就绪：`dry-run-ready` (`{short}`)"
        intro = "全部 CI 检查、精确 SHA 的审阅 Bot 批准与自动合入护栏均已通过；因当前为 `dry_run` 模式，未执行合入。"
    elif ready_to_merge:
        heading = f"### PR Autopilot 已就绪待合入：`ready-to-merge` (`{short}`)"
        intro = f"{mention}全部 CI 检查、精确 SHA 的 AI 审阅批准与合入门禁均已通过；因命中仅需人工点击合入的策略规则，未自动合并，确认后直接点击 Merge 即可："
    else:
        heading = f"### PR Autopilot 已暂停：`{status}` (`{short}`)"
        intro = f"{mention}无人值守 PR 闭环已按保守策略停止（fail-closed），需人工确认："
    lines = [comment_marker(pr_number, head_sha, status), heading, "", intro]
    if blockers:
        lines.extend(["", *(f"- {b}" for b in blockers)])
    if run_url:
        lines.extend(["", f"- 运行日志：{run_url}"])
    if ready_to_merge:
        lines.extend(["", "无需重新审阅或推送新提交；如需长期暂缓合入，请添加 `hold` / `do-not-merge` 标签。"])
    elif not dry_run:
        lines.extend(["", "处理完成后请推送新提交（或经人工复核后手动合入）。如需长期暂停本 PR 的自动合入，请添加 `hold` / `do-not-merge` 标签。"])
    return "\n".join(lines).strip() + "\n"


def _invoke_autofix_safe(**kwargs: Any) -> tuple[str, dict[str, Any]]:
    try:
        return _pr_autofix.attempt_bounded_autofix(**kwargs)
    except subprocess.TimeoutExpired as exc:
        return "escalate", {"reason": "autofix-error", "blockers": [f"auto-fix subprocess timed out after {exc.timeout}s"]}
    except OSError as exc:
        return "escalate", {"reason": "autofix-error", "blockers": [f"auto-fix OS error: {exc}"]}


def _is_agy_cmd(cmd: Sequence[str]) -> bool:
    if not cmd:
        return False
    return str(cmd[0]).replace("\\", "/").rsplit("/", 1)[-1].lower() in _AGY_BIN_NAMES


def _win_spawn_kwargs(cmd: Sequence[str]) -> dict[str, object]:
    """Use `CREATE_NO_WINDOW` only for `agy` CLI invocations so fast git/gh/python calls keep `SW_HIDE`."""
    if _WIN_CREATE_NO_WINDOW and _is_agy_cmd(cmd):
        return _WIN_CREATE_NO_WINDOW
    return _WIN_NO_WINDOW


def _decode_win_pipe(chunks: Sequence[bytes]) -> str:
    return b"".join(chunks).decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def _run_win_hidden_desktop(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    input_text: str | None = None,
    timeout: float | None = 60,
    desktop_name: str = _WIN_HIDDEN_DESKTOP,
) -> subprocess.CompletedProcess[str] | None:
    """Run a Windows child inside a reused non-switched WinSta desktop so grandchild popups stay invisible.

    Returns `None` only when `CreateDesktopW` cannot open the hidden desktop (caller falls back to `subprocess.run`).
    """
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes as wt
    import threading

    invalid_handle = ctypes.c_void_p(-1).value
    desktop_access = 0x000F00CF  # STANDARD_RIGHTS_REQUIRED | READ/WRITE/CREATEWINDOW/CREATEMENU/HOOKCONTROL/ENUMERATE
    handle_flag_inherit = 0x00000001
    startf_useshowwindow = 0x00000001
    startf_usestdhandles = 0x00000100
    create_no_window = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    wait_object_0 = 0x00000000
    wait_timeout = 0x00000102

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("nLength", wt.DWORD), ("lpSecurityDescriptor", wt.LPVOID), ("bInheritHandle", wt.BOOL)]

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR), ("lpTitle", wt.LPWSTR),
            ("dwX", wt.DWORD), ("dwY", wt.DWORD), ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD),
            ("dwXCountChars", wt.DWORD), ("dwYCountChars", wt.DWORD), ("dwFillAttribute", wt.DWORD),
            ("dwFlags", wt.DWORD), ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD),
            ("lpReserved2", wt.LPBYTE), ("hStdInput", wt.HANDLE), ("hStdOutput", wt.HANDLE), ("hStdError", wt.HANDLE),
        ]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [("hProcess", wt.HANDLE), ("hThread", wt.HANDLE), ("dwProcessId", wt.DWORD), ("dwThreadId", wt.DWORD)]

    u32 = ctypes.WinDLL("user32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    u32.GetProcessWindowStation.restype = wt.HANDLE
    u32.GetUserObjectInformationW.argtypes = [wt.HANDLE, ctypes.c_int, wt.LPVOID, wt.DWORD, ctypes.POINTER(wt.DWORD)]
    u32.GetUserObjectInformationW.restype = wt.BOOL
    u32.CreateDesktopW.argtypes = [wt.LPWSTR, wt.LPWSTR, wt.LPVOID, wt.DWORD, wt.DWORD, wt.LPVOID]
    u32.CreateDesktopW.restype = wt.HANDLE
    u32.CloseDesktop.argtypes = [wt.HANDLE]
    u32.CloseDesktop.restype = wt.BOOL
    k32.CreatePipe.argtypes = [ctypes.POINTER(wt.HANDLE), ctypes.POINTER(wt.HANDLE), ctypes.POINTER(_SECURITY_ATTRIBUTES), wt.DWORD]
    k32.CreatePipe.restype = wt.BOOL
    k32.SetHandleInformation.argtypes = [wt.HANDLE, wt.DWORD, wt.DWORD]
    k32.SetHandleInformation.restype = wt.BOOL
    k32.CreateProcessW.argtypes = [
        wt.LPWSTR, wt.LPWSTR, wt.LPVOID, wt.LPVOID, wt.BOOL, wt.DWORD, wt.LPVOID, wt.LPWSTR,
        ctypes.POINTER(_STARTUPINFOW), ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    k32.CreateProcessW.restype = wt.BOOL
    k32.ReadFile.argtypes = [wt.HANDLE, wt.LPVOID, wt.DWORD, ctypes.POINTER(wt.DWORD), wt.LPVOID]
    k32.ReadFile.restype = wt.BOOL
    k32.WriteFile.argtypes = [wt.HANDLE, wt.LPCVOID, wt.DWORD, ctypes.POINTER(wt.DWORD), wt.LPVOID]
    k32.WriteFile.restype = wt.BOOL
    k32.CancelIoEx.argtypes = [wt.HANDLE, wt.LPVOID]
    k32.CancelIoEx.restype = wt.BOOL
    k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    k32.WaitForSingleObject.restype = wt.DWORD
    k32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
    k32.TerminateProcess.restype = wt.BOOL
    k32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    k32.GetExitCodeProcess.restype = wt.BOOL
    k32.CloseHandle.argtypes = [wt.HANDLE]
    k32.CloseHandle.restype = wt.BOOL

    hdesk = u32.CreateDesktopW(desktop_name, None, None, 0, desktop_access, None)
    if not hdesk or hdesk == invalid_handle:
        return None

    ws_buf = ctypes.create_unicode_buffer(256)
    ws_need = wt.DWORD(0)
    hwsta = u32.GetProcessWindowStation()
    winsta = ws_buf.value if (hwsta and u32.GetUserObjectInformationW(hwsta, 2, ws_buf, ctypes.sizeof(ws_buf), ctypes.byref(ws_need)) and ws_buf.value) else ""
    desktop_ref = wt.LPWSTR(f"{winsta}\\{desktop_name}" if winsta else desktop_name)

    hlock = threading.Lock()
    slots: dict[str, int | None] = {"in_r": None, "in_w": None, "out_r": None, "out_w": None, "err_r": None, "err_w": None, "proc": None, "thr": None}

    def _close_slot(key: str) -> None:
        with hlock:
            val = slots[key]
            slots[key] = None
        if val is not None and val != 0 and val != invalid_handle:
            k32.CloseHandle(val)

    def _cancel_slot(key: str) -> None:
        with hlock:
            val = slots[key]
            if val is not None and val != 0 and val != invalid_handle:
                k32.CancelIoEx(val, None)

    def _make_pipe(r_key: str, w_key: str, *, inherit_read: bool) -> None:
        sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
        hr, hw = wt.HANDLE(), wt.HANDLE()
        if not k32.CreatePipe(ctypes.byref(hr), ctypes.byref(hw), ctypes.byref(sa), 0):
            raise ctypes.WinError(ctypes.get_last_error())
        slots[r_key], slots[w_key] = int(hr.value or 0), int(hw.value or 0)
        parent_end = slots[w_key] if inherit_read else slots[r_key]
        if not k32.SetHandleInformation(parent_end, handle_flag_inherit, 0):
            raise ctypes.WinError(ctypes.get_last_error())

    def _drain_pipe(key: str, sink: list[bytes]) -> None:
        buf = ctypes.create_string_buffer(65536)
        nread = wt.DWORD(0)
        handle = slots[key]
        while handle:
            if not k32.ReadFile(handle, buf, 65536, ctypes.byref(nread), None) or nread.value == 0:
                break
            sink.append(buf.raw[: nread.value])

    def _feed_stdin(data: bytes) -> None:
        try:
            view = memoryview(data)
            written = wt.DWORD(0)
            offset = 0
            while offset < len(view):
                with hlock:
                    handle = slots["in_w"]
                if not handle:
                    break
                chunk = bytes(view[offset : offset + 65536])
                if not k32.WriteFile(handle, chunk, len(chunk), ctypes.byref(written), None) or written.value == 0:
                    break
                offset += int(written.value)
        finally:
            _close_slot("in_w")

    threads: list[threading.Thread] = []
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    try:
        _make_pipe("in_r", "in_w", inherit_read=True)
        _make_pipe("out_r", "out_w", inherit_read=False)
        _make_pipe("err_r", "err_w", inherit_read=False)
        si = _STARTUPINFOW()
        si.cb = ctypes.sizeof(_STARTUPINFOW)
        si.lpDesktop = desktop_ref
        si.dwFlags = startf_useshowwindow | startf_usestdhandles
        si.wShowWindow = 0  # SW_HIDE
        si.hStdInput = slots["in_r"]
        si.hStdOutput = slots["out_w"]
        si.hStdError = slots["err_w"]
        pi = _PROCESS_INFORMATION()
        cmd_buf = ctypes.create_unicode_buffer(subprocess.list2cmdline([str(a) for a in argv]))
        cwd_str = str(cwd) if cwd is not None else None
        if not k32.CreateProcessW(None, cmd_buf, None, None, True, create_no_window, None, cwd_str, ctypes.byref(si), ctypes.byref(pi)):
            raise ctypes.WinError(ctypes.get_last_error())
        slots["proc"], slots["thr"] = int(pi.hProcess or 0), int(pi.hThread or 0)
        _close_slot("thr")
        for child_key in ("in_r", "out_w", "err_w"):
            _close_slot(child_key)

        for pipe_key, sink in (("out_r", out_chunks), ("err_r", err_chunks)):
            t = threading.Thread(target=_drain_pipe, args=(pipe_key, sink), daemon=True)
            t.start()
            threads.append(t)
        if input_text:
            tw = threading.Thread(target=_feed_stdin, args=(input_text.encode("utf-8"),), daemon=True)
            tw.start()
            threads.append(tw)
        else:
            _close_slot("in_w")

        wait_ms = 0xFFFFFFFF if timeout is None else (0 if timeout <= 0 else min(int(float(timeout) * 1000), 0xFFFFFFFE))
        wait_rc = k32.WaitForSingleObject(slots["proc"], wait_ms)
        if wait_rc == wait_timeout:
            k32.TerminateProcess(slots["proc"], 1)
            k32.WaitForSingleObject(slots["proc"], 5000)
            for pk in ("in_w", "out_r", "err_r"):
                _cancel_slot(pk)
            for t in threads:
                t.join(timeout=2.0)
            raise subprocess.TimeoutExpired(list(argv), timeout, output=_decode_win_pipe(out_chunks), stderr=_decode_win_pipe(err_chunks))
        if wait_rc != wait_object_0:
            raise ctypes.WinError(ctypes.get_last_error())

        exit_code = wt.DWORD(0)
        k32.GetExitCodeProcess(slots["proc"], ctypes.byref(exit_code))
        io_deadline = time.monotonic() + (10.0 if timeout is None else max(1.0, min(10.0, float(timeout))))
        for t in threads:
            t.join(timeout=max(0.0, io_deadline - time.monotonic()))
        if any(t.is_alive() for t in threads):
            for pk in ("in_w", "out_r", "err_r"):
                _cancel_slot(pk)
            for t in threads:
                t.join(timeout=1.0)
        return subprocess.CompletedProcess(list(argv), int(exit_code.value), _decode_win_pipe(out_chunks), _decode_win_pipe(err_chunks))
    finally:
        for pk in ("in_r", "out_w", "err_w", "proc", "thr"):
            _close_slot(pk)
        for pk in ("in_w", "out_r", "err_r"):
            _cancel_slot(pk)
        for t in threads:
            if t.is_alive():
                t.join(timeout=1.0)
        for pk in ("in_w", "out_r", "err_r"):
            if not any(t.is_alive() for t in threads):
                _close_slot(pk)
        u32.CloseDesktop(hdesk)


def _default_run(cmd: Sequence[str], *, cwd: Path | None = None, input_text: str | None = None, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    argv = list(cmd)
    if os.name == "nt" and _is_agy_cmd(argv):
        hidden_res = _run_win_hidden_desktop(argv, cwd=cwd, input_text=input_text, timeout=timeout)
        if hidden_res is not None:
            return hidden_res
    return subprocess.run(argv, cwd=str(cwd) if cwd is not None else None, input=input_text, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False, **_win_spawn_kwargs(argv))


def _find_cli(name: str, explicit_cands: Sequence[str], extra_paths: Sequence[Path], nt_names: Sequence[str]) -> str:
    for raw in explicit_cands:
        if raw:
            p = Path(os.path.expandvars(raw)).expanduser()
            return str(p) if p.is_file() else ""
    if found := shutil.which(name):
        return found
    names = nt_names if os.name == "nt" else (name,)
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if expanded := os.path.expandvars(entry.strip().strip('"')):
            for nm in names:
                if (c := Path(expanded) / nm).is_file():
                    return str(c)
    return next((str(c) for c in extra_paths if c.is_file()), "")


def find_agy_executable(explicit: str = "") -> str:
    la = os.environ.get("LOCALAPPDATA", "").strip()
    extras = [Path(la).joinpath(*r) for r in (("agy", "bin", "agy.exe"), ("agy", "bin", "agy.cmd"), ("Programs", "Antigravity", "bin", "agy.exe"))] if (os.name == "nt" and la) else ([Path.home() / ".local" / "bin" / "agy"] if os.name != "nt" else [])
    return _find_cli("agy", (explicit, os.environ.get("AUTOPILOT_AGY_BIN", "").strip()), extras, ("agy.exe", "agy.cmd", "agy.CMD"))


def find_codex_executable(explicit: str = "") -> str:
    ad = os.environ.get("APPDATA", "").strip()
    extras = [Path(ad) / "npm" / n for n in ("codex.CMD", "codex.cmd", "codex.exe")] if (os.name == "nt" and ad) else []
    return _find_cli("codex", (explicit,), extras, ("codex.CMD", "codex.cmd", "codex.exe"))


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    stack = [(str(root), "")]
    while stack:
        cur_dir, prefix = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    rel = f"{prefix}/{entry.name}" if prefix else entry.name
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append((entry.path, rel))
                        else:
                            st = entry.stat(follow_symlinks=False)
                            snap[rel] = (st.st_size, st.st_mtime_ns)
                    except OSError:
                        continue
        except OSError:
            continue
    return snap


def extract_git_archive_safe(repo_root: Path, head_sha: str, dest_dir: Path, *, pr_number: int | None = None, skip_fetch: bool = False) -> tuple[bool, str]:
    """Fetch `head_sha` when absent locally and safely extract `git archive` without symlinks/traversal."""
    if not SHA_40_RE.match(head_sha):
        return False, f"invalid head SHA: {head_sha!r}"
    if not skip_fetch:
        try:
            if subprocess.run(["git", "-C", str(repo_root), "cat-file", "-e", f"{head_sha}^{{commit}}"], capture_output=True, timeout=15, check=False, **_WIN_NO_WINDOW).returncode != 0:
                refs = [head_sha, *([f"refs/pull/{pr_number}/head"] if pr_number else [])]
                last_err = ""
                for ref in refs:
                    fp = subprocess.run(["git", "-C", str(repo_root), "fetch", "--no-tags", "origin", ref], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False, **_WIN_NO_WINDOW)
                    if fp.returncode == 0:
                        last_err = ""
                        break
                    last_err = (fp.stderr or fp.stdout).strip()
                if last_err:
                    return False, f"git fetch {head_sha[:12]} failed: {last_err}"
        except (subprocess.TimeoutExpired, OSError) as exc:
            return False, f"git fetch {head_sha[:12]} failed: {exc}"

    dest_dir.mkdir(parents=True, exist_ok=True)
    resolved_dest = dest_dir.resolve(strict=True)
    with tempfile.NamedTemporaryFile(prefix="pr-autopilot-arch-", suffix=".tar", dir=str(resolved_dest.parent), delete=False) as tf:
        tar_path = Path(tf.name)
    try:
        try:
            arch = subprocess.run(["git", "-C", str(repo_root), "archive", "--format=tar", f"--output={tar_path}", head_sha], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False, **_WIN_NO_WINDOW)
        except (subprocess.TimeoutExpired, OSError) as exc:
            return False, f"git archive {head_sha[:12]} failed: {exc}"
        if arch.returncode != 0:
            return False, f"git archive {head_sha[:12]} failed: {(arch.stderr or arch.stdout).strip()}"
        with tarfile.open(tar_path, "r:") as archive:
            for member in archive.getmembers():
                if (member.pax_headers and member.name == "pax_global_header") or member.issym() or member.islnk() or not (member.isreg() or member.isdir()):
                    continue
                norm, perr = merge_gate._normalize_repo_rel_path(member.name)
                if perr:
                    return False, f"unsafe archive member {member.name!r}: {perr}"
                target = resolved_dest / Path(*norm.split("/"))
                try:
                    target.resolve().relative_to(resolved_dest)
                except ValueError:
                    return False, f"archive member escapes destination: {member.name!r}"
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif (src_f := archive.extractfile(member)) is not None:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with src_f, open(target, "wb") as out_f:
                        shutil.copyfileobj(src_f, out_f)
    finally:
        tar_path.unlink(missing_ok=True)
    return True, ""


def compute_pr_diff_bundle(repo_root: Path, base_ref: str, head_sha: str, *, max_inline_bytes: int = DEFAULT_MAX_INLINE_DIFF_BYTES) -> tuple[str, list[str], str, bool, str]:
    try:
        merge_base, last_err = "", ""
        for cand in (f"origin/{base_ref}", base_ref):
            mb = subprocess.run(["git", "-C", str(repo_root), "merge-base", cand, head_sha], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False, **_WIN_NO_WINDOW)
            if mb.returncode == 0 and mb.stdout.strip():
                merge_base = mb.stdout.strip().splitlines()[0].strip()
                break
            last_err = (mb.stderr or mb.stdout).strip()
        if not merge_base:
            return "", [], "", False, f"git merge-base failed for {base_ref}..{head_sha[:12]}: {last_err}"
        rng = f"{merge_base}..{head_sha}"
        names_p = subprocess.run(["git", "-C", str(repo_root), "diff", "--no-renames", "--name-only", "-z", rng], capture_output=True, timeout=30, check=False, **_WIN_NO_WINDOW)
        if names_p.returncode != 0:
            return "", [], "", False, f"git diff --name-only failed: {names_p.stderr.decode('utf-8', errors='replace').strip()}"
        changed = sorted({r.decode("utf-8", errors="replace").strip().replace("\\", "/") for r in names_p.stdout.split(b"\x00") if r} - {""})
        stat_p = subprocess.run(["git", "-c", "core.quotepath=false", "-C", str(repo_root), "diff", "--no-renames", "--stat", rng], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False, **_WIN_NO_WINDOW)
        diff_p = subprocess.run(["git", "-c", "core.quotepath=false", "-C", str(repo_root), "diff", "--no-renames", "--unified=3", rng], capture_output=True, timeout=60, check=False, **_WIN_NO_WINDOW)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return "", [], "", False, f"git diff failed: {exc}"
    if diff_p.returncode != 0:
        return "", [], "", False, f"git diff failed: {diff_p.stderr.decode('utf-8', errors='replace').strip()}"
    diff_text, trunc = _truncate_utf8_lines(diff_p.stdout, max_inline_bytes, "diff")
    return (stat_p.stdout if stat_p.returncode == 0 else ""), changed, diff_text, trunc, ""


_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n?```", re.IGNORECASE | re.DOTALL)
_RETRYABLE_AGY_OUTPUT_PREFIXES: tuple[str, ...] = (
    "agy print produced empty stdout",
    "agy print response missing dict `structured_output`",
)
_HEADLESS_BASE_DENY_RULES: tuple[str, ...] = (
    "command(*)",
    "write_file(*)",
    "read_url(*)",
    "execute_url(*)",
    "download_url(*)",
    "mcp(*)",
)
_HEADLESS_DENY_SETTINGS = json.dumps({"permissions": {"deny": list(_HEADLESS_BASE_DENY_RULES)}})


def _build_headless_review_settings(snapshot_dir: Path) -> str:
    """Build session-scoped read-only CLI deny rules so headless `plan` avoids print-mode soft-deny aborts."""
    rules: list[str] = list(_HEADLESS_BASE_DENY_RULES)
    for base in (snapshot_dir, snapshot_dir.resolve()):
        rule = f"read_file({(base / '.git').as_posix()})"
        if rule not in rules:
            rules.append(rule)
    rules.append("read_file(.git)")
    return json.dumps({"permissions": {"deny": rules}})


def _extract_agy_json_envelope(raw_text: str, stderr_text: str = "") -> tuple[dict[str, Any] | None, str]:
    text = raw_text.strip()
    if not text:
        _, diag = _pr_autofix._summarize_agy_output(raw_text, stderr_text)
        return None, f"agy print produced empty stdout ({diag})"
    outer: Any = None
    try:
        outer = json.loads(text)
    except json.JSONDecodeError:
        for line in reversed(text.splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    cand = json.loads(s)
                    if isinstance(cand, dict) and ("structured_output" in cand or "status" in cand):
                        outer = cand
                        break
                except json.JSONDecodeError:
                    continue
    if not isinstance(outer, dict):
        _, diag = _pr_autofix._summarize_agy_output(raw_text, stderr_text)
        return None, f"agy print returned non-JSON review output ({diag})"
    if (st := str(outer.get("status") or "").strip().upper()) and st != "SUCCESS":
        msg = str(outer.get("error") or outer.get("message") or "").strip()[:300]
        return None, f"agy print finished with status={st}" + (f": {msg}" if msg else "")
    if isinstance(outer.get("structured_output"), dict):
        return outer["structured_output"], ""
    if isinstance(resp := outer.get("response"), str) and (cr := resp.strip()):
        primary = re.sub(r"\n?```\s*$", "", re.sub(r"^```[a-zA-Z0-9_-]*\s*\n?", "", cr)).strip() if cr.startswith("```") else cr
        candidates = [primary]
        for match in reversed(_FENCED_JSON_RE.findall(cr)):
            if (blk := match.strip()) and blk not in candidates:
                candidates.append(blk)
        for idx, cand_txt in enumerate(candidates):
            try:
                parsed = json.loads(cand_txt)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and (idx == 0 or "verdict" in parsed):
                return parsed, ""
    _, diag = _pr_autofix._summarize_agy_output(json.dumps(outer, ensure_ascii=False), stderr_text)
    return None, f"agy print response missing dict `structured_output` ({diag})"


def _resolve_current_run_url(repo: str, fallback_url: str = "") -> str:
    """Prefer current GitHub Actions `PR Autopilot` run URL over upstream trigger URL."""
    run_id = str(os.environ.get("GITHUB_RUN_ID") or "").strip()
    if run_id.isdigit():
        server = str(os.environ.get("GITHUB_SERVER_URL") or "https://github.com").strip().rstrip("/")
        gh_repo = str(os.environ.get("GITHUB_REPOSITORY") or repo or "").strip().strip("/")
        if server and gh_repo:
            return f"{server}/{gh_repo}/actions/runs/{run_id}"
    return fallback_url


def run_codex_exec(codex_bin: str, prompt: str, *, snapshot_dir: Path, schema: dict[str, Any], model: str, effort: str, timeout_sec: int = DEFAULT_REVIEW_TIMEOUT_SEC, max_attempts: int = 2, runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run, clock_fn: Callable[[], float] = time.monotonic) -> tuple[dict[str, Any] | None, str]:
    before = _snapshot_tree(snapshot_dir)
    attempts = max(1, int(max_attempts))
    tmp = Path(tempfile.mkdtemp(prefix="autopilot-codex-rev-"))
    try:
        sp, op = tmp / "review-schema.json", tmp / "review-output.json"
        sp.write_text(json.dumps(schema, indent=2), encoding="utf-8", newline="\n")
        cmd = [codex_bin, "exec", "-m", model, "-c", f"model_reasoning_effort={effort}", "-c", "approval_policy=never", "-s", "read-only", "--ephemeral", "--skip-git-repo-check", "--color", "never", "--output-schema", str(sp), "-o", str(op), "-C", str(snapshot_dir), "-"]
        tsec = max(30, int(timeout_sec))
        deadline = clock_fn() + tsec
        last_err = ""
        for attempt in range(1, attempts + 1):
            remaining = tsec if attempt == 1 else int(deadline - clock_fn())
            if attempt > 1 and remaining < 60:
                return None, f"{last_err} (retry skipped: only {max(0, remaining)}s remaining)"
            op.unlink(missing_ok=True)
            err = ""
            try:
                proc = runner(cmd, cwd=snapshot_dir, input_text=prompt, timeout=remaining)
            except FileNotFoundError as exc:
                return None, f"codex exec failed: {exc}"
            except (subprocess.TimeoutExpired, OSError) as exc:
                proc = None
                err = f"codex exec failed: {exc}"
            if _snapshot_tree(snapshot_dir) != before:
                return None, "read-only integrity violation: PR snapshot changed during codex exec"
            if proc is not None:
                if proc.returncode != 0:
                    err = f"codex exec failed (rc={proc.returncode}): {(proc.stderr or proc.stdout or '').strip()[-400:]}"
                elif not op.is_file() or not (raw := op.read_text(encoding="utf-8", errors="replace").strip()):
                    err = "codex exec wrote empty or missing review output"
                else:
                    try:
                        parsed = json.loads(raw)
                    except json.JSONDecodeError as exc:
                        err = f"codex exec returned non-JSON review output: {exc}"
                    else:
                        if isinstance(parsed, dict):
                            return parsed, ""
                        err = f"codex exec returned non-object JSON: {type(parsed).__name__}"
            last_err = f"attempt {attempt}/{attempts}: {err}" if attempts > 1 else err
            print(f"[pr_auto_review] {last_err}", file=sys.stderr, flush=True)
        return None, last_err
    finally:
        _pr_autofix._safe_rmtree(tmp, warn_only=True)


def run_agy_exec(agy_bin: str, prompt: str, *, snapshot_dir: Path, schema: dict[str, Any], model: str, effort: str, timeout_sec: int = DEFAULT_REVIEW_TIMEOUT_SEC, max_attempts: int = 2, runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run, clock_fn: Callable[[], float] = time.monotonic) -> tuple[dict[str, Any] | None, str]:
    before = _snapshot_tree(snapshot_dir)
    attempts = max(1, int(max_attempts))
    tmp = Path(tempfile.mkdtemp(prefix="autopilot-agy-rev-"))
    try:
        sp, pp, cfg_p = tmp / "review-schema.json", tmp / "review-prompt.md", tmp / "agy-settings.json"
        sp.write_text(json.dumps(schema, indent=2), encoding="utf-8", newline="\n")
        pp.write_text(prompt, encoding="utf-8", newline="\n")
        # Explicitly deny non-read-only tools and `.git` reads so headless `plan` returns a tool error
        # instead of auto-denying an interactive prompt and exiting rc=0 without structured_output.
        cfg_p.write_text(_build_headless_review_settings(snapshot_dir), encoding="utf-8", newline="\n")
        tsec = max(30, int(timeout_sec))
        deadline = clock_fn() + tsec
        last_err = ""
        for attempt in range(1, attempts + 1):
            remaining = tsec if attempt == 1 else int(deadline - clock_fn())
            if attempt > 1 and remaining < 60:
                return None, f"{last_err} (retry skipped: only {max(0, remaining)}s remaining)"
            retry_hint = " Previous read-only attempt returned no structured JSON object (or hit a permission soft-deny); do NOT call any shell/command/write/web/MCP tool, do NOT read `.git/` or any path outside the snapshot workspace, and emit ONLY the final JSON object matching the schema." if attempt > 1 else ""
            msg = (
                f"Read and follow the complete PR review instructions in {pp}. "
                "Strict read-only mode: use ONLY built-in file read/search tools; NEVER call Bash/shell/command, write/edit, web, or MCP tools, and do not modify, create, or delete any files. "
                "The workspace is an isolated `git archive` source snapshot with NO `.git` directory or commit history; inspect ONLY source files inside this workspace (plus the prompt file above) and NEVER read `.git/` or any external path. "
                f"Budget: focus only on high-risk changed files (at most ~25 targeted file reads / <= 10 turns) and emit your final JSON verdict well within {max(30, remaining - 90)}s.{retry_hint}"
            )
            cmd = _pr_autofix._build_agy_cmd(agy_bin, mode="plan", model=model, effort=effort, add_dir=tmp, settings_path=cfg_p, timeout_sec=remaining, print_msg=msg, schema_path=sp)
            try:
                proc = runner(cmd, cwd=snapshot_dir, input_text="", timeout=remaining + 30)
            except (subprocess.TimeoutExpired, OSError) as exc:
                return None, f"agy print failed: {exc}"
            if _snapshot_tree(snapshot_dir) != before:
                return None, "read-only integrity violation: PR snapshot changed during agy print"
            if proc.returncode != 0:
                return None, f"agy print failed (rc={proc.returncode}): {(proc.stderr or proc.stdout or '').strip()[-400:]}"
            parsed, err = _extract_agy_json_envelope(proc.stdout or "", proc.stderr or "")
            if parsed is not None:
                return parsed, ""
            last_err = f"attempt {attempt}/{attempts}: {err}" if attempts > 1 else err
            print(f"[pr_auto_review] {last_err}", file=sys.stderr, flush=True)
            if not err.startswith(_RETRYABLE_AGY_OUTPUT_PREFIXES):
                return None, err
        return None, last_err
    finally:
        _pr_autofix._safe_rmtree(tmp, warn_only=True)


def submit_bot_review(pr_number: int, head_sha: str, verdict: str, body_markdown: str, *, role: str = "reviewer", gh_bot_path: Path = DEFAULT_GH_BOT_PATH, python_exe: str | None = None, runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run) -> tuple[bool, bool, str]:
    flag = {"APPROVE": "--approve", "REQUEST_CHANGES": "--request-changes"}.get(verdict)
    if not flag:
        return False, False, f"unsupported review verdict: {verdict!r}"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", prefix="autopilot-rev-body-", suffix=".md", delete=False) as bf:
        bf.write(body_markdown)
        bpath = Path(bf.name)
    try:
        proc = runner([python_exe or sys.executable, "-X", "utf8", "-B", str(gh_bot_path), "pr-review", "--as", role, "--pr", str(pr_number), flag, "--commit-id", head_sha, "--body-file", str(bpath)], timeout=60)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            return False, "head sha mismatch" in err.lower(), err if "head sha mismatch" in err.lower() else f"gh_bot.py pr-review failed (rc={proc.returncode}): {err}"
        return True, False, ""
    finally:
        bpath.unlink(missing_ok=True)


def fetch_pr_overview(repo: str, pr_number: int, *, runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run) -> tuple[dict[str, Any] | None, str]:
    proc = runner(["gh", "pr", "view", str(pr_number), "-R", repo, "--json", PR_OVERVIEW_FIELDS], timeout=30)
    if proc.returncode != 0:
        return None, f"gh pr view failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON from gh pr view: {exc}"
    return (data, "") if isinstance(data, dict) else (None, "unexpected non-object JSON from gh pr view")


def resolve_pr_number_from_event(repo: str, event_data: dict[str, Any], *, default_branch: str = "main", runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run) -> tuple[int | None, str, str, str]:
    wf = event_data.get("workflow_run")
    if not isinstance(wf, dict):
        return None, "", "", ""
    sha, conc, url, branch = str(wf.get("head_sha") or "").strip(), str(wf.get("conclusion") or "").strip().upper(), str(wf.get("html_url") or "").strip(), str(wf.get("head_branch") or "").strip()
    for pr in wf.get("pull_requests") or ():
        base_ref = str(((pr.get("base") or {}).get("ref")) or "").strip() if isinstance(pr, dict) else ""
        if isinstance(pr, dict) and _is_positive_int(pr.get("number")) and (not base_ref or base_ref == default_branch):
            return int(pr["number"]), sha, conc, url
    if branch:
        proc = runner(["gh", "pr", "list", "-R", repo, "--state", "open", "--base", default_branch, "--head", branch, "--json", "number,headRefOid,isCrossRepository"], timeout=30)
        if proc.returncode == 0 and proc.stdout.strip():
            try:
                listed = json.loads(proc.stdout)
            except json.JSONDecodeError:
                listed = []
            if isinstance(listed, list):
                for it in listed:
                    if isinstance(it, dict) and sha and str(it.get("headRefOid") or "").strip() == sha and _is_positive_int(it.get("number")):
                        return int(it["number"]), sha, conc, url
                if len(listed) == 1 and isinstance(listed[0], dict) and _is_positive_int(listed[0].get("number")):
                    return int(listed[0]["number"]), sha, conc, url
    return None, sha, conc, url


def post_idempotent_comment(repo: str, pr_number: int, head_sha: str, status: str, body: str, *, bot_role: str = "", gh_bot_path: Path = DEFAULT_GH_BOT_PATH, runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run) -> bool:
    marker = comment_marker(pr_number, head_sha, status)
    proc = runner(["gh", "api", "--paginate", f"repos/{repo}/issues/{pr_number}/comments?per_page=100"], timeout=30)
    if proc.returncode == 0:
        items, err = merge_gate._parse_paginated_json_arrays(proc.stdout)
        if not err and items and any(marker in str(c.get("body") or "") for c in items):
            return False
    ok, _ = _pr_autofix.post_pr_comment(repo, pr_number, body, bot_role=bot_role, gh_bot_path=gh_bot_path, prefix="pr-autopilot-note-", runner=runner)
    return ok


IN_PROGRESS_LABEL_COLOR = "0969DA"
IN_PROGRESS_LABEL_DESC = "PR checks or Autopilot review/auto-fix in progress"


def ensure_and_add_label(repo: str, pr_number: int, label: str, *, color: str = "B60205", description: str = "Auto-merge paused by PR Autopilot; requires human decision", runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run) -> bool:
    if not label:
        return False
    runner(["gh", "label", "create", label, "-R", repo, "--color", color, "--description", description, "--force"], timeout=20)
    proc = runner(["gh", "pr", "edit", str(pr_number), "-R", repo, "--add-label", label], timeout=20)
    return proc.returncode == 0


def remove_label_if_present(repo: str, pr_number: int, existing_labels: Sequence[str], label: str, *, runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run) -> bool:
    matches = [lbl for lbl in existing_labels if label and lbl.lower() == label.lower()]
    if not matches:
        return True
    ok = True
    for actual in matches:
        if runner(["gh", "pr", "edit", str(pr_number), "-R", repo, "--remove-label", actual], timeout=20).returncode != 0:
            ok = False
    return ok


def escalate_needs_human(repo: str, pr_number: int, head_sha: str, status: str, blockers: Sequence[str], *, label: str = "needs-human", label_color: str = "B60205", label_description: str = "Auto-merge paused by PR Autopilot; requires human decision", ready_to_merge: bool = False, run_url: str = "", mention_login: str | None = None, assign_owner: bool = True, bot_role: str = "reviewer", gh_bot_path: Path = DEFAULT_GH_BOT_PATH, runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run) -> None:
    ensure_and_add_label(repo, pr_number, label, color=label_color, description=label_description, runner=runner)
    default_owner = repo.split("/", 1)[0].strip() if "/" in repo else ""
    target = (default_owner if mention_login is None else str(mention_login)).strip().lstrip("@")
    if assign_owner and target:
        runner(["gh", "pr", "edit", str(pr_number), "-R", repo, "--add-assignee", target], timeout=20)
    body = format_escalation_comment(pr_number, head_sha, status, blockers, run_url=run_url, ready_to_merge=ready_to_merge, mention_login=target)
    post_idempotent_comment(repo, pr_number, head_sha, status, body, bot_role=bot_role, gh_bot_path=gh_bot_path, runner=runner)


def _fetch_merge_gate_with_retry(repo: str, pr_number: int, *, max_attempts: int = 3, delay_sec: float = 3.0, expected_review_head: str = "", required_bot_login: str = "", fetch_fn: Callable[[str, int], tuple[dict[str, Any] | None, str]] | None = None, sleep_fn: Callable[[float], None] = time.sleep) -> tuple[dict[str, Any] | None, str]:
    active_fetch = fetch_fn or merge_gate.fetch_pr_data
    last_data: dict[str, Any] | None = None
    for attempt in range(max(1, max_attempts)):
        data, err = active_fetch(repo, pr_number)
        if data is None:
            return None, err
        last_data = data
        live_oid = str(data.get("headRefOid") or "").strip()
        if expected_review_head and live_oid and live_oid != expected_review_head:
            return data, ""
        mergeable_ok = str(data.get("mergeable") or "").strip().upper() != "UNKNOWN"
        review_ok = not expected_review_head or find_existing_bot_review(data.get("reviews"), expected_review_head, bot_login=required_bot_login) is not None
        if mergeable_ok and review_ok:
            return data, ""
        if attempt + 1 < max_attempts:
            sleep_fn(delay_sec)
    return last_data, ""


def run_autopilot(*, repo: str, policy: dict[str, Any], repo_root: Path = REPO_ROOT, pr_number: int | None = None, event_data: dict[str, Any] | None = None, dry_run_override: bool = False, skip_review: bool = False, codex_bin_override: str = "", runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run, sleep_fn: Callable[[float], None] = time.sleep) -> tuple[int, dict[str, Any]]:
    default_branch = str(policy.get("default_branch") or "main").strip() or "main"
    rev_cfg = policy.get("review") or {}
    bot_login = str(rev_cfg.get("bot_login") or DEFAULT_REVIEWER_BOT).strip()
    reviewer_role = str(rev_cfg.get("reviewer_role") or "reviewer").strip()
    engine = str(rev_cfg.get("engine") or "agy").strip().lower()
    engine_label = "AGY" if engine == "agy" else "Codex"
    model = str(rev_cfg.get("model") or ("gemini-4-carbon-high" if engine == "agy" else "codex/gpt-6.3-astra")).strip()
    effort = str(rev_cfg.get("effort") or ("high" if engine == "agy" else "medium")).strip()
    timeout_sec = int(rev_cfg.get("timeout_sec") or DEFAULT_REVIEW_TIMEOUT_SEC)
    max_inline = int(rev_cfg.get("max_inline_diff_bytes") or DEFAULT_MAX_INLINE_DIFF_BYTES)
    blocking_cats = list(rev_cfg.get("blocking_categories") or [])
    am_cfg = ((policy.get("merge_gate") or {}).get("auto_merge")) or {}
    esc_label, ready_label, in_progress_label = merge_gate.resolve_status_labels(policy)
    effective_dry_run = bool(dry_run_override) or bool(am_cfg.get("dry_run", False))

    expected_sha, wf_conclusion, wf_run_id, trigger_run_url = "", "SUCCESS", "", ""
    if event_data is not None and "workflow_run" in event_data:
        wf = event_data.get("workflow_run") or {}
        wf_run_id = str(wf.get("id") or "").strip()
        trig_ev = str(wf.get("event") or "").strip().lower()
        if trig_ev != "pull_request":
            return 0, {"status": "skipped", "reason": f"workflow_run event={trig_ev!r} (not pull_request)"}
        resolved_pr, expected_sha, wf_conclusion, trigger_run_url = resolve_pr_number_from_event(repo, event_data, default_branch=default_branch, runner=runner)
        pr_number = resolved_pr if pr_number is None else pr_number
        if pr_number is None:
            return 0, {"status": "skipped", "reason": "no matching open pull request found for workflow_run"}
    run_url = _resolve_current_run_url(repo, trigger_run_url)
    if not pr_number:
        return 1, {"status": "error", "reason": "missing --pr or workflow_run event"}

    pr_meta, err = fetch_pr_overview(repo, pr_number, runner=runner)
    if pr_meta is None:
        return 1, {"status": "error", "pr": pr_number, "reason": err}
    tracked_labels = list(merge_gate._extract_label_names(pr_meta.get("labels")))
    added_in_progress = False

    def _labels_for(meta_obj: dict[str, Any] | None = None) -> list[str]:
        if meta_obj is None:
            return list(tracked_labels)
        cur = list(merge_gate._extract_label_names(meta_obj.get("labels")))
        if added_in_progress and in_progress_label and not any(lbl.lower() == in_progress_label.lower() for lbl in cur):
            cur.append(in_progress_label)
        return cur

    def _drop_label(label: str, *, meta_obj: dict[str, Any] | None = None) -> bool:
        nonlocal added_in_progress
        if not label:
            return True
        ok = remove_label_if_present(repo, pr_number, _labels_for(meta_obj), label, runner=runner)
        if ok:
            low = label.lower()
            tracked_labels[:] = [lbl for lbl in tracked_labels if lbl.lower() != low]
            if in_progress_label and low == in_progress_label.lower():
                added_in_progress = False
        return ok

    def _clear_other_labels(meta_obj: dict[str, Any] | None, targets: Sequence[str], added_label: str = "") -> None:
        skip_low = added_label.lower()
        for target_label in targets:
            if target_label and target_label.lower() != skip_low:
                _drop_label(target_label, meta_obj=meta_obj)

    def _clear_in_progress_on_exit() -> None:
        if not effective_dry_run and in_progress_label:
            _drop_label(in_progress_label)

    def _enter_in_progress(*, force: bool = False) -> None:
        nonlocal added_in_progress
        if effective_dry_run:
            return
        stale_targets = [lbl for lbl in (esc_label, ready_label) if lbl and lbl.lower() != in_progress_label.lower()]
        present_stale = [lbl for lbl in stale_targets if any(cur.lower() == lbl.lower() for cur in tracked_labels)]
        if not present_stale and not force:
            return
        all_cleared = all(_drop_label(lbl) for lbl in present_stale)
        if all_cleared and in_progress_label and not any(cur.lower() == in_progress_label.lower() for cur in tracked_labels):
            if ensure_and_add_label(repo, pr_number, in_progress_label, color=IN_PROGRESS_LABEL_COLOR, description=IN_PROGRESS_LABEL_DESC, runner=runner):
                tracked_labels.append(in_progress_label)
                added_in_progress = True

    if (state := str(pr_meta.get("state") or "").strip().upper()) != "OPEN":
        _clear_in_progress_on_exit()
        return 0, {"status": "skipped", "pr": pr_number, "reason": f"PR state is {state}"}
    if (base_ref := str(pr_meta.get("baseRefName") or "").strip()) != default_branch:
        _clear_in_progress_on_exit()
        return 0, {"status": "skipped", "pr": pr_number, "reason": f"baseRefName={base_ref!r} != {default_branch!r}"}
    if bool(pr_meta.get("isDraft")) and bool(rev_cfg.get("skip_draft", True)):
        _clear_in_progress_on_exit()
        return 0, {"status": "skipped", "pr": pr_number, "reason": "PR is Draft"}
    head_sha = str(pr_meta.get("headRefOid") or "").strip()
    if not SHA_40_RE.match(head_sha):
        return 1, {"status": "error", "pr": pr_number, "reason": f"invalid headRefOid: {head_sha!r}"}
    if expected_sha and expected_sha != head_sha:
        return 0, {"status": "skipped", "pr": pr_number, "reason": f"superseded: workflow_run head={expected_sha[:12]}, current head={head_sha[:12]}"}

    def _pause(reason: str, blockers: Sequence[str], *, meta_obj: dict[str, Any] | None = None, **extra: Any) -> tuple[int, dict[str, Any]]:
        bl = list(blockers)
        _clear_other_labels(meta_obj, (ready_label, in_progress_label), esc_label)
        escalate_needs_human(repo, pr_number, head_sha, reason, bl, label=esc_label, run_url=run_url, bot_role=reviewer_role, runner=runner)
        return 0, {"status": "needs-human", "reason": reason, "pr": pr_number, "head_sha": head_sha, **extra, "blockers": bl}

    def _ready_to_merge(reasons: Sequence[str], *, meta_obj: dict[str, Any], guardrails: dict[str, Any], **extra: Any) -> tuple[int, dict[str, Any]]:
        bl = list(reasons)
        reason = "protected-path-confirm" if guardrails.get("protected_hits") and len(bl) == 1 else "manual-merge-required"
        _clear_other_labels(meta_obj, (esc_label, in_progress_label), ready_label)
        escalate_needs_human(repo, pr_number, head_sha, "ready-to-merge", bl, label=ready_label, label_color="0E8A16", label_description="All checks and AI review passed; ready for manual merge", ready_to_merge=True, run_url=run_url, bot_role=reviewer_role, runner=runner)
        return 0, {"status": "ready-to-merge", "reason": reason, "pr": pr_number, "head_sha": head_sha, **extra, "guardrails": guardrails, "blockers": bl}

    def _fail(err_status: str, blockers: Sequence[str], *, meta_obj: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        bl = list(blockers)
        _clear_other_labels(meta_obj, (ready_label, in_progress_label), esc_label)
        escalate_needs_human(repo, pr_number, head_sha, err_status, bl, label=esc_label, run_url=run_url, bot_role=reviewer_role, runner=runner)
        return 1, {"status": err_status, "pr": pr_number, "head_sha": head_sha, "blockers": bl}

    if pr_meta.get("isCrossRepository") is True and not bool(am_cfg.get("allow_fork_prs", False)):
        return _pause("fork-pr", ["Cross-repository fork PR is blocked from automated review and auto-merge."])
    blk_labels = {str(lbl).strip().lower() for lbl in (am_cfg.get("block_labels") or []) if str(lbl).strip()}
    if hit_lbls := sorted({l for l in merge_gate._extract_label_names(pr_meta.get("labels")) if l.lower() in blk_labels}):
        _clear_in_progress_on_exit()
        return 0, {"status": "skipped", "pr": pr_number, "head_sha": head_sha, "reason": f"blocked by label(s): {', '.join(hit_lbls)}"}

    af_cfg = rev_cfg.get("auto_fix") if isinstance(rev_cfg.get("auto_fix"), dict) else {}
    af_triggers = {str(t).strip().lower() for t in (af_cfg.get("triggers") or []) if str(t).strip()}
    raw_max_af = rev_cfg.get("max_auto_fix_rounds", 0)
    af_enabled = merge_gate._is_non_negative_int(raw_max_af) and int(raw_max_af) > 0 and af_cfg.get("enabled") is True
    files_cache: tuple[list[dict[str, Any]] | None, str] | None = None

    def _get_files() -> tuple[list[dict[str, Any]] | None, str]:
        nonlocal files_cache
        if files_cache is None:
            files_cache = merge_gate.fetch_pr_files(repo, pr_number)
        return files_cache

    def _run_autofix(trigger: str, base_blocker: str, pf_list: list[dict[str, Any]], ctx: str, *, review_findings: Sequence[dict[str, Any]] | None = None, **extra: Any) -> tuple[int, dict[str, Any]]:
        _enter_in_progress()
        af_agy_bin = find_agy_executable(codex_bin_override if engine == "agy" else "")
        af_codex_bin = find_codex_executable(codex_bin_override if engine == "codex" else "")
        outcome, info = _invoke_autofix_safe(repo=repo, pr_number=pr_number, pr_meta=pr_meta, pr_files=pf_list, head_sha=head_sha, trigger=trigger, failure_context=ctx or base_blocker, review_findings=review_findings, policy=policy, repo_root=repo_root, agy_bin=af_agy_bin, codex_bin=af_codex_bin, gh_bot_path=DEFAULT_GH_BOT_PATH, dry_run=effective_dry_run, run_url=run_url, runner=runner)
        if outcome == "pushed":
            _enter_in_progress(force=True)
            return 0, {"status": "autofix-pushed", "pr": pr_number, "head_sha": head_sha, **extra, **info}
        if outcome == "superseded":
            return 0, {"status": "skipped", "pr": pr_number, "reason": info.get("reason", "superseded")}
        if outcome == "dry-run":
            return 0, {"status": "dry-run-autofix", "pr": pr_number, "head_sha": head_sha, **extra, **info}
        extra_info = {k: v for k, v in info.items() if k in ("failure_fingerprint", "rounds_used", "max_rounds")}
        return _pause(str(info.get("reason") or ("ci-failed" if trigger == "ci-failed" else "changes-requested")), [base_blocker, *(info.get("blockers") or [])], **extra_info, **extra)

    if wf_conclusion in CANCELLED_CONCLUSIONS:
        _clear_in_progress_on_exit()
        return 0, {"status": "skipped", "pr": pr_number, "reason": f"PR Check conclusion={wf_conclusion}"}

    rel_forbid, rel_forbid_err = merge_gate.resolve_forbid_release_in_feature_pr(policy)
    if rel_forbid is None:
        return _pause("guardrail-blocked", [rel_forbid_err])
    if rel_forbid:
        pf_rel, pf_rel_err = _get_files()
        if pf_rel is None:
            return _pause("guardrail-blocked", [f"failed to fetch PR files for release-file guard (fail-closed): {pf_rel_err}"])
        rel_ok, rel_hits, rel_blockers = merge_gate.evaluate_feature_pr_release_files(pf_rel, policy, reported_count=pr_meta.get("changedFiles"))
        if not rel_ok:
            return _pause("guardrail-blocked", rel_blockers, release_file_hits=rel_hits)

    if wf_conclusion != "SUCCESS":
        base_blk = f"PR Check did not succeed (conclusion={wf_conclusion or 'UNKNOWN'}); AI review skipped."
        if af_enabled and "ci-failed" in af_triggers:
            pf_list, pf_err = _get_files()
            if pf_list is None:
                return _pause("ci-failed", [base_blk, pf_err])
            log_txt, log_err = _pr_autofix.fetch_failed_run_log(repo, wf_run_id, max_bytes=int(af_cfg.get("max_log_bytes") or _pr_autofix.DEFAULT_MAX_LOG_BYTES), runner=runner)
            if log_err and not effective_dry_run:
                return _pause("ci-failed", [base_blk, f"auto-fix skipped: {log_err}"])
            return _run_autofix("ci-failed", base_blk, pf_list, log_txt)
        return _pause("ci-failed", [base_blk])

    req_reviewers = _reviewer_logins(bot_login)
    prior_p0_review = merge_gate.has_prior_changes_requested(pr_meta.get("reviews"), req_reviewers)
    if not prior_p0_review and isinstance(pr_meta.get("comments"), list):
        trusted_af = _pr_autofix.trusted_marker_authors(repo, bot_login=bot_login, coder_login=str(af_cfg.get("coder_login") or _pr_autofix.DEFAULT_CODER_BOT))
        prior_p0_review = any(
            r.get("trigger") == "p0-review"
            for r in _pr_autofix.parse_autofix_rounds_from_comments(pr_meta["comments"], pr_number, trusted_authors=trusted_af)
        )

    vs_cfg = am_cfg.get("fast_track_version_sync")
    fast_track_enabled = (
        am_cfg.get("fast_track_release_pr") is True
        or am_cfg.get("fast_track_doc_pr") is True
        or (isinstance(vs_cfg, dict) and vs_cfg.get("enabled") is True)
    )
    ft_action, ft_reason = "", ""
    if fast_track_enabled and not prior_p0_review and (pf0 := _get_files()[0]) is not None:
        ft_action, ft_reason = merge_gate.evaluate_fast_track(pf0, policy, reported_count=pr_meta.get("changedFiles"))
    fast_track = bool(ft_action)

    existing = find_existing_bot_review(pr_meta.get("reviews"), head_sha, bot_login=bot_login) if bool(rev_cfg.get("idempotent_by_head_sha", True)) else None
    review_state, review_action, submitted_body = existing, (ft_action if fast_track else ("reused" if existing else "skipped")), ""
    validated_findings: list[dict[str, Any]] | None = None
    if not fast_track and not skip_review and existing is None:
        pr_author = str(((pr_meta.get("author") or {}).get("login")) or "").strip().lower()
        if pr_author in _reviewer_logins(bot_login):
            return _pause("self-review-blocked", [f"Cannot self-review PR opened by {pr_author}."])
        if engine not in SUPPORTED_REVIEW_ENGINES:
            return _fail("reviewer-error", [f"Unsupported review engine {engine!r}; expected one of {list(SUPPORTED_REVIEW_ENGINES)}."])
        rev_bin = find_agy_executable(codex_bin_override) if engine == "agy" else find_codex_executable(codex_bin_override)
        if not rev_bin:
            return _fail("reviewer-error", [f"`{engine}` executable not found on self-hosted runner."])
        _enter_in_progress()
        snap_td = Path(tempfile.mkdtemp(prefix="pr-autopilot-snap-", dir=_pr_autofix._resolve_temp_dir()))
        try:
            snap_dir = snap_td / "src"
            ok_arch, arch_err = extract_git_archive_safe(repo_root, head_sha, snap_dir, pr_number=pr_number)
            if not ok_arch:
                return _fail("reviewer-error", [f"Failed to isolate PR snapshot: {arch_err}"])
            d_stat, changed, d_text, trunc, d_err = compute_pr_diff_bundle(repo_root, default_branch, head_sha, max_inline_bytes=max_inline)
            if d_err:
                return _fail("reviewer-error", [f"Failed to compute PR diff: {d_err}"])
            try:
                block_sevs = _normalize_block_severities(rev_cfg.get("block_on_severities"))
                schema = build_output_schema(blocking_cats, block_severities=block_sevs)
            except ValueError as exc:
                return _fail("reviewer-error", [f"Invalid review policy configuration: {exc}"])
            prior = find_latest_prior_changes_requested(pr_meta.get("reviews"), head_sha, bot_login=bot_login) if bool(rev_cfg.get("incremental_rereview", True)) else None
            inc_diff, inc_trunc, inc_avail = compute_incremental_diff(repo_root, prior["commit_oid"], head_sha, max_bytes=max(2048, max_inline // 2)) if prior else ("", False, False)
            prompt = build_review_prompt(pr_meta, d_stat, changed, d_text, policy, truncated=trunc, prior_review=prior, incremental_diff=inc_diff, incremental_truncated=inc_trunc, incremental_available=inc_avail)
            raw_v, exec_err = (run_agy_exec if engine == "agy" else run_codex_exec)(rev_bin, prompt, snapshot_dir=snap_dir, schema=schema, model=model, effort=effort, timeout_sec=timeout_sec, runner=runner)
            if raw_v is None:
                return _fail("reviewer-error", [f"{engine_label} read-only review failed: {exec_err}"])
            validated, val_errs = validate_review_payload(raw_v, blocking_categories=blocking_cats, repo_root=snap_dir, changed_files=changed, block_severities=block_sevs)
            if validated is None:
                return _fail("reviewer-error", [f"{engine_label} output failed strict evidence/schema gate (fail-closed):", *val_errs])
        finally:
            _pr_autofix._safe_rmtree(snap_td, warn_only=True)
        validated_findings = list(validated.get("blocking_findings") or [])
        body_md = render_review_markdown(validated, head_sha=head_sha, model=model, effort=effort, is_rereview=prior is not None and inc_avail, bot_login=bot_login)
        sub_ok, superseded, sub_err = submit_bot_review(pr_number, head_sha, validated["verdict"], body_md, role=reviewer_role, runner=runner)
        if superseded:
            return 0, {"status": "skipped", "pr": pr_number, "reason": "PR head SHA moved during review"}
        if not sub_ok:
            return _fail("reviewer-error", [f"Failed to post bot review: {sub_err}"])
        review_action, review_state, submitted_body = "submitted", ("APPROVED" if validated["verdict"] == "APPROVE" else "CHANGES_REQUESTED"), body_md

    if not fast_track and review_state == "CHANGES_REQUESTED":
        base_blk = f"`{bot_login}` requested changes on commit `{head_sha[:12]}` (see review above)."
        if af_enabled and "p0-review" in af_triggers:
            pf_list, pf_err = _get_files()
            if pf_list is None:
                return _pause("changes-requested", [base_blk, pf_err], review_action=review_action)
            prior_body = next((e[4] for e in reversed(_bot_decisive_reviews(pr_meta.get("reviews"), bot_login)) if e[3] == head_sha and e[2] == "CHANGES_REQUESTED"), "")
            return _run_autofix("p0-review", base_blk, pf_list, submitted_body or prior_body, review_findings=validated_findings, review_action=review_action)
        return _pause("changes-requested", [base_blk], review_action=review_action)

    if prior_p0_review and review_state != "APPROVED":
        return _pause(
            "merge-blocked",
            [f"exact-head re-review approval from `{bot_login}` is required on `{head_sha[:12]}` after prior P0 `CHANGES_REQUESTED` before merge gate can pass."],
            review_action=review_action,
        )

    gate_data, gate_err = _fetch_merge_gate_with_retry(repo, pr_number, expected_review_head=head_sha if review_action == "submitted" else "", required_bot_login=bot_login, sleep_fn=sleep_fn)
    if gate_data is None:
        return _fail("merge-error", [f"Failed to fetch PR merge gate state: {gate_err}"])
    if (cur_head := str(gate_data.get("headRefOid") or "").strip()) != head_sha:
        return 0, {"status": "skipped", "pr": pr_number, "reason": f"superseded before merge: reviewed {head_sha[:12]}, current {cur_head[:12]}"}
    gate_v = merge_gate.evaluate_merge_gate(gate_data, required_reviewers=req_reviewers, require_review=(not fast_track) or prior_p0_review)
    guard_meta, gm_err = (gate_data, "") if merge_gate.has_guardrail_fields(gate_data) else merge_gate.fetch_pr_guardrail_meta(repo, pr_number)
    pr_files, pf_err = _get_files()
    if guard_meta is None or pr_files is None:
        return _fail("merge-error", [b for b in (gm_err, pf_err) if b])
    guard_v = merge_gate.evaluate_auto_merge_guardrails(guard_meta, pr_files, policy)
    if not guard_v["ok"]:
        if gate_v["ok"] and bool(guard_v.get("manual_merge_only")):
            return _ready_to_merge(guard_v["blockers"], meta_obj=guard_meta, guardrails=guard_v, review_action=review_action)
        return _pause("guardrail-blocked", guard_v["blockers"], meta_obj=guard_meta, review_action=review_action, guardrails=guard_v)
    if not gate_v["ok"]:
        return _pause("merge-blocked", gate_v["blockers"], meta_obj=guard_meta, review_action=review_action)
    if effective_dry_run:
        body = format_escalation_comment(pr_number, head_sha, "dry-run-ready", [f"changed_files={guard_v['changed_files_count']}, prod_changed_lines={guard_v['prod_changed_lines']}", f"checks={gate_v['checks_passed']}/{gate_v['checks_total']}"], run_url=run_url, dry_run=True)
        post_idempotent_comment(repo, pr_number, head_sha, "dry-run-ready", body, bot_role=reviewer_role, runner=runner)
        return 0, {"status": "dry-run-ready", "pr": pr_number, "head_sha": head_sha, "review_action": review_action, "merged": False, "would_merge": True}

    _clear_other_labels(guard_meta, (esc_label, ready_label, in_progress_label))
    if fast_track:
        ft_label = _FAST_TRACK_LABELS.get(ft_action, "快道")
        ft_body = f"{comment_marker(pr_number, head_sha, ft_action)}\n### PR Autopilot {ft_label}：`{ft_action}` (`{head_sha[:12]}`)\n\n已确认命中{ft_label}（{ft_reason}），按策略跳过 AI 审阅；`PR Check` 全部通过（`{gate_v['checks_passed']}/{gate_v['checks_total']}`），即将执行 Squash 自动合入（`--match-head-commit`）。\n"
        post_idempotent_comment(repo, pr_number, head_sha, ft_action, ft_body, bot_role=reviewer_role, runner=runner)
    merged, merge_msg = merge_gate.execute_squash_merge(repo, pr_number, head_sha)
    if not merged:
        return _fail("merge-error", [f"Squash merge failed: {merge_msg}"])
    return 0, {"status": "merged", "pr": pr_number, "head_sha": head_sha, "review_action": review_action, "merged": True, "merge_output": merge_msg}


def _write_step_summary(result: dict[str, Any]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not path:
        return
    lines = ["## PR Autopilot Summary", "", f"- **Status**: `{result.get('status', 'unknown')}`"]
    for label, val in (("PR", f"#{result['pr']}" if result.get("pr") else ""), ("Head SHA", str(result.get("head_sha") or "")[:12]), ("Review", str(result.get("review_action") or "")), ("Fix SHA", str(result.get("fix_sha") or "")[:12])):
        if val:
            lines.append(f"- **{label}**: `{val}`")
    if result.get("reason"):
        lines.append(f"- **Reason**: {result['reason']}")
    if result.get("round") and result.get("max_rounds"):
        eng_info = f" via `{result.get('engine')}/{result.get('model') or 'default'}`" if result.get("engine") else ""
        lines.append(f"- **Auto-Fix Round**: `{result['round']}/{result['max_rounds']}` (`{result.get('trigger', '')}`){eng_info}")
    if blockers := result.get("blockers") or []:
        sec_title = "Confirmation Notes" if result.get("status") == "ready-to-merge" else "Blockers"
        lines.extend([f"- **{sec_title}**:", *(f"  - {b}" for b in blockers)])
    try:
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(lines) + "\n")
    except OSError:
        pass


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Unattended PR read-only review, bounded auto-fix & autopilot")
    p = parser.add_subparsers(dest="command", required=True).add_parser("autopilot")
    p.add_argument("--repo", default="")
    p.add_argument("--repo-root", type=Path, default=None)
    p.add_argument("--policy", type=Path, default=DEFAULT_POLICY_PATH)
    p.add_argument("--pr", type=int, default=None)
    p.add_argument("--event-path", type=Path, default=None)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--skip-review", action="store_true")
    p.add_argument("--codex-bin", "--reviewer-bin", dest="codex_bin", default="")
    p.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    target_root = args.repo_root.resolve() if args.repo_root is not None else None
    pol_path = args.policy
    if not pol_path.is_absolute() and target_root is not None and not pol_path.is_file() and (target_root / pol_path).is_file():
        pol_path = target_root / pol_path
    if target_root is None:
        try:
            pol_path.resolve().relative_to(REPO_ROOT.resolve())
            target_root = REPO_ROOT
        except ValueError:
            target_root = Path.cwd().resolve()
    policy = merge_gate.load_policy(pol_path)
    repo = (args.repo or str(policy.get("repository") or merge_gate.DEFAULT_REPO)).strip()
    event_data = loaded if (args.event_path and args.event_path.is_file() and isinstance(loaded := json.loads(args.event_path.read_text(encoding="utf-8")), dict)) else None
    try:
        rc, result = run_autopilot(repo=repo, policy=policy, repo_root=target_root, pr_number=args.pr, event_data=event_data, dry_run_override=bool(args.dry_run), skip_review=bool(args.skip_review), codex_bin_override=str(args.codex_bin or ""))
    except Exception as exc:  # noqa: BLE001
        err_msg = f"unexpected PR autopilot error ({type(exc).__name__}): {exc}"
        ev_wf = event_data.get("workflow_run") if isinstance(event_data, dict) else None
        ev_prs = ev_wf.get("pull_requests") if isinstance(ev_wf, dict) else None
        ev_pr = ev_prs[0].get("number") if isinstance(ev_prs, list) and ev_prs and isinstance(ev_prs[0], dict) and _is_positive_int(ev_prs[0].get("number")) else None
        fail_pr, fail_sha, fail_url = args.pr or ev_pr, (str(ev_wf.get("head_sha") or "").strip() if isinstance(ev_wf, dict) else ""), _resolve_current_run_url(repo, str(ev_wf.get("html_url") or "").strip() if isinstance(ev_wf, dict) else "")
        if repo and fail_pr:
            try:
                esc_lbl, _, ip_lbl = merge_gate.resolve_status_labels(policy)
                if ip_lbl and ip_lbl.lower() != esc_lbl.lower():
                    _default_run(["gh", "pr", "edit", str(int(fail_pr)), "-R", repo, "--remove-label", ip_lbl], timeout=20)
                escalate_needs_human(repo, int(fail_pr), fail_sha, "error", [err_msg], label=esc_lbl, run_url=fail_url, bot_role=str(((policy.get("review") or {}).get("reviewer_role")) or "reviewer").strip())
            except Exception:  # noqa: BLE001
                pass
        rc, result = 1, {"status": "error", "pr": fail_pr, "head_sha": fail_sha, "reason": err_msg, "blockers": [err_msg]}
    _write_step_summary(result)
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    else:
        print(f"[pr_auto_review] status={result.get('status')} pr={result.get('pr')} reason={result.get('reason', '')}", flush=True)
        for b in result.get("blockers") or []:
            print(f"  - {b}", file=sys.stderr, flush=True)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
