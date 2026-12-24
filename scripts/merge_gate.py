#!/usr/bin/env python3
"""确定性 PR 合入门禁检查器（Fail-Closed，纯 Python 标准库）。

核对 4 项硬不变量，全部满足后方可在 --merge 模式下执行 Squash 合入：
1. state == OPEN 且非 Draft，且 headRefOid 非空；
2. mergeable == MERGEABLE 且 mergeStateStatus 非 DIRTY/CONFLICTING；
3. 受信任审阅 Bot（如 `policy.review.bot_login`）在精确 headRefOid 上最新有效审阅为 APPROVED（非 CHANGES_REQUESTED）；
4. statusCheckRollup 非空、必过聚合作业 PR Gate (pr-gate)（工作流 PR Check）及显式 required_checks 均以 COMPLETED + SUCCESS 通过，其余检查均已完成并通过（CheckRun 为 COMPLETED + SUCCESS，或非必过条件作业为 COMPLETED + SKIPPED；StatusContext 仍须为 SUCCESS）。
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
_WIN_NO_WINDOW: dict[str, object] = {"startupinfo": subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=subprocess.SW_HIDE)} if hasattr(subprocess, "STARTF_USESHOWWINDOW") else {}
import sys
import time
from typing import Any, Callable, Sequence

DEFAULT_REPO = os.environ.get("GITHUB_REPOSITORY", "").strip()
DEFAULT_REVIEWERS: frozenset[str] = frozenset({"pr-reviewer", "pr-reviewer[bot]"})
DEFAULT_REQUIRED_CHECKS: tuple[str, ...] = ("PR Gate (pr-gate)",)
DEFAULT_REQUIRED_WORKFLOW = "PR Check"
_DOC_EXTENSIONS: tuple[str, ...] = (".md", ".markdown", ".txt", ".rst")
_DOC_FORBIDDEN_PREFIXES: tuple[str, ...] = (".github/workflows/", "scripts/", "tools/", "tests/")
_AGENT_INSTRUCTION_DOC_NAMES: frozenset[str] = frozenset(
    {"agents.md", "claude.md", "gemini.md", "skill.md", "copilot-instructions.md"}
)
_AGENT_INSTRUCTION_SEGMENTS: frozenset[str] = frozenset(
    {"skills", "prompts", ".agents", ".claude", ".gemini", ".codex"}
)
_VERSION_SYNC_PIN_EXTENSIONS: frozenset[str] = frozenset(
    {".json", ".txt", ".version", ".toml", ".lock"}
)
FAST_TRACK_ACTIONS: frozenset[str] = frozenset(
    {"release-fast-track", "version-sync-fast-track", "doc-fast-track"}
)
_MANAGED_RELEASE_FILES: frozenset[str] = frozenset({"version", "changelog.md"})
BAD_MERGE_STATES: frozenset[str] = frozenset({"DIRTY", "CONFLICTING"})
GH_PR_VIEW_FIELDS = "state,isDraft,headRefOid,mergeable,mergeStateStatus,reviews,statusCheckRollup"
GH_PR_GUARDRAIL_FIELDS = "baseRefName,isCrossRepository,labels,changedFiles"
GH_PR_GUARDRAIL_KEYS: tuple[str, ...] = ("baseRefName", "isCrossRepository", "labels", "changedFiles")
GH_PR_FULL_FIELDS = f"{GH_PR_VIEW_FIELDS},{GH_PR_GUARDRAIL_FIELDS}"
DEFAULT_GH_TIMEOUT_SEC = 30
DEFAULT_MERGE_TIMEOUT_SEC = 60


def reviewer_logins_for(bot_login: str) -> frozenset[str]:
    """Return lowercase login aliases (`foo` and `foo[bot]`) for a configured reviewer bot."""
    cleaned = (bot_login or "").strip().lower()
    if not cleaned:
        return DEFAULT_REVIEWERS
    if cleaned.endswith("[bot]"):
        return frozenset({cleaned, cleaned[: -len("[bot]")]})
    return frozenset({cleaned, f"{cleaned}[bot]"})


def _norm_upper(val: Any) -> str:
    return str(val or "").strip().upper()


def _check_name(item: dict[str, Any]) -> str:
    return str(item.get("name") or item.get("context") or "<unnamed-check>")


def _merge_required_checks(required_checks: Sequence[str] | None) -> tuple[str, ...]:
    merged: list[str] = []
    seen: set[str] = set()
    for raw in (*DEFAULT_REQUIRED_CHECKS, *(required_checks or ())):
        name = str(raw).strip()
        if name and name not in seen:
            seen.add(name)
            merged.append(name)
    return tuple(merged)


def _is_verified_check_run(item: dict[str, Any], required_workflow: str) -> bool:
    if str(item.get("__typename") or "").strip() != "CheckRun":
        return False
    if not required_workflow:
        return True
    return str(item.get("workflowName") or "").strip() == required_workflow


def _evaluate_checks(
    rollup: Any,
    required_checks: Sequence[str] = DEFAULT_REQUIRED_CHECKS,
    required_workflow: str = DEFAULT_REQUIRED_WORKFLOW,
) -> tuple[int, int, list[str]]:
    if not isinstance(rollup, list) or len(rollup) == 0:
        return 0, 0, ["statusCheckRollup is empty (fail-closed)"]

    passed = 0
    blockers: list[str] = []
    req_list = _merge_required_checks(required_checks)
    req_set = set(req_list)
    passed_required: set[str] = set()

    for item in rollup:
        if not isinstance(item, dict):
            blockers.append(f"invalid check entry: {item!r}")
            continue
        name = _check_name(item)
        typename = str(item.get("__typename") or "")
        is_status_context = typename == "StatusContext" or ("state" in item and "status" not in item and "conclusion" not in item)
        if is_status_context:
            st = _norm_upper(item.get("state"))
            if st == "SUCCESS":
                passed += 1
            else:
                blockers.append(f"check '{name}' state={st or 'UNKNOWN'} (expected SUCCESS)")
        else:
            st = _norm_upper(item.get("status"))
            conc = _norm_upper(item.get("conclusion"))
            raw_name = str(item.get("name") or "").strip()
            is_required = name.strip() in req_set
            if st == "COMPLETED" and conc == "SUCCESS":
                passed += 1
                if name in req_set and _is_verified_check_run(item, required_workflow):
                    passed_required.add(name)
            elif st == "COMPLETED" and conc == "SKIPPED" and raw_name and not is_required:
                passed += 1
            else:
                expected = "COMPLETED/SUCCESS" if is_required or not raw_name else "COMPLETED/SUCCESS|SKIPPED"
                blockers.append(
                    f"check '{name}' status={st or 'UNKNOWN'} conclusion={conc or 'NONE'} "
                    f"(expected {expected})"
                )

    for req_name in req_list:
        if req_name not in passed_required:
            wf_hint = f" (workflow '{required_workflow}')" if required_workflow else ""
            blockers.append(f"missing required CheckRun '{req_name}'{wf_hint} with COMPLETED/SUCCESS")

    return len(rollup), passed, blockers


def has_prior_changes_requested(
    reviews: Any,
    required_reviewers: frozenset[str],
) -> bool:
    """Return True iff trusted reviewer bot previously requested changes on any commit."""
    if not isinstance(reviews, list):
        return False
    lower_reviewers = {r.lower() for r in required_reviewers}
    for rev in reviews:
        if not isinstance(rev, dict):
            continue
        login = str(((rev.get("author") or {}).get("login")) or "").strip().lower()
        if login not in lower_reviewers:
            continue
        oid = str(((rev.get("commit") or {}).get("oid")) or "").strip()
        if not oid:
            continue
        state = _norm_upper(rev.get("state"))
        if state == "CHANGES_REQUESTED":
            return True
        if state == "DISMISSED" and "REQUEST_CHANGES" in str(rev.get("body") or ""):
            return True
    return False


def _evaluate_reviews(
    reviews: Any,
    head_oid: str,
    required_reviewers: frozenset[str],
) -> tuple[bool, list[str]]:
    head_clean = (head_oid or "").strip()
    if not head_clean:
        return False, ["missing headRefOid for review matching"]
    if not isinstance(reviews, list) or len(reviews) == 0:
        return False, [f"no reviews found for head {head_clean[:12]}"]

    lower_reviewers = {r.lower() for r in required_reviewers}
    decisive_for_head: list[tuple[str, int, str]] = []
    for idx, rev in enumerate(reviews):
        if not isinstance(rev, dict):
            continue
        author = rev.get("author") or {}
        login = str(author.get("login") or "").strip().lower()
        if login not in lower_reviewers:
            continue
        commit = rev.get("commit") or {}
        commit_oid = str(commit.get("oid") or "").strip()
        if not commit_oid or commit_oid.lower() != head_clean.lower():
            continue
        state = _norm_upper(rev.get("state"))
        if state in {"APPROVED", "CHANGES_REQUESTED"}:
            submitted_at = str(rev.get("submittedAt") or "")
            decisive_for_head.append((submitted_at, idx, state))

    reviewer_disp = next((r for r in sorted(required_reviewers) if r.endswith("[bot]")), next(iter(sorted(required_reviewers)), "reviewer[bot]"))
    if not decisive_for_head:
        if has_prior_changes_requested(reviews, required_reviewers):
            return False, [
                f"missing APPROVED review from {reviewer_disp} for head {head_clean[:12]} (exact-head re-review required after prior CHANGES_REQUESTED)"
            ]
        return False, [f"missing APPROVED review from {reviewer_disp} for head {head_clean[:12]}"]

    decisive_for_head.sort(key=lambda entry: (entry[0], entry[1]))
    latest_state = decisive_for_head[-1][2]
    if latest_state != "APPROVED":
        return False, [
            f"latest review from {reviewer_disp} for head {head_oid[:12]} is {latest_state} (expected APPROVED)"
        ]
    return True, []


def evaluate_merge_gate(
    pr_data: dict[str, Any],
    *,
    required_reviewers: frozenset[str] = DEFAULT_REVIEWERS,
    required_checks: Sequence[str] = DEFAULT_REQUIRED_CHECKS,
    required_workflow: str = DEFAULT_REQUIRED_WORKFLOW,
    require_review: bool = True,
) -> dict[str, Any]:
    blockers: list[str] = []

    state = _norm_upper(pr_data.get("state"))
    is_draft = bool(pr_data.get("isDraft"))
    head_oid = str(pr_data.get("headRefOid") or "").strip()
    mergeable = _norm_upper(pr_data.get("mergeable"))
    merge_state_status = _norm_upper(pr_data.get("mergeStateStatus"))

    if state != "OPEN":
        blockers.append(f"PR state is {state or 'UNKNOWN'} (expected OPEN)")
    if is_draft:
        blockers.append("PR is Draft")
    if not head_oid:
        blockers.append("missing headRefOid")

    if mergeable != "MERGEABLE":
        blockers.append(f"PR mergeable is {mergeable or 'UNKNOWN'} (expected MERGEABLE)")
    if merge_state_status in BAD_MERGE_STATES:
        blockers.append(f"PR mergeStateStatus is {merge_state_status}")

    prior_cr = has_prior_changes_requested(pr_data.get("reviews"), required_reviewers)
    if require_review or prior_cr:
        review_ok, review_blockers = _evaluate_reviews(pr_data.get("reviews"), head_oid, required_reviewers)
        blockers.extend(review_blockers)
    else:
        review_ok = True

    checks_total, checks_passed, check_blockers = _evaluate_checks(
        pr_data.get("statusCheckRollup"),
        required_checks=_merge_required_checks(required_checks),
        required_workflow=required_workflow,
    )
    blockers.extend(check_blockers)

    return {
        "ok": len(blockers) == 0,
        "head_ref_oid": head_oid,
        "state": state,
        "is_draft": is_draft,
        "mergeable": mergeable,
        "merge_state_status": merge_state_status,
        "review_approved_for_head": review_ok,
        "checks_total": checks_total,
        "checks_passed": checks_passed,
        "blockers": blockers,
    }


def _run_gh_json(
    cmd: Sequence[str],
    label: str,
    *,
    paginated: bool = False,
    timeout: int = DEFAULT_GH_TIMEOUT_SEC,
) -> tuple[Any | None, str]:
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **_WIN_NO_WINDOW
        )
    except subprocess.TimeoutExpired:
        return None, f"{label} timed out after {timeout}s"
    except (FileNotFoundError, OSError) as exc:
        return None, f"failed to invoke {label}: {exc}"
    if proc.returncode != 0:
        return None, f"{label} failed (rc={proc.returncode}): {proc.stderr.strip()}"
    if paginated:
        return _parse_paginated_json_arrays(proc.stdout)
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON from {label}: {exc}"
    if not isinstance(data, dict):
        return None, f"unexpected non-object JSON from {label}"
    return data, ""


def has_guardrail_fields(pr_data: dict[str, Any] | None) -> bool:
    return isinstance(pr_data, dict) and all(k in pr_data for k in GH_PR_GUARDRAIL_KEYS)


def fetch_pr_data(repo: str, pr_number: int) -> tuple[dict[str, Any] | None, str]:
    """Fetch PR merge-gate & guardrail metadata in a single `gh pr view` GraphQL call."""
    cmd = ["gh", "pr", "view", str(pr_number), "-R", repo, "--json", GH_PR_FULL_FIELDS]
    return _run_gh_json(cmd, "gh pr view")


_TRANSIENT_BASE_MERGE_RACE_MARKERS: tuple[str, ...] = ("base branch was modified",)


def _is_transient_base_merge_race(message: str) -> bool:
    low = (message or "").lower()
    return any(marker in low for marker in _TRANSIENT_BASE_MERGE_RACE_MARKERS)


def execute_squash_merge(
    repo: str,
    pr_number: int,
    head_oid: str,
    *,
    max_attempts: int = 3,
    backoff_sec: float = 2.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    cmd = [
        "gh",
        "pr",
        "merge",
        str(pr_number),
        "-R",
        repo,
        "--squash",
        "--delete-branch",
        "--match-head-commit",
        head_oid,
    ]
    attempts = max(1, int(max_attempts))
    for attempt in range(attempts):
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=DEFAULT_MERGE_TIMEOUT_SEC,
                check=False,
                **_WIN_NO_WINDOW
            )
        except subprocess.TimeoutExpired:
            return False, f"gh pr merge timed out after {DEFAULT_MERGE_TIMEOUT_SEC}s"
        except (FileNotFoundError, OSError) as exc:
            return False, f"failed to invoke gh pr merge: {exc}"
        if proc.returncode == 0:
            return True, (proc.stdout or "").strip()
        msg = (proc.stderr or proc.stdout).strip()
        if attempt + 1 < attempts and _is_transient_base_merge_race(msg):
            sleep_fn(backoff_sec * (attempt + 1))
            continue
        return False, f"gh pr merge failed (rc={proc.returncode}): {msg}"
    return False, "gh pr merge failed after retries"


def _normalize_repo_rel_path(raw: Any) -> tuple[str, str]:
    """Normalize a repo-relative POSIX path; return ('', error) on empty/unsafe paths."""
    if not isinstance(raw, str):
        return "", f"invalid non-string path: {raw!r}"
    s = raw.strip().replace("\\", "/")
    if not s:
        return "", "empty file path"
    if s.startswith("/") or (len(s) >= 2 and s[1] == ":"):
        return "", f"unsafe absolute path: {raw!r}"
    parts: list[str] = []
    for seg in s.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            return "", f"unsafe path traversal: {raw!r}"
        parts.append(seg)
    if not parts:
        return "", f"empty normalized path: {raw!r}"
    return "/".join(parts), ""


def is_test_file_path(rel_path: str) -> bool:
    norm, err = _normalize_repo_rel_path(rel_path)
    if err or not norm:
        return False
    name = PurePosixPath(norm).name.lower()
    return (name.startswith("test_") or name.endswith("_test.py")) and name.endswith(".py")


def is_doc_only_path(rel_path: str) -> bool:
    norm, err = _normalize_repo_rel_path(rel_path)
    if err or not norm:
        return False
    if any(norm.startswith(prefix) for prefix in _DOC_FORBIDDEN_PREFIXES):
        return False
    if norm == ".github/pull_request_template.md":
        return True
    lower = norm.lower()
    if not lower.endswith(_DOC_EXTENSIONS):
        return False
    return norm.startswith("docs/") or ("/" not in norm and lower.endswith(".md"))


def matches_protected_path(rel_path: str, protected_paths: Sequence[str]) -> str | None:
    """Return matching protected path rule (case-insensitive POSIX) or None."""
    norm, err = _normalize_repo_rel_path(rel_path)
    if err:
        return f"<invalid-path:{err}>"
    low = norm.lower()
    for rule_raw in protected_paths:
        rule_str = str(rule_raw or "").strip().replace("\\", "/")
        if not rule_str:
            continue
        is_prefix = rule_str.endswith("/")
        rule_norm, rule_err = _normalize_repo_rel_path(rule_str.rstrip("/"))
        if rule_err:
            continue
        rule_low = rule_norm.lower()
        if is_prefix:
            if low == rule_low or low.startswith(rule_low + "/"):
                return rule_norm + "/"
        else:
            if low == rule_low:
                return rule_norm
    return None


def load_policy(policy_path: Path) -> dict[str, Any]:
    raw = json.loads(policy_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Policy file must contain a JSON object: {policy_path}")
    return raw


def _parse_paginated_json_arrays(raw_stdout: str) -> tuple[list[dict[str, Any]] | None, str]:
    """Decode one or more concatenated JSON arrays from `gh api --paginate`."""
    decoder = json.JSONDecoder()
    text = raw_stdout.strip()
    if not text:
        return [], ""
    idx = 0
    length = len(text)
    items: list[dict[str, Any]] = []
    while idx < length:
        while idx < length and text[idx].isspace():
            idx += 1
        if idx >= length:
            break
        try:
            chunk, end_idx = decoder.raw_decode(text, idx)
        except json.JSONDecodeError as exc:
            return None, f"invalid JSON from gh api --paginate: {exc}"
        idx = end_idx
        if isinstance(chunk, list):
            for elem in chunk:
                if not isinstance(elem, dict):
                    return None, f"unexpected non-object PR file entry: {elem!r}"
                items.append(elem)
        else:
            return None, f"expected JSON array page from gh api --paginate, got {type(chunk).__name__}"
    return items, ""


def fetch_pr_files(repo: str, pr_number: int) -> tuple[list[dict[str, Any]] | None, str]:
    cmd = ["gh", "api", "--paginate", f"repos/{repo}/pulls/{pr_number}/files?per_page=100"]
    return _run_gh_json(cmd, "gh api PR files", paginated=True)


def fetch_pr_guardrail_meta(repo: str, pr_number: int) -> tuple[dict[str, Any] | None, str]:
    cmd = ["gh", "pr", "view", str(pr_number), "-R", repo, "--json", GH_PR_GUARDRAIL_FIELDS]
    return _run_gh_json(cmd, "gh pr view (guardrail meta)")


def _extract_label_names(raw_labels: Any) -> list[str]:
    if not isinstance(raw_labels, list):
        return []
    names: list[str] = []
    for entry in raw_labels:
        if isinstance(entry, str) and entry.strip():
            names.append(entry.strip())
        elif isinstance(entry, dict):
            nm = str(entry.get("name") or "").strip()
            if nm:
                names.append(nm)
    return names


def _is_non_negative_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


DEFAULT_ESCALATION_LABEL = "needs-human"
DEFAULT_READY_TO_MERGE_LABEL = "ready-to-merge"
DEFAULT_IN_PROGRESS_LABEL = "autopilot-running"


def resolve_status_labels(policy: dict[str, Any] | None) -> tuple[str, str, str]:
    """Return `(escalation_label, ready_to_merge_label, in_progress_label)` from policy.

    Omitting `in_progress_label` defaults to `autopilot-running`; setting it explicitly to `""` or
    `null` disables adding a running label while stale terminal labels are still cleared. Any
    collision with `escalation_label`, `ready_to_merge_label`, or `block_labels` disables it.
    """
    gate_cfg = policy.get("merge_gate") if isinstance(policy, dict) else None
    am_cfg = gate_cfg.get("auto_merge") if isinstance(gate_cfg, dict) else None
    if not isinstance(am_cfg, dict):
        return DEFAULT_ESCALATION_LABEL, DEFAULT_READY_TO_MERGE_LABEL, DEFAULT_IN_PROGRESS_LABEL
    esc = str(am_cfg.get("escalation_label") or DEFAULT_ESCALATION_LABEL).strip() or DEFAULT_ESCALATION_LABEL
    ready = str(am_cfg.get("ready_to_merge_label") or DEFAULT_READY_TO_MERGE_LABEL).strip() or DEFAULT_READY_TO_MERGE_LABEL
    raw_blk = am_cfg.get("block_labels")
    blk_set = {str(lbl).strip().lower() for lbl in raw_blk if str(lbl).strip()} if isinstance(raw_blk, list) else set()
    if "in_progress_label" in am_cfg:
        raw_ip = am_cfg.get("in_progress_label")
        in_prog = raw_ip.strip() if isinstance(raw_ip, str) else ""
    else:
        in_prog = DEFAULT_IN_PROGRESS_LABEL
    if in_prog and in_prog.lower() in {esc.lower(), ready.lower(), *blk_set}:
        in_prog = ""
    return esc, ready, in_prog


def evaluate_auto_merge_guardrails(
    pr_meta: dict[str, Any],
    pr_files: Sequence[dict[str, Any]] | None,
    policy: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate unattended auto-merge blast-radius, label, fork, and protected-path rails (fail-closed)."""
    blockers: list[str] = []
    manual_confirm_reasons: list[str] = []
    protected_hits: list[str] = []
    label_hits: list[str] = []

    gate_cfg = policy.get("merge_gate") if isinstance(policy, dict) else None
    am_cfg = gate_cfg.get("auto_merge") if isinstance(gate_cfg, dict) else None
    if not isinstance(am_cfg, dict):
        return {
            "ok": False,
            "manual_merge_only": False,
            "dry_run": False,
            "escalation_label": DEFAULT_ESCALATION_LABEL,
            "ready_to_merge_label": DEFAULT_READY_TO_MERGE_LABEL,
            "in_progress_label": DEFAULT_IN_PROGRESS_LABEL,
            "changed_files_count": 0,
            "prod_changed_lines": 0,
            "protected_hits": [],
            "label_hits": [],
            "blockers": ["missing merge_gate.auto_merge policy section (fail-closed)"],
        }

    enabled = am_cfg.get("enabled")
    dry_run = bool(am_cfg.get("dry_run", False))
    escalation_label, ready_to_merge_label, in_progress_label = resolve_status_labels(policy)
    if enabled is not True:
        manual_confirm_reasons.append("auto_merge is disabled in policy")

    default_branch = str(policy.get("default_branch") or "main").strip() or "main"
    base_ref = str(pr_meta.get("baseRefName") or "").strip()
    if base_ref != default_branch:
        blockers.append(f"PR baseRefName is {base_ref!r} (expected {default_branch!r})")

    allow_fork = bool(am_cfg.get("allow_fork_prs", False))
    is_cross = pr_meta.get("isCrossRepository")
    if not isinstance(is_cross, bool):
        blockers.append("missing boolean isCrossRepository metadata (fail-closed)")
    elif is_cross and not allow_fork:
        blockers.append("cross-repository fork PR is blocked from auto-merge")

    raw_block_labels = am_cfg.get("block_labels")
    if not isinstance(raw_block_labels, list):
        blockers.append("invalid auto_merge.block_labels in policy (fail-closed)")
        block_label_set: set[str] = set()
    else:
        block_label_set = {str(lbl).strip().lower() for lbl in raw_block_labels if str(lbl).strip()}

    if not isinstance(pr_meta.get("labels"), list):
        blockers.append("missing labels array in PR metadata (fail-closed)")
    else:
        for nm in _extract_label_names(pr_meta.get("labels")):
            if nm.lower() in block_label_set:
                label_hits.append(nm)
        if label_hits:
            blockers.append(f"blocked by label(s): {', '.join(sorted(set(label_hits)))}")

    max_prod_lines = am_cfg.get("max_prod_changed_lines")
    max_files = am_cfg.get("max_changed_files")
    if not _is_non_negative_int(max_prod_lines):
        blockers.append("invalid auto_merge.max_prod_changed_lines in policy (fail-closed)")
        max_prod_lines = 0
    if not _is_non_negative_int(max_files):
        blockers.append("invalid auto_merge.max_changed_files in policy (fail-closed)")
        max_files = 0

    protected_paths = am_cfg.get("protected_paths")
    if not isinstance(protected_paths, list) or len(protected_paths) == 0:
        blockers.append("missing/empty auto_merge.protected_paths in policy (fail-closed)")
        protected_paths = []

    prod_lines = 0
    files_count = 0
    rel_hits: list[str] = []
    if not isinstance(pr_files, (list, tuple)) or len(pr_files) == 0:
        blockers.append("PR changed file list is missing or empty (fail-closed)")
    else:
        files_count = len(pr_files)
        reported_count = pr_meta.get("changedFiles")
        if reported_count is not None:
            if not _is_non_negative_int(reported_count):
                blockers.append(f"invalid PR changedFiles count: {reported_count!r}")
            elif reported_count > files_count:
                blockers.append(
                    f"truncated PR file list: fetched {files_count} of {reported_count} files (fail-closed)"
                )

        for entry in pr_files:
            if not isinstance(entry, dict):
                blockers.append(f"invalid PR file entry: {entry!r}")
                continue
            fname = entry.get("filename") if "filename" in entry else entry.get("path")
            norm_name, name_err = _normalize_repo_rel_path(fname)
            if name_err:
                blockers.append(f"unsafe PR file path: {name_err}")
                continue

            endpoints = [norm_name]
            prev_raw = entry.get("previous_filename")
            if prev_raw:
                prev_norm, prev_err = _normalize_repo_rel_path(prev_raw)
                if prev_err:
                    blockers.append(f"unsafe PR previous_filename: {prev_err}")
                    continue
                endpoints.append(prev_norm)

            for ep in endpoints:
                hit = matches_protected_path(ep, protected_paths)
                if hit is not None:
                    protected_hits.append(f"{ep} (rule: {hit})")

            additions = entry.get("additions")
            deletions = entry.get("deletions")
            if not _is_non_negative_int(additions) or not _is_non_negative_int(deletions):
                blockers.append(f"missing/invalid line counts for {norm_name} (fail-closed)")
                continue

            is_non_prod = all(is_test_file_path(ep) or is_doc_only_path(ep) for ep in endpoints)
            if not is_non_prod:
                prod_lines += additions + deletions

        if protected_hits:
            uniq_hits = sorted(set(protected_hits))
            manual_confirm_reasons.append(f"touches protected meta-path(s): {', '.join(uniq_hits)}")
        if max_files and files_count > max_files:
            manual_confirm_reasons.append(f"changed files {files_count} exceeds auto-merge cap {max_files}")
        if max_prod_lines and prod_lines > max_prod_lines:
            manual_confirm_reasons.append(f"non-test/doc changed lines {prod_lines} exceeds auto-merge cap {max_prod_lines}")

        rel_guard_ok, rel_hits, rel_blockers = evaluate_feature_pr_release_files(
            pr_files, policy, reported_count=pr_meta.get("changedFiles")
        )
        if not rel_guard_ok:
            blockers.extend(rel_blockers)

    all_blockers = [*blockers, *manual_confirm_reasons]
    return {
        "ok": len(all_blockers) == 0,
        "manual_merge_only": bool(manual_confirm_reasons) and len(blockers) == 0,
        "dry_run": dry_run,
        "escalation_label": escalation_label,
        "ready_to_merge_label": ready_to_merge_label,
        "in_progress_label": in_progress_label,
        "changed_files_count": files_count,
        "prod_changed_lines": prod_lines,
        "protected_hits": sorted(set(protected_hits)),
        "release_file_hits": rel_hits,
        "label_hits": sorted(set(label_hits)),
        "blockers": all_blockers,
    }


