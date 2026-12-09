#!/usr/bin/env python3
"""Unattended PR read-only review, bounded auto-fix, & fail-closed autopilot.

Designed to run from trusted `main` (via `.github/workflows/pr-autopilot.yml`
`workflow_run` on `PR Check`) so untrusted PR branches can never weaken
`.autopilot/policy.json`, reviewer prompts, evidence gates, or merge guardrails.

Outcomes:
- RELEASE FAST-TRACK: non-fork PR exclusively touching `release.allowed_files`
  (incl. `VERSION` or `CHANGELOG.md`) with green `PR Check` & `MERGEABLE` ->
  skip AI review and squash-merge directly (`--match-head-commit`).
- GREEN: `PR Check` succeeded + reviewer bot (`policy.review.bot_login`) APPROVED exact `headRefOid`
  (0 blocking `P0` findings) + `MERGEABLE` + `auto_merge` guardrails pass ->
  squash merge via `--squash --delete-branch --match-head-commit <HEAD_SHA>`.
- BOUNDED AUTO-FIX (at most `review.max_auto_fix_rounds`, default 2): on
  same-repo non-protected PR `PR Check` failure or `P0` `CHANGES_REQUESTED`,
  run `agy` in `--mode accept-edits --sandbox` inside a token-free isolated
  clone, verify diff & configured `auto_fix.verify_command`, record a
  trusted persistent HTML round marker BEFORE pushing, and push via
  `scripts/gh_bot.py --as <coder_role>` to trigger the next CI + review cycle.
- NEEDS-HUMAN: budget exhausted (`2/2`), fork PR, protected meta-path hit,
  hold label, conflict, or verification/tool error -> apply `needs-human`
  label + 1 idempotent summary comment and STOP.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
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
ALLOWED_FINDING_KEYS = frozenset(
    {"severity", "category", "path", "line", "title", "evidence", "repro_input", "minimal_fix"}
)
ALLOWED_PAYLOAD_KEYS = frozenset(
    {"verdict", "summary", "blocking_findings", "advisory_notes"}
)
PR_OVERVIEW_FIELDS = (
    "number,title,url,state,isDraft,headRefName,headRefOid,baseRefName,"
    "isCrossRepository,author,labels,changedFiles,reviews"
)
CANCELLED_CONCLUSIONS = frozenset({"CANCELLED", "SKIPPED", "STALE"})


def _normalize_block_severities(raw_sevs: Sequence[str] | None) -> list[str]:
    if raw_sevs is None:
        return list(DEFAULT_BLOCK_SEVERITIES)
    if isinstance(raw_sevs, (str, bytes)) or not isinstance(raw_sevs, Sequence):
        raise ValueError("block_on_severities must be a non-empty array")
    cleaned: list[str] = []
    for item in raw_sevs:
        if not isinstance(item, str):
            raise ValueError(f"invalid severity value: {item!r}")
        s = item.strip().upper()
        if s not in KNOWN_SEVERITIES:
            raise ValueError(f"unsupported severity {item!r}; expected subset of {list(KNOWN_SEVERITIES)}")
        if s not in cleaned:
            cleaned.append(s)
    if not cleaned:
        raise ValueError("block_on_severities must be non-empty")
    return cleaned


def build_output_schema(
    blocking_categories: Sequence[str],
    *,
    block_severities: Sequence[str] | None = None,
) -> dict[str, Any]:
    cats = [str(c).strip() for c in blocking_categories if str(c).strip()]
    if not cats:
        raise ValueError("blocking_categories must be non-empty")
    sevs = _normalize_block_severities(block_severities)
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["verdict", "summary", "blocking_findings", "advisory_notes"],
        "properties": {
            "verdict": {"type": "string", "enum": ["APPROVE", "REQUEST_CHANGES"]},
            "summary": {"type": "string", "minLength": 1, "maxLength": 1200},
            "blocking_findings": {
                "type": "array",
                "maxItems": 10,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "severity",
                        "category",
                        "path",
                        "line",
                        "title",
                        "evidence",
                        "repro_input",
                        "minimal_fix",
                    ],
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
            "advisory_notes": {
                "type": "array",
                "maxItems": 8,
                "items": {"type": "string", "minLength": 1, "maxLength": 300},
            },
        },
    }


def _is_positive_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 1


def _is_file_strictly_inside(root: Path, rel_posix: str) -> bool:
    """Return True iff `rel_posix` resolves to a regular non-symlink file inside `root`."""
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
    except (OSError, ValueError):
        return False
    return True


def validate_review_payload(
    raw_data: Any,
    *,
    blocking_categories: Sequence[str],
    repo_root: Path,
    changed_files: Sequence[str],
    block_severities: Sequence[str] | None = None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Strictly validate Codex structured JSON review output with evidence gate (fail-closed)."""
    errors: list[str] = []
    if not isinstance(raw_data, dict):
        return None, [f"review output must be a JSON object, got {type(raw_data).__name__}"]

    extra_top = set(raw_data.keys()) - ALLOWED_PAYLOAD_KEYS
    missing_top = ALLOWED_PAYLOAD_KEYS - set(raw_data.keys())
    if extra_top:
        errors.append(f"unexpected top-level key(s): {sorted(extra_top)}")
    if missing_top:
        errors.append(f"missing top-level key(s): {sorted(missing_top)}")
    if errors:
        return None, errors

    verdict = raw_data.get("verdict")
    if verdict not in ("APPROVE", "REQUEST_CHANGES"):
        errors.append(f"invalid verdict {verdict!r} (expected APPROVE or REQUEST_CHANGES)")

    summary = raw_data.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        errors.append("summary must be a non-empty string")
        summary_clean = ""
    else:
        summary_clean = summary.strip()

    raw_findings = raw_data.get("blocking_findings")
    if not isinstance(raw_findings, list):
        errors.append("blocking_findings must be an array")
        raw_findings = []
    elif len(raw_findings) > 10:
        errors.append(f"blocking_findings exceeds max 10 items (got {len(raw_findings)})")

    raw_notes = raw_data.get("advisory_notes")
    notes_clean: list[str] = []
    if not isinstance(raw_notes, list):
        errors.append("advisory_notes must be an array")
    elif len(raw_notes) > 8:
        errors.append(f"advisory_notes exceeds max 8 items (got {len(raw_notes)})")
    else:
        for i, note in enumerate(raw_notes):
            if not isinstance(note, str) or not note.strip():
                errors.append(f"advisory_notes[{i}] must be a non-empty string")
            else:
                notes_clean.append(note.strip())

    allowed_cats = {str(c).strip() for c in blocking_categories if str(c).strip()}
    try:
        allowed_sevs = set(_normalize_block_severities(block_severities))
    except ValueError as exc:
        return None, [str(exc)]
    norm_changed: set[str] = set()
    for cf in changed_files:
        nc, cerr = merge_gate._normalize_repo_rel_path(cf)
        if not cerr and nc:
            norm_changed.add(nc.lower())

    line_count_cache: dict[str, int] = {}
    validated_findings: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_findings):
        prefix = f"blocking_findings[{idx}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix} must be an object")
            continue
        extra_f = set(item.keys()) - ALLOWED_FINDING_KEYS
        missing_f = ALLOWED_FINDING_KEYS - set(item.keys())
        if extra_f:
            errors.append(f"{prefix} has unexpected key(s): {sorted(extra_f)}")
        if missing_f:
            errors.append(f"{prefix} missing key(s): {sorted(missing_f)}")
        if extra_f or missing_f:
            continue

        sev = str(item.get("severity") or "").strip().upper()
        if sev not in allowed_sevs:
            errors.append(f"{prefix}.severity {item.get('severity')!r} is not in allowed blocking severities {sorted(allowed_sevs)}")

        cat = str(item.get("category") or "").strip()
        if cat not in allowed_cats:
            errors.append(f"{prefix}.category {cat!r} is not in policy blocking_categories")

        norm_path, perr = merge_gate._normalize_repo_rel_path(item.get("path"))
        in_diff = False
        exists_in_repo = False
        if perr:
            errors.append(f"{prefix}.path invalid: {perr}")
        else:
            in_diff = norm_path.lower() in norm_changed
            exists_in_repo = _is_file_strictly_inside(repo_root, norm_path)
            if not in_diff and not exists_in_repo:
                errors.append(f"{prefix}.path {norm_path!r} does not exist in PR snapshot or changed files")

        line_no = item.get("line")
        line_ok = _is_positive_int(line_no)
        if not line_ok:
            errors.append(f"{prefix}.line must be a positive integer (got {line_no!r})")
        elif not perr and exists_in_repo:
            if norm_path not in line_count_cache:
                try:
                    raw_bytes = (repo_root / Path(*norm_path.split("/"))).read_bytes()
                    line_count_cache[norm_path] = max(1, len(raw_bytes.splitlines()))
                except OSError:
                    line_count_cache[norm_path] = 0
            max_line = line_count_cache[norm_path]
            if max_line > 0 and int(line_no) > max_line:
                line_ok = False
                errors.append(f"{prefix}.line {line_no} exceeds line count ({max_line}) of {norm_path!r}")

        str_fields: dict[str, str] = {}
        for fld in ("title", "evidence", "repro_input", "minimal_fix"):
            val = item.get(fld)
            if not isinstance(val, str) or not val.strip():
                errors.append(f"{prefix}.{fld} must be a non-empty string")
            else:
                str_fields[fld] = val.strip()

        if len(str_fields) == 4 and not perr and line_ok and cat in allowed_cats and sev in allowed_sevs:
            validated_findings.append(
                {
                    "severity": sev,
                    "category": cat,
                    "path": norm_path,
                    "line": int(line_no),
                    "in_diff": in_diff,
                    **str_fields,
                }
            )

    if verdict == "APPROVE" and len(raw_findings) > 0:
        errors.append("contradictory output: verdict=APPROVE requires blocking_findings=[]")
    if verdict == "REQUEST_CHANGES" and len(validated_findings) == 0 and len(raw_findings) == 0:
        errors.append("ungrounded output: verdict=REQUEST_CHANGES requires at least 1 blocking finding")

    if errors:
        return None, errors

    return (
        {
            "verdict": verdict,
            "summary": summary_clean,
            "blocking_findings": validated_findings,
            "advisory_notes": notes_clean,
        },
        [],
    )