def _is_agent_instruction_doc(rel_path: str) -> bool:
    """Return True if path targets an agent instruction/prompt/skill document (fail-closed on unsafe paths)."""
    norm, err = _normalize_repo_rel_path(rel_path)
    if err or not norm:
        return True
    parts = [seg.lower() for seg in norm.split("/")]
    return parts[-1] in _AGENT_INSTRUCTION_DOC_NAMES or any(seg in _AGENT_INSTRUCTION_SEGMENTS for seg in parts[:-1])


def _is_version_sync_pin_path(rel_path: str) -> bool:
    """Return True iff path is a non-executable version-pin data file outside `.github/`."""
    norm, err = _normalize_repo_rel_path(rel_path)
    if err or not norm:
        return False
    low = norm.lower()
    if low == ".github" or low.startswith(".github/") or _is_agent_instruction_doc(norm):
        return False
    name = PurePosixPath(norm).name
    name_low = name.lower()
    if not name or name.endswith(".") or name_low == ".env" or name_low.startswith(".env."):
        return False
    suffix = PurePosixPath(norm).suffix.lower()
    return suffix == "" or suffix in _VERSION_SYNC_PIN_EXTENSIONS


def _protected_paths_from_policy(policy: dict[str, Any]) -> tuple[list[str] | None, str]:
    am_cfg = ((policy.get("merge_gate") or {}).get("auto_merge")) if isinstance(policy, dict) else None
    raw = am_cfg.get("protected_paths") if isinstance(am_cfg, dict) else None
    if not isinstance(raw, list) or len(raw) == 0:
        return None, "missing/empty auto_merge.protected_paths (fail-closed)"
    return raw, ""


def _normalize_exact_policy_paths(
    raw_paths: Any,
    field_name: str,
    *,
    allow_empty: bool = False,
) -> tuple[dict[str, str] | None, str]:
    if not isinstance(raw_paths, list):
        return None, f"{field_name} must be a list"
    if not raw_paths and not allow_empty:
        return None, f"{field_name} missing or empty"
    mapping: dict[str, str] = {}
    for raw in raw_paths:
        if not isinstance(raw, str):
            return None, f"invalid non-string {field_name} entry: {raw!r}"
        stripped = raw.strip()
        if not stripped or stripped.endswith(("/", "\\")):
            return None, f"{field_name} entry must be an exact file path: {raw!r}"
        norm, err = _normalize_repo_rel_path(stripped)
        if err:
            return None, f"invalid {field_name} entry: {err}"
        mapping[norm.lower()] = norm
    return mapping, ""


def _collect_pr_file_endpoints(
    pr_files: Sequence[dict[str, Any]] | None,
    *,
    reported_count: Any = None,
    forbid_statuses: frozenset[str] = frozenset(),
) -> tuple[list[str] | None, str]:
    if not isinstance(pr_files, (list, tuple)) or len(pr_files) == 0:
        return None, "empty PR file list"
    if reported_count is not None:
        if not _is_non_negative_int(reported_count) or reported_count > len(pr_files):
            return None, "truncated or invalid PR changedFiles count"
    endpoints: list[str] = []
    for entry in pr_files:
        if not isinstance(entry, dict):
            return None, "invalid PR file entry"
        status = str(entry.get("status") or "").strip().lower()
        if status and status in forbid_statuses:
            return None, f"forbidden file status {status!r} for fast-track"
        fname = entry.get("filename") if "filename" in entry else entry.get("path")
        norm, err = _normalize_repo_rel_path(fname)
        if err:
            return None, f"unsafe file path: {err}"
        endpoints.append(norm)
        prev_raw = entry.get("previous_filename")
        if prev_raw:
            if "renamed" in forbid_statuses:
                return None, f"renamed file forbidden for fast-track: {norm}"
            prev_norm, prev_err = _normalize_repo_rel_path(prev_raw)
            if prev_err:
                return None, f"unsafe previous_filename: {prev_err}"
            endpoints.append(prev_norm)
    return endpoints, ""