def build_review_prompt(
    pr_meta: dict[str, Any],
    diff_stat: str,
    changed_files: Sequence[str],
    diff_text: str,
    policy: dict[str, Any],
    *,
    truncated: bool = False,
    prior_review: dict[str, str] | None = None,
    incremental_diff: str = "",
    incremental_truncated: bool = False,
    incremental_available: bool = True,
) -> str:
    rev = policy.get("review") or {}
    blocking = rev.get("blocking_categories") or []
    non_blocking = rev.get("non_blocking_categories") or []
    out_of_scope = rev.get("out_of_scope_skills") or []
    layers = policy.get("layers") or []
    block_sevs = _normalize_block_severities(rev.get("block_on_severities"))
    require_realistic = bool(rev.get("require_realistic_trigger", True))

    pr_num = pr_meta.get("number")
    title = str(pr_meta.get("title") or "").strip()
    head_sha = str(pr_meta.get("headRefOid") or "").strip()
    base_ref = str(pr_meta.get("baseRefName") or "main").strip()
    file_lines = "\n".join(f"- `{p}`" for p in changed_files) if changed_files else "(none)"
    trunc_note = (
        "\nNOTE: Inline unified diff was truncated for size. Use read-only inspection in the "
        "current working directory (the exact PR head snapshot) to inspect any remaining changed files "
        "and callers before concluding.\n"
        if truncated
        else ""
    )
    realistic_rule = (
        "   - **REALISTIC TRIGGER BAR**: Block ONLY when realistic repository inputs, production data, or default CLI "
        "invocations trigger the failure. Do NOT reject for synthetic/contrived corner cases (e.g. dead/disabled code "
        "branches, deliberately crafted adversarial inputs outside the trust boundary, or manual file edits performed "
        "mid-transaction) — classify those as `P2`, put them in `advisory_notes`, and return `APPROVE`.\n"
        if require_realistic
        else ""
    )
    block_sevs_label = "/".join(block_sevs)
    non_block_sevs = [s for s in KNOWN_SEVERITIES if s not in block_sevs]
    non_block_sev_note = (
        f" (`{'/'.join(non_block_sevs)}` MUST NEVER block — record only in `advisory_notes` and return `APPROVE`)"
        if non_block_sevs
        else ""
    )
    rereview_section = ""
    if prior_review:
        prior_sha = str(prior_review.get("commit_oid") or "")[:12] or "unknown"
        prior_body = str(prior_review.get("body") or "").strip()
        if incremental_available:
            inc_note = " *(truncated)*" if incremental_truncated else ""
            if incremental_diff:
                inc_block = (
                    f"\n### Incremental Diff (`{prior_sha}..{head_sha[:12]}`){inc_note}\n"
                    f"```diff\n{incremental_diff}\n```\n"
                )
            else:
                inc_block = f"\n### Incremental Diff (`{prior_sha}..{head_sha[:12]}`)\n*(empty diff)*\n"
            rereview_section = (
                "\n## Re-Review Mode (Strict Anti-Churn)\n"
                f"You previously returned `CHANGES_REQUESTED` on earlier commit `{prior_sha}` of this PR.\n"
                "- Focus **strictly** on: (a) verifying whether the prior blocking findings below are closed, and "
                f"(b) checking the incremental changes since that commit for newly introduced `{block_sevs_label}` regressions.\n"
                "- **DO NOT** reopen unchanged code from the first round to hunt for brand-new synthetic corner cases. "
                "If all prior blocking findings are resolved and the new commit introduces no real regression, return `APPROVE` "
                "(record any optional observations in `advisory_notes`).\n\n"
                f"### Prior `CHANGES_REQUESTED` Review (`{prior_sha}`)\n"
                f"```markdown\n{prior_body}\n```\n"
                f"{inc_block}\n"
            )
        else:
            rereview_section = (
                "\n## Re-Review Context (Full Diff Fallback)\n"
                f"You previously returned `CHANGES_REQUESTED` on earlier commit `{prior_sha}`, "
                "but the incremental diff since that commit is unavailable (e.g. rebase/force-push or unreachable object).\n"
                "- Perform a **full PR review** against the Unified Diff below, verify whether every prior blocking finding "
                f"is resolved, and apply the `{block_sevs_label}` blocking bar{non_block_sev_note}.\n\n"
                f"### Prior `CHANGES_REQUESTED` Review (`{prior_sha}`)\n"
                f"```markdown\n{prior_body}\n```\n\n"
            )

    reviewer_login = str((policy.get("review") or {}).get("bot_login") or DEFAULT_REVIEWER_BOT).strip()
    repo_slug = str(policy.get("repository") or "owner/repo").strip()
    extra_policy_lines = []
    if layers:
        extra_policy_lines.append(f"- Architecture layer isolation: {', '.join(str(x) for x in layers)}\n")
    if policy.get("enforce_offline_stdlib_whitelist") or policy.get("enforce_32bit_offline_whitelist"):
        extra_policy_lines.append("- Enforce offline Python stdlib whitelist where configured.\n")
    if out_of_scope:
        extra_policy_lines.append(f"- Out-of-scope paths/skills (DO NOT apply to repo PRs): {', '.join(str(x) for x in out_of_scope)}\n")
    extra_policy_block = "".join(extra_policy_lines)

    return (
        f"You are `{reviewer_login}`, the independent READ-ONLY PR reviewer for `{repo_slug}`.\n"
        "You MUST NOT modify, create, or delete any file in the working directory.\n\n"
        "## Review Policy (Trusted `main` SSOT)\n"
        f"{extra_policy_block}"
        f"- Allowed BLOCKING severities ONLY: {', '.join(block_sevs)}{non_block_sev_note} "
        "(`P0` = guaranteed crash/data loss/security redline/CI break; `P1` = realistic non-fatal bug; "
        "`P2` = contrived/rare corner cases)\n"
        f"- Allowed BLOCKING categories ONLY: {', '.join(str(x) for x in blocking)}\n"
        f"- NON-BLOCKING allowlist (NEVER reject for these; put only in `advisory_notes` if worth mentioning): "
        f"{', '.join(str(x) for x in non_blocking)}\n\n"
        "## Evidence Gate & Anti-Bloat Rules (Strict)\n"
        f"1. Return `APPROVE` with `blocking_findings: []` if there are no verified {'/'.join(block_sevs)} bugs in the blocking categories.\n"
        "2. Return `REQUEST_CHANGES` ONLY when every item in `blocking_findings` includes:\n"
        f"   - `severity` in `{block_sevs}`;\n"
        "   - exact repository-relative POSIX `path` and positive `line` number verified in the snapshot;\n"
        "   - concrete `evidence` citing the actual code path/branch;\n"
        "   - concrete `repro_input` demonstrating how realistic input triggers the failure;\n"
        "   - minimal KISS `minimal_fix` scoped strictly to the root cause.\n"
        f"{realistic_rule}"
        "3. ANTI-BLOAT: Do NOT ask for speculative abstractions, extra regex stacks, hypothetical single-owner TOCTOU guards, "
        "or out-of-scope refactoring. If the PR introduces redundant duplication or unnecessary bloat without a real bug, "
        "mention it concisely in `advisory_notes` only.\n"
        "4. Check cross-file consistency (code vs policy vs tests vs docs) and Windows PowerShell 5.1 / path compatibility.\n"
        "5. Output MUST conform strictly to the provided JSON Schema.\n"
        "6. LANGUAGE (REQUIRED): Write ALL human-readable JSON text fields (`summary`, each finding's "
        "`title`, `evidence`, `repro_input`, `minimal_fix`, and every entry in `advisory_notes`) in "
        "concise Simplified Chinese (简体中文). Keep enum values (`APPROVE`/`REQUEST_CHANGES`, `P0`, "
        "`category`), file paths, symbol names, CLI flags, and code snippets verbatim.\n"
        f"{rereview_section}\n"
        f"## PR Context\n"
        f"- PR: #{pr_num}\n"
        f"- Title: {title}\n"
        f"- Base: `{base_ref}`\n"
        f"- Head SHA: `{head_sha}`\n\n"
        f"### Changed Files ({len(changed_files)})\n"
        f"{file_lines}\n\n"
        f"### Diff Stat\n"
        f"```text\n{diff_stat.strip()}\n```\n"
        f"{trunc_note}\n"
        f"### Unified Diff\n"
        f"```diff\n{diff_text}\n```\n"
    )


def render_review_markdown(
    validated: dict[str, Any],
    *,
    head_sha: str,
    model: str,
    effort: str,
    is_rereview: bool = False,
    bot_login: str = DEFAULT_REVIEWER_BOT,
) -> str:
    verdict = validated["verdict"]
    verdict_zh = "批准通过" if verdict == "APPROVE" else "请求修改"
    short_sha = head_sha[:12] if head_sha else "unknown"
    mode_label = "只读增量复审" if is_rereview else "只读证据门禁审阅"
    header = (
        f"### 自动只读审阅：{verdict_zh} · `{verdict}` (`{short_sha}`)"
    )
    reviewer_disp = (bot_login or DEFAULT_REVIEWER_BOT).strip()
    lines = [
        header,
        "",
        f"> 审阅者：`{reviewer_disp}` | 模型：`{model}` | 推理档位：`{effort}` | 模式：{mode_label}",
        "",
        validated["summary"],
    ]

    findings = validated["blocking_findings"]
    if findings:
        lines.extend(["", "#### 阻塞项（Blocking Findings）"])
        for idx, f in enumerate(findings, start=1):
            scope_tag = "" if f.get("in_diff", True) else " *（diff 外受影响调用方）*"
            sev = f.get("severity") or "P1"
            lines.extend(
                [
                    f"{idx}. **[{sev}][{f['category']}] {f['title']}** — `{f['path']}:{f['line']}`{scope_tag}",
                    f"   - **依据**：{f['evidence']}",
                    f"   - **复现输入**：{f['repro_input']}",
                    f"   - **最小修复**：{f['minimal_fix']}",
                ]
            )

    notes = validated["advisory_notes"]
    if notes:
        lines.extend(["", "#### 非阻塞建议（Advisory Notes）"])
        for note in notes:
            lines.append(f"- {note}")

    return "\n".join(lines).strip() + "\n"