def _format_path_preview(paths: Sequence[str], *, limit: int = 5) -> str:
    uniq = sorted(set(paths))
    head = ", ".join(uniq[:limit])
    return f"{head} (+{len(uniq) - limit} more)" if len(uniq) > limit else head


def _release_allowed_set(policy: dict[str, Any]) -> tuple[set[str] | None, str]:
    rel_cfg = policy.get("release") if isinstance(policy, dict) else None
    raw_allowed = rel_cfg.get("allowed_files") if isinstance(rel_cfg, dict) else None
    if not isinstance(raw_allowed, list) or not raw_allowed:
        return None, "release.allowed_files missing or empty"
    allowed_set: set[str] = set()
    for raw in raw_allowed:
        norm, err = _normalize_repo_rel_path(raw)
        if err:
            return None, f"invalid release.allowed_files entry: {err}"
        allowed_set.add(norm)
    return allowed_set, ""


def resolve_forbid_release_in_feature_pr(policy: dict[str, Any]) -> tuple[bool | None, str]:
    """Return `(enabled, error)` for `release.forbid_in_feature_pr` (defaults to False when omitted; fail-closed on non-bool)."""
    rel_cfg = policy.get("release") if isinstance(policy, dict) else None
    if not isinstance(rel_cfg, dict) or "forbid_in_feature_pr" not in rel_cfg:
        return False, ""
    raw = rel_cfg.get("forbid_in_feature_pr")
    if not isinstance(raw, bool):
        return None, f"invalid release.forbid_in_feature_pr in policy: expected boolean, got {type(raw).__name__} (fail-closed)"
    return raw, ""


def evaluate_feature_pr_release_files(
    pr_files: Sequence[dict[str, Any]] | None,
    policy: dict[str, Any],
    *,
    reported_count: Any = None,
    allow_empty: bool = False,
) -> tuple[bool, list[str], list[str]]:
    """Block non-release PRs from modifying auto-managed release files (`VERSION` / `CHANGELOG.md`) when enabled."""
    enabled, cfg_err = resolve_forbid_release_in_feature_pr(policy)
    if enabled is None:
        return False, [], [cfg_err]
    if not enabled:
        return True, [], []

    allowed_set, allowed_err = _release_allowed_set(policy)
    if allowed_set is None:
        return False, [], [f"{allowed_err} (fail-closed while release.forbid_in_feature_pr=true)"]

    if allow_empty and isinstance(pr_files, (list, tuple)) and len(pr_files) == 0:
        if reported_count is not None and (not _is_non_negative_int(reported_count) or reported_count > 0):
            return False, [], ["truncated or invalid PR changedFiles count"]
        return True, [], []

    endpoints, ep_err = _collect_pr_file_endpoints(pr_files, reported_count=reported_count)
    if endpoints is None:
        return False, [], [ep_err]

    allowed_lower = {p.lower() for p in allowed_set}
    managed_lower = allowed_lower & _MANAGED_RELEASE_FILES
    if not managed_lower:
        managed_lower = set(_MANAGED_RELEASE_FILES)

    hits = sorted({ep for ep in endpoints if ep.lower() in managed_lower})
    if not hits:
        return True, [], []
    if all(ep.lower() in allowed_lower for ep in endpoints):
        return True, [], []

    default_branch = str(policy.get("default_branch") or "main").strip() or "main"
    joined = ", ".join(hits)
    restore = " ".join(hits)
    return (
        False,
        hits,
        [
            f"non-release PR modifies auto-managed release file(s): {joined} "
            f"(managed automatically after merge; restore with `git checkout origin/{default_branch} -- {restore}`)"
        ],
    )