def _reviewer_logins(bot_login: str) -> frozenset[str]:
    return merge_gate.reviewer_logins_for(bot_login or DEFAULT_REVIEWER_BOT)


def find_existing_bot_review(
    reviews: Any,
    head_oid: str,
    bot_login: str = DEFAULT_REVIEWER_BOT,
) -> str | None:
    """Return latest decisive review state (`APPROVED` | `CHANGES_REQUESTED`) for exact `head_oid`, or None."""
    if not head_oid or not isinstance(reviews, list):
        return None
    allowed = _reviewer_logins(bot_login)
    decisive: list[tuple[str, int, str]] = []
    for idx, rev in enumerate(reviews):
        if not isinstance(rev, dict):
            continue
        author = rev.get("author") or {}
        login = str(author.get("login") or "").strip().lower()
        if login not in allowed:
            continue
        commit = rev.get("commit") or {}
        oid = str(commit.get("oid") or "").strip()
        if oid != head_oid:
            continue
        state = str(rev.get("state") or "").strip().upper()
        if state in ("APPROVED", "CHANGES_REQUESTED"):
            decisive.append((str(rev.get("submittedAt") or ""), idx, state))
    if not decisive:
        return None
    decisive.sort(key=lambda entry: (entry[0], entry[1]))
    return decisive[-1][2]


def find_latest_prior_changes_requested(
    reviews: Any,
    current_head_oid: str,
    bot_login: str = DEFAULT_REVIEWER_BOT,
) -> dict[str, str] | None:
    """Return latest decisive prior review iff its state is `CHANGES_REQUESTED` on an earlier commit."""
    if not isinstance(reviews, list):
        return None
    allowed = _reviewer_logins(bot_login)
    prior: list[tuple[str, int, str, str, str]] = []
    for idx, rev in enumerate(reviews):
        if not isinstance(rev, dict):
            continue
        author = rev.get("author") or {}
        login = str(author.get("login") or "").strip().lower()
        if login not in allowed:
            continue
        commit = rev.get("commit") or {}
        oid = str(commit.get("oid") or "").strip()
        if not oid or oid == current_head_oid:
            continue
        state = str(rev.get("state") or "").strip().upper()
        if state in ("APPROVED", "CHANGES_REQUESTED"):
            ts = str(rev.get("submittedAt") or "")
            body = str(rev.get("body") or "").strip()
            prior.append((ts, idx, state, oid, body))
    if not prior:
        return None
    prior.sort(key=lambda entry: (entry[0], entry[1]))
    ts, _idx, state, oid, body = prior[-1]
    if state != "CHANGES_REQUESTED":
        return None
    return {"commit_oid": oid, "submitted_at": ts, "body": body}


def _truncate_utf8_lines(raw: bytes, max_bytes: int, label: str) -> tuple[str, bool]:
    """Truncate raw UTF-8 diff bytes cleanly at a newline boundary to avoid mid-character/mid-line cuts."""
    cap = max(1024, int(max_bytes))
    if len(raw) <= cap:
        return raw.decode("utf-8", errors="replace"), False
    cut = raw.rfind(b"\n", 0, cap)
    sliced = raw[: cut + 1] if cut >= cap // 2 else raw[:cap]
    text = sliced.decode("utf-8", errors="replace")
    text += f"\n... [{label} truncated at {len(sliced)} bytes of {len(raw)} total bytes] ..."
    return text, True