def _collect_git_diff_files(base_ref: str, *, repo_root: Path | None = None) -> tuple[list[dict[str, Any]] | None, str]:
    ref = str(base_ref or "").strip()
    if not ref:
        return None, "missing --base-ref for --check-feature-release-files"
    cmd = ["git", "-c", "core.quotepath=false"]
    if repo_root is not None:
        cmd.extend(["-C", str(repo_root)])
    cmd.extend(["diff", "--name-status", "-z", f"{ref}...HEAD"])
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=DEFAULT_GH_TIMEOUT_SEC, check=False, **_WIN_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return None, f"git diff timed out after {DEFAULT_GH_TIMEOUT_SEC}s"
    except (FileNotFoundError, OSError) as exc:
        return None, f"failed to invoke git diff: {exc}"
    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
        return None, f"git diff {ref}...HEAD failed (rc={proc.returncode}): {err_msg}"
    raw_tokens = proc.stdout.split(b"\x00")
    if raw_tokens and raw_tokens[-1] == b"":
        raw_tokens.pop()
    files: list[dict[str, Any]] = []
    idx = 0
    while idx < len(raw_tokens):
        code = raw_tokens[idx].decode("utf-8", errors="replace").strip()
        idx += 1
        if not code:
            continue
        if code[0] in ("R", "C"):
            if idx + 1 >= len(raw_tokens):
                return None, f"malformed git diff rename record for status {code!r}"
            prev = raw_tokens[idx].decode("utf-8", errors="replace")
            cur = raw_tokens[idx + 1].decode("utf-8", errors="replace")
            idx += 2
            files.append({"status": "renamed" if code[0] == "R" else "copied", "previous_filename": prev, "filename": cur})
        else:
            if idx >= len(raw_tokens):
                return None, f"malformed git diff record for status {code!r}"
            cur = raw_tokens[idx].decode("utf-8", errors="replace")
            idx += 1
            files.append({"status": code.lower(), "filename": cur})
    return files, ""


def is_pure_release_pr(
    pr_files: Sequence[dict[str, Any]] | None,
    policy: dict[str, Any],
    *,
    reported_count: Any = None,
) -> tuple[bool, str]:
    """Return `(True, reason)` iff PR exclusively modifies `release.allowed_files` (with VERSION/CHANGELOG)."""
    am_cfg = ((policy.get("merge_gate") or {}).get("auto_merge")) if isinstance(policy, dict) else None
    if not isinstance(am_cfg, dict) or am_cfg.get("fast_track_release_pr") is not True:
        return False, "fast_track_release_pr disabled"

    allowed_set, allowed_err = _release_allowed_set(policy)
    if allowed_set is None:
        return False, allowed_err

    endpoints, ep_err = _collect_pr_file_endpoints(pr_files, reported_count=reported_count)
    if endpoints is None:
        return False, ep_err

    touched: set[str] = set()
    for ep in endpoints:
        if ep not in allowed_set:
            return False, f"non-release file touched: {ep}"
        touched.add(ep)

    if not (touched & {"VERSION", "CHANGELOG.md"}):
        return False, "missing VERSION or CHANGELOG.md (standalone README edit requires review)"

    return True, f"pure release PR ({', '.join(sorted(touched))})"


def is_pure_doc_pr(
    pr_files: Sequence[dict[str, Any]] | None,
    policy: dict[str, Any],
    *,
    reported_count: Any = None,
) -> tuple[bool, str]:
    """Return `(True, reason)` iff PR modifies only non-protected, non-instruction documentation files."""
    am_cfg = ((policy.get("merge_gate") or {}).get("auto_merge")) if isinstance(policy, dict) else None
    if not isinstance(am_cfg, dict) or am_cfg.get("fast_track_doc_pr") is not True:
        return False, "fast_track_doc_pr disabled"

    protected_paths, prot_err = _protected_paths_from_policy(policy)
    if protected_paths is None:
        return False, prot_err

    endpoints, ep_err = _collect_pr_file_endpoints(pr_files, reported_count=reported_count)
    if endpoints is None:
        return False, ep_err

    for ep in endpoints:
        if matches_protected_path(ep, protected_paths) is not None:
            return False, f"protected path touched: {ep}"
        if _is_agent_instruction_doc(ep):
            return False, f"agent instruction doc requires review: {ep}"
        if not is_doc_only_path(ep):
            return False, f"non-doc file touched: {ep}"

    return True, f"pure doc PR ({_format_path_preview(endpoints)})"


def is_pure_version_sync_pr(
    pr_files: Sequence[dict[str, Any]] | None,
    policy: dict[str, Any],
    *,
    reported_count: Any = None,
) -> tuple[bool, str]:
    """Return `(True, reason)` iff PR updates only declared non-executable version-pin files and doc companions."""
    am_cfg = ((policy.get("merge_gate") or {}).get("auto_merge")) if isinstance(policy, dict) else None
    vs_cfg = am_cfg.get("fast_track_version_sync") if isinstance(am_cfg, dict) else None
    if not isinstance(vs_cfg, dict) or vs_cfg.get("enabled") is not True:
        return False, "fast_track_version_sync disabled"

    protected_paths, prot_err = _protected_paths_from_policy(policy)
    if protected_paths is None:
        return False, prot_err

    req_map, req_err = _normalize_exact_policy_paths(
        vs_cfg.get("required_files"), "fast_track_version_sync.required_files", allow_empty=False
    )
    if req_map is None:
        return False, req_err

    raw_companions = vs_cfg.get("allowed_companion_files")
    if raw_companions is None:
        comp_map: dict[str, str] = {}
    else:
        comp_map_opt, comp_err = _normalize_exact_policy_paths(
            raw_companions, "fast_track_version_sync.allowed_companion_files", allow_empty=True
        )
        if comp_map_opt is None:
            return False, comp_err
        comp_map = comp_map_opt

    for norm in req_map.values():
        if matches_protected_path(norm, protected_paths) is not None:
            return False, f"required_files entry hits protected path: {norm}"
        if not _is_version_sync_pin_path(norm):
            return False, f"required_files entry must be a non-executable version data file: {norm}"

    for norm in comp_map.values():
        if matches_protected_path(norm, protected_paths) is not None:
            return False, f"allowed_companion_files entry hits protected path: {norm}"
        if _is_agent_instruction_doc(norm) or not is_doc_only_path(norm):
            return False, f"allowed_companion_files entry must be a non-instruction doc file: {norm}"

    endpoints, ep_err = _collect_pr_file_endpoints(
        pr_files, reported_count=reported_count, forbid_statuses=frozenset({"removed", "renamed"})
    )
    if endpoints is None:
        return False, ep_err

    hit_required = False
    for ep in endpoints:
        if matches_protected_path(ep, protected_paths) is not None:
            return False, f"protected path touched: {ep}"
        low = ep.lower()
        if low in req_map:
            hit_required = True
        elif low not in comp_map:
            return False, f"non-version-sync file touched: {ep}"

    if not hit_required:
        return False, "missing required version-sync file (companion-only edit requires review)"

    return True, f"pure version-sync PR ({_format_path_preview(endpoints)})"