def compute_incremental_diff(
    repo_root: Path,
    prior_sha: str,
    head_sha: str,
    *,
    max_bytes: int = 30000,
) -> tuple[str, bool, bool]:
    """Return `(diff_text, truncated, available)` for `prior_sha..head_sha`; fails soft on unreachable SHA."""
    if not (SHA_40_RE.match(prior_sha) and SHA_40_RE.match(head_sha)) or prior_sha == head_sha:
        return "", False, False
    try:
        has_prior = subprocess.run(
            ["git", "-C", str(repo_root), "cat-file", "-e", f"{prior_sha}^{{commit}}"],
            capture_output=True,
            timeout=15,
            check=False,
        )
        if has_prior.returncode != 0:
            fetch = subprocess.run(
                ["git", "-C", str(repo_root), "fetch", "--no-tags", "origin", prior_sha],
                capture_output=True,
                timeout=60,
                check=False,
            )
            if fetch.returncode != 0:
                return "", False, False
        diff_proc = subprocess.run(
            ["git", "-c", "core.quotepath=false", "-C", str(repo_root), "diff", "--no-renames", "--unified=3", f"{prior_sha}..{head_sha}"],
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return "", False, False
    if diff_proc.returncode != 0:
        return "", False, False
    text, truncated = _truncate_utf8_lines(diff_proc.stdout, max_bytes, "incremental diff")
    return text, truncated, True


def comment_marker(pr_number: int, head_sha: str, status: str) -> str:
    safe_status = re.sub(r"[^a-zA-Z0-9._-]", "_", status.strip() or "unknown")
    return f"<!-- pr-autopilot:pr={pr_number}:sha={head_sha}:status={safe_status} -->"


def format_escalation_comment(
    pr_number: int,
    head_sha: str,
    status: str,
    blockers: Sequence[str],
    *,
    run_url: str = "",
    dry_run: bool = False,
    mention_login: str = "",
) -> str:
    marker = comment_marker(pr_number, head_sha, status)
    short_sha = head_sha[:12] if head_sha else "unknown"
    mention_prefix = ""
    clean_mention = mention_login.strip().lstrip("@")
    if not dry_run and clean_mention:
        mention_prefix = f"@{clean_mention} "
    if dry_run:
        heading = f"### PR Autopilot 演练就绪：`dry-run-ready` (`{short_sha}`)"
        intro = "全部 CI 检查、精确 SHA 的审阅 Bot 批准与自动合入护栏均已通过；因当前为 `dry_run` 模式，未执行合入。"
    else:
        heading = f"### PR Autopilot 已暂停：`{status}` (`{short_sha}`)"
        intro = f"{mention_prefix}无人值守 PR 闭环已按保守策略停止（fail-closed），需人工确认："
    lines = [marker, heading, "", intro]
    if blockers:
        lines.append("")
        for b in blockers:
            lines.append(f"- {b}")
    if run_url:
        lines.extend(["", f"- 运行日志：{run_url}"])
    if not dry_run:
        lines.extend(
            [
                "",
                "处理完成后请推送新提交（或经人工复核后手动合入）。"
                "如需长期暂停本 PR 的自动合入，请添加 `hold` / `do-not-merge` 标签。",
            ]
        )
    return "\n".join(lines).strip() + "\n"


def _invoke_autofix_safe(**kwargs: Any) -> tuple[str, dict[str, Any]]:
    """兜底捕获 auto-fix 过程中的超时或 OS 异常，确保始终走 escalate_needs_human 通知。"""
    try:
        return _pr_autofix.attempt_bounded_autofix(**kwargs)
    except subprocess.TimeoutExpired as exc:
        return "escalate", {
            "reason": "autofix-error",
            "blockers": [f"auto-fix subprocess timed out after {exc.timeout}s"],
        }
    except OSError as exc:
        return "escalate", {
            "reason": "autofix-error",
            "blockers": [f"auto-fix OS error: {exc}"],
        }


def _default_run(
    cmd: Sequence[str],
    *,
    cwd: Path | None = None,
    input_text: str | None = None,
    timeout: int = 60,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        cwd=str(cwd) if cwd is not None else None,
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


_AGY_EFFORT_SUFFIXES = ("low", "medium", "high", "xhigh", "max")
SUPPORTED_REVIEW_ENGINES = ("codex", "agy")


def find_agy_executable(explicit: str = "") -> str:
    """Locate Antigravity CLI (`agy`), expanding unexpanded Windows `%VAR%` PATH entries."""
    for raw in (explicit, os.environ.get("AUTOPILOT_AGY_BIN", "").strip()):
        if raw:
            p = Path(os.path.expandvars(raw)).expanduser()
            return str(p) if p.is_file() else ""
    found = shutil.which("agy")
    if found:
        return found
    names = ("agy.exe", "agy.cmd", "agy.CMD") if os.name == "nt" else ("agy",)
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        expanded = os.path.expandvars(entry.strip().strip('"'))
        if not expanded:
            continue
        base = Path(expanded)
        for name in names:
            cand = base / name
            if cand.is_file():
                return str(cand)
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            for rel in (
                ("agy", "bin", "agy.exe"),
                ("agy", "bin", "agy.cmd"),
                ("Programs", "Antigravity", "bin", "agy.exe"),
            ):
                cand = Path(local_app).joinpath(*rel)
                if cand.is_file():
                    return str(cand)
    else:
        cand = Path.home() / ".local" / "bin" / "agy"
        if cand.is_file():
            return str(cand)
    return ""


def find_codex_executable(explicit: str = "") -> str:
    if explicit:
        p = Path(explicit).expanduser()
        return str(p) if p.is_file() else ""
    found = shutil.which("codex")
    if found:
        return found
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            for name in ("codex.CMD", "codex.cmd", "codex.exe"):
                cand = Path(appdata) / "npm" / name
                if cand.is_file():
                    return str(cand)
    return ""


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    stack: list[tuple[str, str]] = [(str(root), "")]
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


def extract_git_archive_safe(
    repo_root: Path,
    head_sha: str,
    dest_dir: Path,
    *,
    pr_number: int | None = None,
    skip_fetch: bool = False,
) -> tuple[bool, str]:
    """Fetch `head_sha` if missing locally and safely extract `git archive` without symlinks/traversal."""
    if not SHA_40_RE.match(head_sha):
        return False, f"invalid head SHA: {head_sha!r}"
    if not skip_fetch:
        try:
            has_local = subprocess.run(
                ["git", "-C", str(repo_root), "cat-file", "-e", f"{head_sha}^{{commit}}"],
                capture_output=True,
                timeout=15,
                check=False,
            )
            if has_local.returncode != 0:
                fetch = subprocess.run(
                    ["git", "-C", str(repo_root), "fetch", "--no-tags", "origin", head_sha],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=120,
                    check=False,
                )
                if fetch.returncode != 0 and pr_number:
                    fetch = subprocess.run(
                        ["git", "-C", str(repo_root), "fetch", "--no-tags", "origin", f"refs/pull/{pr_number}/head"],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=120,
                        check=False,
                    )
                if fetch.returncode != 0:
                    return False, f"git fetch {head_sha[:12]} failed: {(fetch.stderr or fetch.stdout).strip()}"
        except subprocess.TimeoutExpired as exc:
            return False, f"git fetch {head_sha[:12]} timed out after {exc.timeout}s"
        except OSError as exc:
            return False, f"git fetch {head_sha[:12]} failed to launch: {exc}"

    dest_dir.mkdir(parents=True, exist_ok=True)
    resolved_dest = dest_dir.resolve(strict=True)
    with tempfile.NamedTemporaryFile(
        prefix="pr-autopilot-arch-",
        suffix=".tar",
        dir=str(resolved_dest.parent),
        delete=False,
    ) as tf:
        tar_path = Path(tf.name)
    try:
        try:
            arch = subprocess.run(
                ["git", "-C", str(repo_root), "archive", "--format=tar", f"--output={tar_path}", head_sha],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            return False, f"git archive {head_sha[:12]} timed out after {exc.timeout}s"
        except OSError as exc:
            return False, f"git archive {head_sha[:12]} failed to launch: {exc}"
        if arch.returncode != 0:
            return False, f"git archive {head_sha[:12]} failed: {(arch.stderr or arch.stdout).strip()}"

        with tarfile.open(tar_path, "r:") as archive:
            for member in archive.getmembers():
                # Skip pax headers, symlinks, hardlinks, FIFOs, devices
                if member.pax_headers and member.name == "pax_global_header":
                    continue
                if member.issym() or member.islnk():
                    continue
                if not (member.isreg() or member.isdir()):
                    continue
                norm_name, perr = merge_gate._normalize_repo_rel_path(member.name)
                if perr:
                    return False, f"unsafe archive member {member.name!r}: {perr}"
                target = resolved_dest / Path(*norm_name.split("/"))
                try:
                    target.resolve().relative_to(resolved_dest)
                except ValueError:
                    return False, f"archive member escapes destination: {member.name!r}"
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    src_f = archive.extractfile(member)
                    if src_f is None:
                        continue
                    with src_f, open(target, "wb") as out_f:
                        shutil.copyfileobj(src_f, out_f)
    finally:
        try:
            tar_path.unlink(missing_ok=True)
        except OSError:
            pass
    return True, ""


def compute_pr_diff_bundle(
    repo_root: Path,
    base_ref: str,
    head_sha: str,
    *,
    max_inline_bytes: int = DEFAULT_MAX_INLINE_DIFF_BYTES,
) -> tuple[str, list[str], str, bool, str]:
    """Return `(diff_stat, changed_files, diff_text, truncated, error)` using trusted git checkout."""
    try:
        merge_base = ""
        last_err = ""
        for cand in (f"origin/{base_ref}", base_ref):
            mb = subprocess.run(
                ["git", "-C", str(repo_root), "merge-base", cand, head_sha],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
            if mb.returncode == 0 and mb.stdout.strip():
                merge_base = mb.stdout.strip().splitlines()[0].strip()
                break
            last_err = (mb.stderr or mb.stdout).strip()
        if not merge_base:
            return "", [], "", False, f"git merge-base failed for {base_ref}..{head_sha[:12]}: {last_err}"

        rev_range = f"{merge_base}..{head_sha}"
        names_proc = subprocess.run(
            ["git", "-C", str(repo_root), "diff", "--no-renames", "--name-only", "-z", rev_range],
            capture_output=True,
            timeout=30,
            check=False,
        )
        if names_proc.returncode != 0:
            return "", [], "", False, f"git diff --name-only failed: {names_proc.stderr.decode('utf-8', errors='replace').strip()}"
        changed_files = sorted(
            {
                raw.decode("utf-8", errors="replace").strip().replace("\\", "/")
                for raw in names_proc.stdout.split(b"\x00")
                if raw
            }
            - {""}
        )

        stat_proc = subprocess.run(
            ["git", "-c", "core.quotepath=false", "-C", str(repo_root), "diff", "--no-renames", "--stat", rev_range],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        diff_stat = stat_proc.stdout if stat_proc.returncode == 0 else ""

        diff_proc = subprocess.run(
            ["git", "-c", "core.quotepath=false", "-C", str(repo_root), "diff", "--no-renames", "--unified=3", rev_range],
            capture_output=True,
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return "", [], "", False, f"git diff timed out after {exc.timeout}s"
    except OSError as exc:
        return "", [], "", False, f"git diff failed to launch: {exc}"
    if diff_proc.returncode != 0:
        return "", [], "", False, f"git diff failed: {diff_proc.stderr.decode('utf-8', errors='replace').strip()}"
    diff_text, truncated = _truncate_utf8_lines(diff_proc.stdout, max_inline_bytes, "diff")
    return diff_stat, changed_files, diff_text, truncated, ""


def run_codex_exec(
    codex_bin: str,
    prompt: str,
    *,
    snapshot_dir: Path,
    schema: dict[str, Any],
    model: str,
    effort: str,
    timeout_sec: int = DEFAULT_REVIEW_TIMEOUT_SEC,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run,
) -> tuple[dict[str, Any] | None, str]:
    """Execute `codex exec` strictly in read-only ephemeral mode and enforce zero snapshot mutations."""
    before_snap = _snapshot_tree(snapshot_dir)
    with tempfile.TemporaryDirectory(prefix="autopilot-codex-rev-") as td:
        tmp = Path(td)
        schema_path = tmp / "review-schema.json"
        out_path = tmp / "review-output.json"
        schema_path.write_text(json.dumps(schema, indent=2), encoding="utf-8")

        cmd = [
            codex_bin,
            "exec",
            "-m",
            model,
            "-c",
            f"model_reasoning_effort={effort}",
            "-c",
            "approval_policy=never",
            "-s",
            "read-only",
            "--ephemeral",
            "--skip-git-repo-check",
            "--color",
            "never",
            "--output-schema",
            str(schema_path),
            "-o",
            str(out_path),
            "-C",
            str(snapshot_dir),
            "-",
        ]
        try:
            proc = runner(cmd, cwd=snapshot_dir, input_text=prompt, timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            return None, f"codex exec timed out after {timeout_sec}s"
        except (FileNotFoundError, OSError) as exc:
            return None, f"failed to launch codex exec: {exc}"

        after_snap = _snapshot_tree(snapshot_dir)
        if before_snap != after_snap:
            return None, "read-only integrity violation: PR snapshot changed during codex exec"

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[-400:]
            return None, f"codex exec failed (rc={proc.returncode}): {detail}"

        if not out_path.is_file():
            return None, "codex exec finished without writing --output-last-message file"

        raw_text = out_path.read_text(encoding="utf-8", errors="replace").strip()
        if not raw_text:
            return None, "codex exec wrote empty review output"
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            return None, f"codex exec returned non-JSON review output: {exc}"
        if not isinstance(parsed, dict):
            return None, f"codex exec returned non-object JSON: {type(parsed).__name__}"
        return parsed, ""


def _extract_agy_json_envelope(raw_text: str) -> tuple[dict[str, Any] | None, str]:
    """Parse `agy --output-format json` stdout and extract its validated `structured_output` dict."""
    text = raw_text.strip()
    if not text:
        return None, "agy print produced empty stdout"
    outer: Any = None
    try:
        outer = json.loads(text)
    except json.JSONDecodeError:
        for line in reversed(text.splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    cand = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if isinstance(cand, dict) and ("structured_output" in cand or "status" in cand):
                    outer = cand
                    break
    if not isinstance(outer, dict):
        return None, "agy print returned non-JSON review output"
    status = str(outer.get("status") or "").strip().upper()
    if status and status != "SUCCESS":
        err_msg = str(outer.get("error") or outer.get("message") or "").strip()[:300]
        return None, f"agy print finished with status={status}" + (f": {err_msg}" if err_msg else "")
    structured = outer.get("structured_output")
    if isinstance(structured, dict):
        return structured, ""
    resp = outer.get("response")
    if isinstance(resp, str) and resp.strip():
        cand_resp = resp.strip()
        if cand_resp.startswith("```"):
            cand_resp = re.sub(r"^```[a-zA-Z0-9_-]*\s*\n?", "", cand_resp)
            cand_resp = re.sub(r"\n?```\s*$", "", cand_resp).strip()
        try:
            parsed_resp = json.loads(cand_resp)
            if isinstance(parsed_resp, dict):
                return parsed_resp, ""
        except json.JSONDecodeError:
            pass
    turns = outer.get("num_turns")
    dur = outer.get("duration_seconds")
    diag = f"status={status or 'EMPTY'}, turns={turns}, duration={dur}"
    return None, f"agy print response missing dict `structured_output` ({diag})"


def run_agy_exec(
    agy_bin: str,
    prompt: str,
    *,
    snapshot_dir: Path,
    schema: dict[str, Any],
    model: str,
    effort: str,
    timeout_sec: int = DEFAULT_REVIEW_TIMEOUT_SEC,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run,
) -> tuple[dict[str, Any] | None, str]:
    """Execute `agy --print` in read-only `--mode plan --sandbox` and enforce zero snapshot mutations."""
    before_snap = _snapshot_tree(snapshot_dir)
    with tempfile.TemporaryDirectory(prefix="autopilot-agy-rev-") as td:
        tmp = Path(td)
        schema_path = tmp / "review-schema.json"
        prompt_path = tmp / "review-prompt.md"
        schema_path.write_text(json.dumps(schema, indent=2), encoding="utf-8")
        prompt_path.write_text(prompt, encoding="utf-8")

        cmd = [
            agy_bin,
            "--model",
            model,
            "--mode",
            "plan",
            "--sandbox",
            "--add-dir",
            str(tmp),
            "--output-format",
            "json",
            "--json-schema",
            str(schema_path),
            "--print-timeout",
            f"{max(30, int(timeout_sec))}s",
        ]
        eff_low = effort.strip().lower()
        model_low = model.strip().lower()
        if eff_low in _AGY_EFFORT_SUFFIXES and not any(
            model_low.endswith(f"-{s}") for s in _AGY_EFFORT_SUFFIXES
        ):
            cmd.extend(["--effort", eff_low])
        budget_sec = max(60, int(timeout_sec) - 90)
        cmd.append(
            f"--print=Read and follow the complete PR review instructions in {prompt_path}. "
            "Strict read-only mode: do not modify, create, or delete any files, and avoid shell commands blocked by sandbox. "
            f"Budget: focus only on high-risk changed files (at most ~25 targeted file reads / <= 10 turns) and emit your final JSON verdict well within {budget_sec}s so --print-timeout is never reached."
        )

        try:
            proc = runner(cmd, cwd=snapshot_dir, input_text="", timeout=max(30, int(timeout_sec)) + 30)
        except subprocess.TimeoutExpired:
            return None, f"agy print timed out after {timeout_sec}s"
        except (FileNotFoundError, OSError) as exc:
            return None, f"failed to launch agy print: {exc}"

        after_snap = _snapshot_tree(snapshot_dir)
        if before_snap != after_snap:
            return None, "read-only integrity violation: PR snapshot changed during agy print"

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[-400:]
            return None, f"agy print failed (rc={proc.returncode}): {detail}"

        return _extract_agy_json_envelope(proc.stdout or "")


def submit_bot_review(
    pr_number: int,
    head_sha: str,
    verdict: str,
    body_markdown: str,
    *,
    role: str = "reviewer",
    gh_bot_path: Path = DEFAULT_GH_BOT_PATH,
    python_exe: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run,
) -> tuple[bool, bool, str]:
    """Submit SHA-pinned review via `scripts/gh_bot.py`. Returns `(ok, superseded, error)`."""
    if verdict == "APPROVE":
        flag = "--approve"
    elif verdict == "REQUEST_CHANGES":
        flag = "--request-changes"
    else:
        return False, False, f"unsupported review verdict: {verdict!r}"

    py = python_exe or sys.executable
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="\n",
        prefix="autopilot-rev-body-",
        suffix=".md",
        delete=False,
    ) as bf:
        bf.write(body_markdown)
        body_path = Path(bf.name)
    try:
        cmd = [
            py,
            "-X",
            "utf8",
            "-B",
            str(gh_bot_path),
            "pr-review",
            "--as",
            role,
            "--pr",
            str(pr_number),
            flag,
            "--commit-id",
            head_sha,
            "--body-file",
            str(body_path),
        ]
        proc = runner(cmd, timeout=60)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            if "head sha mismatch" in err.lower():
                return False, True, err
            return False, False, f"gh_bot.py pr-review failed (rc={proc.returncode}): {err}"
        return True, False, ""
    finally:
        try:
            body_path.unlink(missing_ok=True)
        except OSError:
            pass


def fetch_pr_overview(
    repo: str,
    pr_number: int,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run,
) -> tuple[dict[str, Any] | None, str]:
    proc = runner(
        ["gh", "pr", "view", str(pr_number), "-R", repo, "--json", PR_OVERVIEW_FIELDS],
        timeout=30,
    )
    if proc.returncode != 0:
        return None, f"gh pr view failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON from gh pr view: {exc}"
    if not isinstance(data, dict):
        return None, "unexpected non-object JSON from gh pr view"
    return data, ""


def resolve_pr_number_from_event(
    repo: str,
    event_data: dict[str, Any],
    *,
    default_branch: str = "main",
    runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run,
) -> tuple[int | None, str, str, str]:
    """Return `(pr_number, head_sha, conclusion, run_url)` from a `workflow_run` payload."""
    wf = event_data.get("workflow_run")
    if not isinstance(wf, dict):
        return None, "", "", ""
    head_sha = str(wf.get("head_sha") or "").strip()
    conclusion = str(wf.get("conclusion") or "").strip().upper()
    run_url = str(wf.get("html_url") or "").strip()
    head_branch = str(wf.get("head_branch") or "").strip()

    prs = wf.get("pull_requests")
    if isinstance(prs, list):
        for pr_entry in prs:
            if not isinstance(pr_entry, dict):
                continue
            num = pr_entry.get("number")
            base_ref = str(((pr_entry.get("base") or {}).get("ref")) or "").strip()
            if _is_positive_int(num) and (not base_ref or base_ref == default_branch):
                return int(num), head_sha, conclusion, run_url

    if head_branch:
        proc = runner(
            [
                "gh",
                "pr",
                "list",
                "-R",
                repo,
                "--state",
                "open",
                "--base",
                default_branch,
                "--head",
                head_branch,
                "--json",
                "number,headRefOid,isCrossRepository",
            ],
            timeout=30,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            try:
                listed = json.loads(proc.stdout)
            except json.JSONDecodeError:
                listed = []
            if isinstance(listed, list):
                for item in listed:
                    if not isinstance(item, dict):
                        continue
                    if head_sha and str(item.get("headRefOid") or "").strip() == head_sha:
                        num = item.get("number")
                        if _is_positive_int(num):
                            return int(num), head_sha, conclusion, run_url
                if len(listed) == 1 and isinstance(listed[0], dict) and _is_positive_int(listed[0].get("number")):
                    return int(listed[0]["number"]), head_sha, conclusion, run_url

    return None, head_sha, conclusion, run_url


def _has_existing_comment_marker(
    repo: str,
    pr_number: int,
    marker: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run,
) -> bool:
    proc = runner(
        ["gh", "api", "--paginate", f"repos/{repo}/issues/{pr_number}/comments?per_page=100"],
        timeout=30,
    )
    if proc.returncode != 0:
        return False
    items, err = merge_gate._parse_paginated_json_arrays(proc.stdout)
    if err or items is None:
        return False
    return any(marker in str(c.get("body") or "") for c in items)


def post_idempotent_comment(
    repo: str,
    pr_number: int,
    head_sha: str,
    status: str,
    body: str,
    *,
    bot_role: str = "",
    gh_bot_path: Path = DEFAULT_GH_BOT_PATH,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run,
) -> bool:
    """Post a PR issue comment unless exact marker already exists.

    When `bot_role` is supplied, posts via `scripts/gh_bot.py pr-comment --as <role>`
    so GitHub treats the comment as bot-authored (triggering owner push/email alerts
    instead of being silently suppressed as a self-comment), falling back to `gh pr comment`.
    """
    marker = comment_marker(pr_number, head_sha, status)
    if _has_existing_comment_marker(repo, pr_number, marker, runner=runner):
        return False
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="\n",
        prefix="pr-autopilot-note-",
        suffix=".md",
        delete=False,
    ) as cf:
        cf.write(body)
        cpath = Path(cf.name)
    try:
        role_clean = bot_role.strip()
        if role_clean:
            bot_proc = runner(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    "-B",
                    str(gh_bot_path),
                    "pr-comment",
                    "--as",
                    role_clean,
                    "--pr",
                    str(pr_number),
                    "--body-file",
                    str(cpath),
                ],
                timeout=30,
            )
            if bot_proc.returncode == 0:
                return True
        proc = runner(
            ["gh", "pr", "comment", str(pr_number), "-R", repo, "--body-file", str(cpath)],
            timeout=30,
        )
        return proc.returncode == 0
    finally:
        try:
            cpath.unlink(missing_ok=True)
        except OSError:
            pass


def ensure_and_add_label(
    repo: str,
    pr_number: int,
    label: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run,
) -> None:
    if not label:
        return
    # Best-effort create label if absent, then apply.
    runner(
        [
            "gh",
            "label",
            "create",
            label,
            "-R",
            repo,
            "--color",
            "B60205",
            "--description",
            "Auto-merge paused by PR Autopilot; requires human decision",
            "--force",
        ],
        timeout=20,
    )
    runner(
        ["gh", "pr", "edit", str(pr_number), "-R", repo, "--add-label", label],
        timeout=20,
    )


def remove_label_if_present(
    repo: str,
    pr_number: int,
    existing_labels: Sequence[str],
    label: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run,
) -> None:
    if not label:
        return
    if any(lbl.lower() == label.lower() for lbl in existing_labels):
        runner(
            ["gh", "pr", "edit", str(pr_number), "-R", repo, "--remove-label", label],
            timeout=20,
        )


def _default_notify_login(repo: str) -> str:
    return repo.split("/", 1)[0].strip() if "/" in repo else ""


def escalate_needs_human(
    repo: str,
    pr_number: int,
    head_sha: str,
    status: str,
    blockers: Sequence[str],
    *,
    label: str = "needs-human",
    run_url: str = "",
    mention_login: str | None = None,
    assign_owner: bool = True,
    bot_role: str = "reviewer",
    gh_bot_path: Path = DEFAULT_GH_BOT_PATH,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run,
) -> None:
    ensure_and_add_label(repo, pr_number, label, runner=runner)
    target_login = (_default_notify_login(repo) if mention_login is None else str(mention_login)).strip().lstrip("@")
    if assign_owner and target_login:
        runner(
            ["gh", "pr", "edit", str(pr_number), "-R", repo, "--add-assignee", target_login],
            timeout=20,
        )
    body = format_escalation_comment(
        pr_number, head_sha, status, blockers, run_url=run_url, mention_login=target_login
    )
    post_idempotent_comment(
        repo, pr_number, head_sha, status, body, bot_role=bot_role, gh_bot_path=gh_bot_path, runner=runner
    )


def _fetch_merge_gate_with_retry(
    repo: str,
    pr_number: int,
    *,
    max_attempts: int = 3,
    delay_sec: float = 3.0,
    expected_review_head: str = "",
    required_bot_login: str = "",
    fetch_fn: Callable[[str, int], tuple[dict[str, Any] | None, str]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[dict[str, Any] | None, str]:
    active_fetch = fetch_fn if fetch_fn is not None else merge_gate.fetch_pr_data
    last_data: dict[str, Any] | None = None
    last_err = ""
    for attempt in range(max(1, max_attempts)):
        data, err = active_fetch(repo, pr_number)
        if data is None:
            return None, err
        last_data = data
        live_oid = str(data.get("headRefOid") or "").strip()
        if expected_review_head and live_oid and live_oid != expected_review_head:
            return data, ""
        mergeable_ready = str(data.get("mergeable") or "").strip().upper() != "UNKNOWN"
        review_ready = (
            not expected_review_head
            or find_existing_bot_review(data.get("reviews"), expected_review_head, bot_login=required_bot_login) is not None
        )
        if mergeable_ready and review_ready:
            return data, ""
        if attempt + 1 < max_attempts:
            sleep_fn(delay_sec)
    return last_data, last_err


def _find_review_body_for_head(reviews: Any, head_sha: str, *, bot_login: str) -> str:
    """Return latest `CHANGES_REQUESTED` body authored by `bot_login` on exact `head_sha`."""
    if not isinstance(reviews, list) or not head_sha:
        return ""
    allowed = _reviewer_logins(bot_login)
    matches: list[tuple[str, int, str]] = []
    for idx, rev in enumerate(reviews):
        if not isinstance(rev, dict):
            continue
        login = str(((rev.get("author") or {}).get("login")) or "").strip().lower()
        if login not in allowed:
            continue
        oid = str(((rev.get("commit") or {}).get("oid")) or "").strip()
        if oid != head_sha:
            continue
        if str(rev.get("state") or "").strip().upper() == "CHANGES_REQUESTED":
            matches.append((str(rev.get("submittedAt") or ""), idx, str(rev.get("body") or "").strip()))
    if not matches:
        return ""
    matches.sort(key=lambda x: (x[0], x[1]))
    return matches[-1][2]


def run_autopilot(
    *,
    repo: str,
    policy: dict[str, Any],
    repo_root: Path = REPO_ROOT,
    pr_number: int | None = None,
    event_data: dict[str, Any] | None = None,
    dry_run_override: bool = False,
    skip_review: bool = False,
    codex_bin_override: str = "",
    runner: Callable[..., subprocess.CompletedProcess[str]] = _default_run,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[int, dict[str, Any]]:
    """Run one fail-closed autopilot cycle. Returns `(exit_code, result_dict)`."""
    default_branch = str(policy.get("default_branch") or "main").strip() or "main"
    rev_cfg = policy.get("review") or {}
    bot_login = str(rev_cfg.get("bot_login") or DEFAULT_REVIEWER_BOT).strip()
    reviewer_role = str(rev_cfg.get("reviewer_role") or "reviewer").strip()
    engine = str(rev_cfg.get("engine") or "agy").strip().lower()
    engine_label = "AGY" if engine == "agy" else "Codex"
    model = str(rev_cfg.get("model") or ("gemini-4-carbon-high" if engine == "agy" else "codex/gpt-6.2-sol")).strip()
    effort = str(rev_cfg.get("effort") or ("high" if engine == "agy" else "medium")).strip()
    skip_draft = bool(rev_cfg.get("skip_draft", True))
    idempotent = bool(rev_cfg.get("idempotent_by_head_sha", True))
    timeout_sec = int(rev_cfg.get("timeout_sec") or DEFAULT_REVIEW_TIMEOUT_SEC)
    max_inline_diff = int(rev_cfg.get("max_inline_diff_bytes") or DEFAULT_MAX_INLINE_DIFF_BYTES)
    blocking_cats = list(rev_cfg.get("blocking_categories") or [])
    incremental_rereview = bool(rev_cfg.get("incremental_rereview", True))
    raw_block_sevs = rev_cfg.get("block_on_severities")

    am_cfg = ((policy.get("merge_gate") or {}).get("auto_merge")) or {}
    escalation_label = str(am_cfg.get("escalation_label") or "needs-human").strip() or "needs-human"
    allow_fork = bool(am_cfg.get("allow_fork_prs", False))
    effective_dry_run = bool(dry_run_override) or bool(am_cfg.get("dry_run", False))

    expected_sha = ""
    wf_conclusion = "SUCCESS"
    wf_run_id = ""
    run_url = ""
    if event_data is not None and "workflow_run" in event_data:
        wf = event_data.get("workflow_run") or {}
        wf_run_id = str(wf.get("id") or "").strip()
        trigger_event = str(wf.get("event") or "").strip().lower()
        if trigger_event != "pull_request":
            return 0, {"status": "skipped", "reason": f"workflow_run event={trigger_event!r} (not pull_request)"}
        resolved_pr, expected_sha, wf_conclusion, run_url = resolve_pr_number_from_event(
            repo, event_data, default_branch=default_branch, runner=runner
        )
        if pr_number is None:
            pr_number = resolved_pr
        if pr_number is None:
            return 0, {"status": "skipped", "reason": "no matching open pull request found for workflow_run"}

    if not pr_number:
        return 1, {"status": "error", "reason": "missing --pr or workflow_run event"}

    pr_meta, err = fetch_pr_overview(repo, pr_number, runner=runner)
    if pr_meta is None:
        return 1, {"status": "error", "pr": pr_number, "reason": err}

    state = str(pr_meta.get("state") or "").strip().upper()
    if state != "OPEN":
        return 0, {"status": "skipped", "pr": pr_number, "reason": f"PR state is {state}"}

    base_ref = str(pr_meta.get("baseRefName") or "").strip()
    if base_ref != default_branch:
        return 0, {"status": "skipped", "pr": pr_number, "reason": f"baseRefName={base_ref!r} != {default_branch!r}"}

    if bool(pr_meta.get("isDraft")) and skip_draft:
        return 0, {"status": "skipped", "pr": pr_number, "reason": "PR is Draft"}

    head_sha = str(pr_meta.get("headRefOid") or "").strip()
    if not SHA_40_RE.match(head_sha):
        return 1, {"status": "error", "pr": pr_number, "reason": f"invalid headRefOid: {head_sha!r}"}

    if expected_sha and expected_sha != head_sha:
        return 0, {
            "status": "skipped",
            "pr": pr_number,
            "reason": f"superseded: workflow_run head={expected_sha[:12]}, current head={head_sha[:12]}",
        }

    def _escalate(esc_status: str, esc_blockers: Sequence[str]) -> None:
        escalate_needs_human(
            repo,
            pr_number,
            head_sha,
            esc_status,
            esc_blockers,
            label=escalation_label,
            run_url=run_url,
            bot_role=reviewer_role,
            runner=runner,
        )

    is_cross = pr_meta.get("isCrossRepository")
    if is_cross is True and not allow_fork:
        blockers = ["Cross-repository fork PR is blocked from automated review and auto-merge."]
        _escalate("fork-pr", blockers)
        return 0, {"status": "needs-human", "reason": "fork-pr", "pr": pr_number, "head_sha": head_sha, "blockers": blockers}

    block_label_set = {str(lbl).strip().lower() for lbl in (am_cfg.get("block_labels") or []) if str(lbl).strip()}
    hit_block_labels = sorted(
        {lbl for lbl in merge_gate._extract_label_names(pr_meta.get("labels")) if lbl.lower() in block_label_set}
    )
    if hit_block_labels:
        return 0, {
            "status": "skipped",
            "pr": pr_number,
            "head_sha": head_sha,
            "reason": f"blocked by label(s): {', '.join(hit_block_labels)}",
        }

    raw_max_af = rev_cfg.get("max_auto_fix_rounds", 0)
    af_cfg = rev_cfg.get("auto_fix") if isinstance(rev_cfg.get("auto_fix"), dict) else {}
    af_triggers = {str(t).strip().lower() for t in (af_cfg.get("triggers") or []) if str(t).strip()}
    autofix_enabled = (
        merge_gate._is_non_negative_int(raw_max_af)
        and int(raw_max_af) > 0
        and af_cfg.get("enabled") is True
    )
    pr_files_cache: list[dict[str, Any]] | None = None
    pr_files_err = ""

    def _get_pr_files() -> tuple[list[dict[str, Any]] | None, str]:
        nonlocal pr_files_cache, pr_files_err
        if pr_files_cache is None and not pr_files_err:
            pr_files_cache, pr_files_err = merge_gate.fetch_pr_files(repo, pr_number)
        return pr_files_cache, pr_files_err

    def _run_autofix_branch(
        trigger: str,
        base_blocker: str,
        pf_list: list[dict[str, Any]],
        failure_context: str,
        *,
        rev_action: str = "",
    ) -> tuple[int, dict[str, Any]]:
        agy_override = codex_bin_override if engine == "agy" else ""
        outcome, af_info = _invoke_autofix_safe(
            repo=repo,
            pr_number=pr_number,
            pr_meta=pr_meta,
            pr_files=pf_list,
            head_sha=head_sha,
            trigger=trigger,
            failure_context=failure_context or base_blocker,
            policy=policy,
            repo_root=repo_root,
            agy_bin=find_agy_executable(agy_override),
            gh_bot_path=DEFAULT_GH_BOT_PATH,
            dry_run=effective_dry_run,
            run_url=run_url,
            runner=runner,
        )
        extra: dict[str, Any] = {"review_action": rev_action} if rev_action else {}
        if outcome == "pushed":
            remove_label_if_present(
                repo, pr_number, merge_gate._extract_label_names(pr_meta.get("labels")), escalation_label, runner=runner
            )
            return 0, {"status": "autofix-pushed", "pr": pr_number, "head_sha": head_sha, **extra, **af_info}
        if outcome == "superseded":
            return 0, {"status": "skipped", "pr": pr_number, "reason": af_info.get("reason", "superseded")}
        if outcome == "dry-run":
            return 0, {"status": "dry-run-autofix", "pr": pr_number, "head_sha": head_sha, **extra, **af_info}
        default_reason = "ci-failed" if trigger == "ci-failed" else "changes-requested"
        reason = str(af_info.get("reason") or default_reason)
        blockers = [base_blocker, *(af_info.get("blockers") or [])]
        _escalate(reason, blockers)
        return 0, {"status": "needs-human", "reason": reason, "pr": pr_number, "head_sha": head_sha, **extra, "blockers": blockers}

    def _fail_status(err_status: str, err_blockers: Sequence[str]) -> tuple[int, dict[str, Any]]:
        blist = list(err_blockers)
        _escalate(err_status, blist)
        return 1, {"status": err_status, "pr": pr_number, "head_sha": head_sha, "blockers": blist}

    if wf_conclusion in CANCELLED_CONCLUSIONS:
        return 0, {"status": "skipped", "pr": pr_number, "reason": f"PR Check conclusion={wf_conclusion}"}
    if wf_conclusion != "SUCCESS":
        base_blocker = f"PR Check did not succeed (conclusion={wf_conclusion or 'UNKNOWN'}); AI review skipped."
        if autofix_enabled and "ci-failed" in af_triggers:
            pf_list, pf_err_msg = _get_pr_files()
            if pf_list is None:
                blockers = [base_blocker, pf_err_msg]
                _escalate("ci-failed", blockers)
                return 0, {"status": "needs-human", "reason": "ci-failed", "pr": pr_number, "head_sha": head_sha, "blockers": blockers}
            max_log_b = int(af_cfg.get("max_log_bytes") or _pr_autofix.DEFAULT_MAX_LOG_BYTES)
            log_text, log_err = _pr_autofix.fetch_failed_run_log(
                repo, wf_run_id, max_bytes=max_log_b, runner=runner
            )
            if log_err and not effective_dry_run:
                blockers = [base_blocker, f"auto-fix skipped: {log_err}"]
                _escalate("ci-failed", blockers)
                return 0, {"status": "needs-human", "reason": "ci-failed", "pr": pr_number, "head_sha": head_sha, "blockers": blockers}
            return _run_autofix_branch("ci-failed", base_blocker, pf_list, log_text)

        blockers = [base_blocker]
        _escalate("ci-failed", blockers)
        return 0, {"status": "needs-human", "reason": "ci-failed", "pr": pr_number, "head_sha": head_sha, "blockers": blockers}

    # Step 0: Pure Release PR fast-track (skip AI review when strictly editing release.allowed_files)
    is_release_fast_track = False
    release_fast_track_reason = ""
    if am_cfg.get("fast_track_release_pr") is True:
        pf_list, _ = _get_pr_files()
        if pf_list is not None:
            is_release_fast_track, release_fast_track_reason = merge_gate.is_pure_release_pr(
                pf_list, policy, reported_count=pr_meta.get("changedFiles")
            )

    # Step 1: 1-round idempotent read-only AI review on exact head_sha (skipped for pure release PRs)
    existing_state = find_existing_bot_review(pr_meta.get("reviews"), head_sha, bot_login=bot_login) if idempotent else None
    review_state = existing_state
    review_action = "release-fast-track" if is_release_fast_track else ("reused" if existing_state else "skipped")
    submitted_review_body = ""

    if not is_release_fast_track and not skip_review and existing_state is None:
        pr_author = str(((pr_meta.get("author") or {}).get("login")) or "").strip().lower()
        if pr_author in _reviewer_logins(bot_login):
            blockers = [f"Cannot self-review PR opened by {pr_author}."]
            _escalate("self-review-blocked", blockers)
            return 0, {"status": "needs-human", "reason": "self-review-blocked", "pr": pr_number, "head_sha": head_sha, "blockers": blockers}

        if engine not in SUPPORTED_REVIEW_ENGINES:
            return _fail_status("reviewer-error", [f"Unsupported review engine {engine!r}; expected one of {list(SUPPORTED_REVIEW_ENGINES)}."])

        reviewer_bin = find_agy_executable(codex_bin_override) if engine == "agy" else find_codex_executable(codex_bin_override)
        if not reviewer_bin:
            return _fail_status("reviewer-error", [f"`{engine}` executable not found on self-hosted runner."])

        with tempfile.TemporaryDirectory(prefix="pr-autopilot-snap-", dir=_pr_autofix._resolve_temp_dir()) as snap_td:
            snap_dir = Path(snap_td) / "src"
            ok_arch, arch_err = extract_git_archive_safe(repo_root, head_sha, snap_dir, pr_number=pr_number)
            if not ok_arch:
                return _fail_status("reviewer-error", [f"Failed to isolate PR snapshot: {arch_err}"])

            diff_stat, changed_files, diff_text, truncated, diff_err = compute_pr_diff_bundle(
                repo_root, default_branch, head_sha, max_inline_bytes=max_inline_diff
            )
            if diff_err:
                return _fail_status("reviewer-error", [f"Failed to compute PR diff: {diff_err}"])

            try:
                block_sevs = _normalize_block_severities(raw_block_sevs)
                schema = build_output_schema(blocking_cats, block_severities=block_sevs)
            except ValueError as exc:
                return _fail_status("reviewer-error", [f"Invalid review policy configuration: {exc}"])

            prior_rev = (
                find_latest_prior_changes_requested(pr_meta.get("reviews"), head_sha, bot_login=bot_login)
                if incremental_rereview
                else None
            )
            inc_diff, inc_trunc, inc_avail = ("", False, False)
            if prior_rev is not None:
                inc_diff, inc_trunc, inc_avail = compute_incremental_diff(
                    repo_root,
                    prior_rev["commit_oid"],
                    head_sha,
                    max_bytes=max(2048, max_inline_diff // 2),
                )
            prompt = build_review_prompt(
                pr_meta,
                diff_stat,
                changed_files,
                diff_text,
                policy,
                truncated=truncated,
                prior_review=prior_rev,
                incremental_diff=inc_diff,
                incremental_truncated=inc_trunc,
                incremental_available=inc_avail,
            )
            exec_fn = run_agy_exec if engine == "agy" else run_codex_exec
            raw_verdict, exec_err = exec_fn(
                reviewer_bin,
                prompt,
                snapshot_dir=snap_dir,
                schema=schema,
                model=model,
                effort=effort,
                timeout_sec=timeout_sec,
                runner=runner,
            )
            if raw_verdict is None:
                return _fail_status("reviewer-error", [f"{engine_label} read-only review failed: {exec_err}"])

            validated, val_errs = validate_review_payload(
                raw_verdict,
                blocking_categories=blocking_cats,
                repo_root=snap_dir,
                changed_files=changed_files,
                block_severities=block_sevs,
            )
            if validated is None:
                return _fail_status("reviewer-error", [f"{engine_label} output failed strict evidence/schema gate (fail-closed):"] + val_errs)

        body_md = render_review_markdown(
            validated,
            head_sha=head_sha,
            model=model,
            effort=effort,
            is_rereview=prior_rev is not None and inc_avail,
            bot_login=bot_login,
        )
        sub_ok, superseded, sub_err = submit_bot_review(
            pr_number,
            head_sha,
            validated["verdict"],
            body_md,
            role=reviewer_role,
            runner=runner,
        )
        if superseded:
            return 0, {"status": "skipped", "pr": pr_number, "reason": "PR head SHA moved during review"}
        if not sub_ok:
            return _fail_status("reviewer-error", [f"Failed to post bot review: {sub_err}"])

        review_action = "submitted"
        review_state = "APPROVED" if validated["verdict"] == "APPROVE" else "CHANGES_REQUESTED"
        submitted_review_body = body_md

    if not is_release_fast_track and review_state == "CHANGES_REQUESTED":
        base_blocker = f"`{bot_login}` requested changes on commit `{head_sha[:12]}` (see review above)."
        if autofix_enabled and "p0-review" in af_triggers:
            review_ctx = submitted_review_body or _find_review_body_for_head(
                pr_meta.get("reviews"), head_sha, bot_login=bot_login
            )
            pf_list, pf_err_msg = _get_pr_files()
            if pf_list is None:
                blockers = [base_blocker, pf_err_msg]
                _escalate("changes-requested", blockers)
                return 0, {"status": "needs-human", "reason": "changes-requested", "pr": pr_number, "head_sha": head_sha, "review_action": review_action, "blockers": blockers}
            return _run_autofix_branch("p0-review", base_blocker, pf_list, review_ctx, rev_action=review_action)

        blockers = [base_blocker]
        _escalate("changes-requested", blockers)
        return 0, {
            "status": "needs-human",
            "reason": "changes-requested",
            "pr": pr_number,
            "head_sha": head_sha,
            "review_action": review_action,
            "blockers": blockers,
        }

    # Step 2: Re-fetch PR state (including guardrail fields in 1 GraphQL call) and evaluate merge_gate
    gate_data, gate_err = _fetch_merge_gate_with_retry(
        repo,
        pr_number,
        expected_review_head=head_sha if review_action == "submitted" else "",
        required_bot_login=bot_login,
        sleep_fn=sleep_fn,
    )
    if gate_data is None:
        return _fail_status("merge-error", [f"Failed to fetch PR merge gate state: {gate_err}"])

    current_head = str(gate_data.get("headRefOid") or "").strip()
    if current_head != head_sha:
        return 0, {
            "status": "skipped",
            "pr": pr_number,
            "reason": f"superseded before merge: reviewed {head_sha[:12]}, current {current_head[:12]}",
        }

    gate_verdict = merge_gate.evaluate_merge_gate(
        gate_data,
        required_reviewers=_reviewer_logins(bot_login),
        require_review=not is_release_fast_track,
    )

    if merge_gate.has_guardrail_fields(gate_data):
        guard_meta, gm_err = gate_data, ""
    else:
        guard_meta, gm_err = merge_gate.fetch_pr_guardrail_meta(repo, pr_number)
    pr_files, pf_err = _get_pr_files()
    if guard_meta is None or pr_files is None:
        return _fail_status("merge-error", [b for b in (gm_err, pf_err) if b])

    guard_verdict = merge_gate.evaluate_auto_merge_guardrails(guard_meta, pr_files, policy)
    if not guard_verdict["ok"]:
        _escalate("guardrail-blocked", guard_verdict["blockers"])
        return 0, {
            "status": "needs-human",
            "reason": "guardrail-blocked",
            "pr": pr_number,
            "head_sha": head_sha,
            "review_action": review_action,
            "guardrails": guard_verdict,
            "blockers": guard_verdict["blockers"],
        }

    if not gate_verdict["ok"]:
        _escalate("merge-blocked", gate_verdict["blockers"])
        return 0, {
            "status": "needs-human",
            "reason": "merge-blocked",
            "pr": pr_number,
            "head_sha": head_sha,
            "review_action": review_action,
            "blockers": gate_verdict["blockers"],
        }

    existing_labels = merge_gate._extract_label_names(guard_meta.get("labels"))
    if effective_dry_run:
        body = format_escalation_comment(
            pr_number,
            head_sha,
            "dry-run-ready",
            [
                f"changed_files={guard_verdict['changed_files_count']}, prod_changed_lines={guard_verdict['prod_changed_lines']}",
                f"checks={gate_verdict['checks_passed']}/{gate_verdict['checks_total']}",
            ],
            run_url=run_url,
            dry_run=True,
        )
        post_idempotent_comment(
            repo, pr_number, head_sha, "dry-run-ready", body, bot_role=reviewer_role, runner=runner
        )
        return 0, {
            "status": "dry-run-ready",
            "pr": pr_number,
            "head_sha": head_sha,
            "review_action": review_action,
            "merged": False,
            "would_merge": True,
        }

    remove_label_if_present(repo, pr_number, existing_labels, escalation_label, runner=runner)
    if is_release_fast_track:
        ft_marker = comment_marker(pr_number, head_sha, "release-fast-track")
        ft_body = (
            f"{ft_marker}\n"
            f"### PR Autopilot 纯发版快道：`release-fast-track` (`{head_sha[:12]}`)\n\n"
            f"已确认为纯发版 PR（{release_fast_track_reason}），按策略跳过 AI 审阅；"
            f"`PR Check` 全部通过（`{gate_verdict['checks_passed']}/{gate_verdict['checks_total']}`），"
            "即将执行 Squash 自动合入（`--match-head-commit`）。\n"
        )
        post_idempotent_comment(
            repo, pr_number, head_sha, "release-fast-track", ft_body, bot_role=reviewer_role, runner=runner
        )
    merged, merge_msg = merge_gate.execute_squash_merge(repo, pr_number, head_sha)
    if not merged:
        blockers = [f"Squash merge failed: {merge_msg}"]
        _escalate("merge-error", blockers)
        return 1, {"status": "merge-error", "pr": pr_number, "head_sha": head_sha, "blockers": blockers}

    return 0, {
        "status": "merged",
        "pr": pr_number,
        "head_sha": head_sha,
        "review_action": review_action,
        "merged": True,
        "merge_output": merge_msg,
    }


def _write_step_summary(result: dict[str, Any]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    lines = [
        "## PR Autopilot Summary",
        "",
        f"- **Status**: `{result.get('status', 'unknown')}`",
    ]
    if result.get("pr"):
        lines.append(f"- **PR**: `#{result['pr']}`")
    if result.get("head_sha"):
        lines.append(f"- **Head SHA**: `{str(result['head_sha'])[:12]}`")
    if result.get("reason"):
        lines.append(f"- **Reason**: {result['reason']}")
    if result.get("review_action"):
        lines.append(f"- **Review**: `{result['review_action']}`")
    if result.get("round") and result.get("max_rounds"):
        lines.append(f"- **Auto-Fix Round**: `{result['round']}/{result['max_rounds']}` (`{result.get('trigger', '')}`)")
    if result.get("fix_sha"):
        lines.append(f"- **Fix SHA**: `{str(result['fix_sha'])[:12]}`")
    blockers = result.get("blockers") or []
    if blockers:
        lines.append("- **Blockers**:")
        for b in blockers:
            lines.append(f"  - {b}")
    try:
        with open(summary_path, "a", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
    except OSError:
        pass


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Unattended PR read-only review, bounded auto-fix & autopilot")
    sub = parser.add_subparsers(dest="command", required=True)

    p_auto = sub.add_parser("autopilot", help="Run 1-round read-only review + deterministic auto-merge gate")
    p_auto.add_argument("--repo", default="", help="GitHub repo (default from policy.json)")
    p_auto.add_argument("--repo-root", type=Path, default=None, help="Target git repository root (defaults to cwd when invoked out-of-tree)")
    p_auto.add_argument("--policy", type=Path, default=DEFAULT_POLICY_PATH, help="Trusted main `.autopilot/policy.json`")
    p_auto.add_argument("--pr", type=int, default=None, help="Explicit PR number (workflow_dispatch/manual)")
    p_auto.add_argument("--event-path", type=Path, default=None, help="GitHub Actions workflow_run event JSON path")
    p_auto.add_argument("--dry-run", action="store_true", help="Check & review without executing squash merge")
    p_auto.add_argument("--skip-review", action="store_true", help="Skip invoking Codex; run merge gate only")
    p_auto.add_argument("--codex-bin", "--reviewer-bin", dest="codex_bin", default="", help="Optional explicit path to reviewer CLI executable (agy or codex)")
    p_auto.add_argument("--json", action="store_true", dest="as_json", help="Print JSON result")

    args = parser.parse_args(argv)
    target_root = args.repo_root.resolve() if args.repo_root is not None else None
    policy_path = args.policy
    if not policy_path.is_absolute() and target_root is not None and not policy_path.is_file():
        cand = target_root / policy_path
        if cand.is_file():
            policy_path = cand
    if target_root is None:
        resolved_pol = policy_path.resolve()
        try:
            resolved_pol.relative_to(REPO_ROOT.resolve())
            target_root = REPO_ROOT
        except ValueError:
            target_root = Path.cwd().resolve()
    policy = merge_gate.load_policy(policy_path)
    repo = (args.repo or str(policy.get("repository") or merge_gate.DEFAULT_REPO)).strip()

    event_data: dict[str, Any] | None = None
    if args.event_path is not None and args.event_path.is_file():
        loaded = json.loads(args.event_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            event_data = loaded

    try:
        rc, result = run_autopilot(
            repo=repo,
            policy=policy,
            repo_root=target_root,
            pr_number=args.pr,
            event_data=event_data,
            dry_run_override=bool(args.dry_run),
            skip_review=bool(args.skip_review),
            codex_bin_override=str(args.codex_bin or ""),
        )
    except Exception as exc:  # noqa: BLE001
        err_msg = f"unexpected PR autopilot error ({type(exc).__name__}): {exc}"
        ev_wf = (event_data or {}).get("workflow_run") if isinstance(event_data, dict) else None
        ev_prs = ev_wf.get("pull_requests") if isinstance(ev_wf, dict) else None
        ev_pr = (
            ev_prs[0].get("number")
            if isinstance(ev_prs, list) and ev_prs and isinstance(ev_prs[0], dict) and _is_positive_int(ev_prs[0].get("number"))
            else None
        )
        fail_pr = args.pr or ev_pr
        fail_sha = str(ev_wf.get("head_sha") or "").strip() if isinstance(ev_wf, dict) else ""
        fail_url = str(ev_wf.get("html_url") or "").strip() if isinstance(ev_wf, dict) else ""
        if repo and fail_pr:
            rev_role = str(((policy.get("review") or {}).get("reviewer_role")) or "reviewer").strip()
            esc_lbl = str((((policy.get("merge_gate") or {}).get("auto_merge") or {}).get("escalation_label")) or "needs-human").strip()
            try:
                escalate_needs_human(repo, int(fail_pr), fail_sha, "error", [err_msg], label=esc_lbl, run_url=fail_url, bot_role=rev_role)
            except Exception:  # noqa: BLE001
                pass
        rc = 1
        result = {"status": "error", "pr": fail_pr, "head_sha": fail_sha, "reason": err_msg, "blockers": [err_msg]}
    _write_step_summary(result)

    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    else:
        print(
            f"[pr_auto_review] status={result.get('status')} pr={result.get('pr')} "
            f"reason={result.get('reason', '')}",
            flush=True,
        )
        for b in result.get("blockers") or []:
            print(f"  - {b}", file=sys.stderr, flush=True)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