def evaluate_fast_track(
    pr_files: Sequence[dict[str, Any]] | None,
    policy: dict[str, Any],
    *,
    reported_count: Any = None,
) -> tuple[str, str]:
    """Return `(action, reason)` for the first matched deterministic fast-track lane, or `('', '')`."""
    for action, predicate in (
        ("release-fast-track", is_pure_release_pr),
        ("version-sync-fast-track", is_pure_version_sync_pr),
        ("doc-fast-track", is_pure_doc_pr),
    ):
        matched, reason = predicate(pr_files, policy, reported_count=reported_count)
        if matched:
            return action, reason
    return "", ""


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="确定性 PR 合入门禁检查器")
    parser.add_argument("--repo", default=DEFAULT_REPO, help="GitHub 仓库 owner/name（默认取 GITHUB_REPOSITORY 或 policy.repository）")
    parser.add_argument("--pr", type=int, default=None, help="PR 编号（除 --check-feature-release-files 离线检查外必填）")
    parser.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON 格式结果")
    parser.add_argument("--merge", action="store_true", help="全部门禁通过后执行 Squash 合入并删分支")
    parser.add_argument(
        "--check-feature-release-files",
        action="store_true",
        help="离线模式：仅基于本地 `git diff --name-status -z <base-ref>...HEAD` 校验非纯发版 PR 未夹带 VERSION/CHANGELOG.md",
    )
    parser.add_argument(
        "--base-ref",
        default="",
        help="与 --check-feature-release-files 配合使用的对比基线 ref（默认 origin/<policy.default_branch>）",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="与 --check-feature-release-files 配合使用的目标仓库根目录（默认当前目录）",
    )
    parser.add_argument(
        "--policy",
        type=Path,
        default=None,
        help="可选：加载受信任 main 基线的 .autopilot/policy.json，额外强制执行无人值守自动合入护栏",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="演练模式：即使全部门禁通过且传了 --merge，也仅输出结果而不执行真实合入",
    )
    parser.add_argument(
        "--required-check",
        action="append",
        dest="required_checks",
        default=None,
        help="追加必过检查项名称（可重复指定；始终保留默认 PR Gate (pr-gate)）",
    )
    args = parser.parse_args(argv)

    def _emit_early_block(target_repo: str, err_msg: str) -> int:
        res = {"ok": False, "repo": target_repo, "pr": args.pr, "blockers": [err_msg]}
        if args.as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2), flush=True)
        else:
            suffix = f" ({target_repo})" if target_repo else ""
            print(f"[merge_gate] BLOCKED PR #{args.pr}{suffix}: {err_msg}", file=sys.stderr, flush=True)
        return 1

    policy: dict[str, Any] | None = None
    if args.policy is not None:
        try:
            policy = load_policy(args.policy)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return _emit_early_block(args.repo, f"failed to load policy {args.policy}: {exc}")

    if args.check_feature_release_files:
        if policy is None:
            return _emit_early_block(args.repo, "--check-feature-release-files requires --policy")
        default_branch = str(policy.get("default_branch") or "main").strip() or "main"
        base_ref = str(args.base_ref or f"origin/{default_branch}").strip()
        diff_files, diff_err = _collect_git_diff_files(base_ref, repo_root=args.repo_root)
        if diff_files is None:
            ok, hits, rel_blockers = False, [], [diff_err]
        else:
            ok, hits, rel_blockers = evaluate_feature_pr_release_files(diff_files, policy, allow_empty=True)
        res = {"ok": ok, "base_ref": base_ref, "release_file_hits": hits, "blockers": rel_blockers}
        if args.as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2), flush=True)
        elif ok:
            print(f"[merge_gate] OK feature PR release-file check (base={base_ref}, files={len(diff_files or ())})", flush=True)
        else:
            for b in rel_blockers:
                print(f"[merge_gate] BLOCKED: {b}", file=sys.stderr, flush=True)
        return 0 if ok else 1

    if args.pr is None:
        return _emit_early_block(args.repo, "missing required argument: --pr")

    repo = (args.repo or (str(policy.get("repository") or "") if policy is not None else "")).strip()
    if not repo:
        return _emit_early_block("", "missing repository (--repo, GITHUB_REPOSITORY, or policy.repository)")

    required_reviewers = DEFAULT_REVIEWERS
    if policy is not None:
        rev_cfg = policy.get("review")
        if isinstance(rev_cfg, dict) and str(rev_cfg.get("bot_login") or "").strip():
            required_reviewers = reviewer_logins_for(str(rev_cfg.get("bot_login")))

    pr_data, err = fetch_pr_data(repo, args.pr)
    if pr_data is None:
        return _emit_early_block(repo, err)

    req_checks = _merge_required_checks(args.required_checks)
    verdict = evaluate_merge_gate(
        pr_data,
        required_reviewers=required_reviewers,
        required_checks=req_checks,
    )
    verdict["repo"] = repo
    verdict["pr"] = args.pr

    effective_dry_run = bool(args.dry_run)
    if policy is not None:
        if has_guardrail_fields(pr_data):
            meta, meta_err = pr_data, ""
        else:
            meta, meta_err = fetch_pr_guardrail_meta(repo, args.pr)
        files, files_err = fetch_pr_files(repo, args.pr)
        if meta is None or files is None:
            verdict["ok"] = False
            if meta_err:
                verdict["blockers"].append(meta_err)
            if files_err:
                verdict["blockers"].append(files_err)
        else:
            guard = evaluate_auto_merge_guardrails(meta, files, policy)
            verdict["guardrails"] = guard
            effective_dry_run = effective_dry_run or bool(guard["dry_run"])
            if not guard["ok"]:
                verdict["ok"] = False
                verdict["blockers"].extend(guard["blockers"])

    if args.merge:
        if verdict["ok"]:
            if effective_dry_run:
                verdict["merged"] = False
                verdict["dry_run"] = True
                verdict["would_merge"] = True
            else:
                merged, merge_msg = execute_squash_merge(repo, args.pr, str(verdict["head_ref_oid"]))
                verdict["merged"] = merged
                if merge_msg:
                    verdict["merge_output"] = merge_msg
                if not merged:
                    verdict["ok"] = False
                    verdict["blockers"].append(merge_msg)
        else:
            verdict["merged"] = False
            if effective_dry_run:
                verdict["dry_run"] = True
                verdict["would_merge"] = False

    if args.as_json:
        print(json.dumps(verdict, ensure_ascii=False, indent=2), flush=True)
    else:
        if verdict["ok"]:
            if verdict.get("dry_run") and verdict.get("would_merge"):
                action = "DRY-RUN-READY"
            elif verdict.get("merged"):
                action = "MERGED"
            else:
                action = "READY"
            print(
                f"[merge_gate] {action} PR #{args.pr} head={verdict['head_ref_oid'][:12]} "
                f"checks={verdict['checks_passed']}/{verdict['checks_total']}",
                flush=True,
            )
        else:
            print(f"[merge_gate] BLOCKED PR #{args.pr} ({repo}):", file=sys.stderr, flush=True)
            for b in verdict["blockers"]:
                print(f"  - {b}", file=sys.stderr, flush=True)

    return 0 if verdict["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
