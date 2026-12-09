#!/usr/bin/env python3
"""Fail-closed post-merge remote & local branch/worktree cleanup (pure stdlib).

Invoked from trusted `main` by `.github/workflows/release-sync.yml` after
`release-sync` commits `CHANGELOG.md` / `VERSION` / `README.md` and tags:

1. `--delete-remote-only` (Linux `release-sync` job safety net):
   Verifies the merged PR is same-repo (`head.repo.full_name == repo`), not the
   default branch, and that the live remote ref OID still strictly equals
   `pull_request.head.sha` before issuing `DELETE /git/refs/heads/<ref>`
   (complementing GitHub's native `delete_branch_on_merge`).
2. `--local-repo <path>` (self-hosted local sync job, opted in via repo variable
   `AUTOPILOT_LOCAL_REPO_ROOT`):
   - Validates `<path>` is not a symlink and its `origin` remote URL strictly
     matches `policy.repository`.
   - With `--sync-local`, delegates to `scripts/sync_local.py` (`ff-only-safe`,
     never `stash`/`reset`/`checkout`/`merge`/`--force`).
   - Removes a local branch (and its linked git worktree, if any) ONLY when all
     proofs pass:
       a) branch != `default_branch` and not checked out in primary worktree;
       b) zero OPEN same-repo PRs exist for `owner:<branch>`;
       c) at least one MERGED same-repo PR targeting `default_branch` matches
          the local branch's exact `head.sha`;
       d) any linked worktree is unlocked, non-symlink, shares the repo's
          `--git-common-dir`, has no in-progress Git ops (including detached
          rebase/bisect operations referencing `<branch>`), has zero
          staged/unstaged/untracked/ignored files
          (`--porcelain=v1 -z --untracked-files=all --ignored=matching`),
          and passes non-force `git worktree remove`;
       e) branch ref is deleted with atomic CAS `git update-ref -d refs/heads/<br> <oid>`.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
_WIN_NO_WINDOW: dict[str, object] = {"startupinfo": subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=subprocess.SW_HIDE)} if hasattr(subprocess, "STARTF_USESHOWWINDOW") else {}
import sys
from typing import Any, Callable, Sequence
import urllib.error
import urllib.parse
import urllib.request

CI_DIR = Path(__file__).resolve().parent
TOOLS_DIR = CI_DIR.parent
REPO_ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import sync_local  # noqa: E402

GITHUB_API_ROOT = "https://api.github.com"
REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SCP_GITHUB_RE = re.compile(
    r"^[^@/\s]+@github\.com:([A-Za-z0-9._-]+/[A-Za-z0-9._-]+?)(?:\.git)?/?$",
    re.IGNORECASE,
)
PR_PAGE_SIZE = 100
MAX_PR_PAGES = 3
IN_PROGRESS_STATE_FILES = sync_local.IN_PROGRESS_GIT_STATE_FILES
_git_env = sync_local._git_env

ApiRequester = Callable[[str, str, str], tuple[int, Any, str]]


@dataclass(frozen=True)
class WorktreeEntry:
    path: str
    head: str = ""
    branch: str = ""
    bare: bool = False
    detached: bool = False
    locked: bool = False
    prunable: bool = False


def _run_git(
    args: Sequence[str],
    *,
    cwd: Path,
    timeout: int = 60,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        check=False,
        timeout=timeout,
        env=_git_env(),
        **_WIN_NO_WINDOW
    )


def _norm_path(path: Path | str) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _is_same_or_nested(a: Path, b: Path) -> bool:
    na = _norm_path(a)
    nb = _norm_path(b)
    if na == nb:
        return True
    try:
        common = os.path.commonpath([na, nb])
    except ValueError:
        return False
    return common in (na, nb)


def remote_url_matches_repo(url: str, repo: str) -> bool:
    """Return True iff `url` strictly points to GitHub `owner/name` == `repo`."""
    raw = str(url or "").strip()
    target = str(repo or "").strip().lower()
    if not raw or not REPO_SLUG_RE.fullmatch(target):
        return False
    m_scp = SCP_GITHUB_RE.fullmatch(raw)
    if m_scp:
        return m_scp.group(1).lower() == target
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme.lower() not in ("https", "http", "ssh"):
        return False
    if (parsed.hostname or "").lower() != "github.com":
        return False
    if parsed.port is not None or parsed.query or parsed.fragment:
        return False
    slug = parsed.path.strip("/")
    if slug.lower().endswith(".git"):
        slug = slug[:-4]
    return slug.lower() == target


def github_request_json(
    method: str,
    path: str,
    token: str,
    *,
    timeout: int = 30,
) -> tuple[int, Any, str]:
    """Perform a GitHub REST API request returning `(status, json_body_or_none, error_text)`."""
    if not token:
        return 0, None, "GITHUB_TOKEN is required for GitHub API requests"
    url = path if path.startswith("https://") else GITHUB_API_ROOT + path
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "pr-autopilot-branch-cleanup/1",
        },
        method=method.upper(),
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            body = json.loads(raw) if raw else None
            return int(resp.status), body, ""
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()[:300]
        return int(exc.code), None, detail
    except (urllib.error.URLError, ValueError, OSError) as exc:
        return 0, None, str(exc)[:300]


def _load_cleanup_policy(policy_path: Path, repo_override: str = "") -> tuple[dict[str, Any] | None, str]:
    try:
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"failed to load policy: {exc}"
    if not isinstance(policy, dict):
        return None, "policy must be a JSON object"
    repo = (repo_override or str(policy.get("repository") or "")).strip()
    if not REPO_SLUG_RE.fullmatch(repo):
        return None, f"invalid repository slug: {repo!r}"
    default_branch = str(policy.get("default_branch") or "main").strip() or "main"
    rel_cfg = policy.get("release")
    if rel_cfg is None:
        rel_cfg = {}
    if not isinstance(rel_cfg, dict):
        return None, "policy.release must be a JSON object"
    enabled = rel_cfg.get("auto_cleanup_merged_branches", True)
    if not isinstance(enabled, bool):
        return None, f"invalid release.auto_cleanup_merged_branches: {enabled!r} (expected boolean)"
    return {
        "repo": repo,
        "default_branch": default_branch,
        "enabled": enabled,
    }, ""


def _pr_head_repo_full_name(pr_obj: dict[str, Any]) -> str:
    head = pr_obj.get("head")
    if not isinstance(head, dict):
        return ""
    head_repo = head.get("repo")
    if not isinstance(head_repo, dict):
        return ""
    return str(head_repo.get("full_name") or "").strip()


def _is_same_repo_pr_for_branch(pr_obj: Any, repo: str, branch: str) -> bool:
    if not isinstance(pr_obj, dict):
        return False
    head = pr_obj.get("head")
    if not isinstance(head, dict):
        return False
    if str(head.get("ref") or "") != branch:
        return False
    return _pr_head_repo_full_name(pr_obj).lower() == repo.lower()


def _is_merged_pr_matching_sha(
    pr_obj: Any,
    *,
    repo: str,
    branch: str,
    default_branch: str,
    expected_sha: str,
) -> int | None:
    if not _is_same_repo_pr_for_branch(pr_obj, repo, branch):
        return None
    if "merged" in pr_obj and pr_obj.get("merged") is not True:
        return None
    merged_at = pr_obj.get("merged_at")
    if not isinstance(merged_at, str) or not merged_at.strip():
        return None
    base = pr_obj.get("base")
    if not isinstance(base, dict) or str(base.get("ref") or "") != default_branch:
        return None
    head_sha = str((pr_obj.get("head") or {}).get("sha") or "").strip().lower()
    if not SHA_RE.fullmatch(head_sha) or head_sha != expected_sha.lower():
        return None
    num = pr_obj.get("number")
    if isinstance(num, int) and not isinstance(num, bool) and num >= 1:
        return num
    return None


def delete_remote_merged_branch(
    *,
    policy_path: Path,
    event_data: dict[str, Any] | None,
    token: str,
    dry_run: bool = False,
    repo_override: str = "",
    api_request: ApiRequester = github_request_json,
) -> tuple[int, dict[str, Any]]:
    """Safety-net remote branch cleanup after merge, guarded by exact head SHA."""
    cfg, cfg_err = _load_cleanup_policy(policy_path, repo_override=repo_override)
    if cfg_err or cfg is None:
        return 1, {"ok": False, "mode": "remote", "status": "error", "reason": cfg_err}
    if not cfg["enabled"]:
        return 0, {"ok": True, "mode": "remote", "status": "skipped", "reason": "disabled-by-policy"}

    pr_obj = (event_data or {}).get("pull_request")
    if not isinstance(pr_obj, dict):
        return 0, {"ok": True, "mode": "remote", "status": "skipped", "reason": "no pull_request payload"}
    if pr_obj.get("merged") is not True or not str(pr_obj.get("merged_at") or "").strip():
        return 0, {"ok": True, "mode": "remote", "status": "skipped", "reason": "pull request is not merged"}

    repo = cfg["repo"]
    default_branch = cfg["default_branch"]
    base_ref = str(((pr_obj.get("base") or {}).get("ref")) or "").strip()
    if base_ref != default_branch:
        return 0, {"ok": True, "mode": "remote", "status": "skipped", "reason": f"base.ref={base_ref!r} != {default_branch!r}"}

    head = pr_obj.get("head") if isinstance(pr_obj.get("head"), dict) else {}
    head_ref = str(head.get("ref") or "").strip()
    head_sha = str(head.get("sha") or "").strip().lower()
    if not head_ref or head_ref == default_branch:
        return 0, {"ok": True, "mode": "remote", "status": "skipped", "reason": "ref is empty or default branch"}
    if _pr_head_repo_full_name(pr_obj).lower() != repo.lower():
        return 0, {"ok": True, "mode": "remote", "status": "skipped", "branch": head_ref, "reason": "fork-or-unknown-head-repo"}
    if not SHA_RE.fullmatch(head_sha):
        return 0, {"ok": True, "mode": "remote", "status": "skipped", "branch": head_ref, "reason": "invalid-head-sha"}

    encoded_ref = urllib.parse.quote(head_ref, safe="/")
    status_get, ref_body, err_get = api_request("GET", f"/repos/{repo}/git/ref/heads/{encoded_ref}", token)
    if status_get == 404:
        return 0, {"ok": True, "mode": "remote", "status": "already-deleted", "branch": head_ref}
    if status_get != 200:
        msg = f"GET remote ref heads/{head_ref} failed ({status_get}): {err_get}"
        return 0, {"ok": True, "mode": "remote", "status": "warning", "branch": head_ref, "warnings": [msg]}

    target_full_ref = f"refs/heads/{head_ref}"
    exact_ref = _extract_exact_ref(ref_body, target_full_ref)
    if exact_ref is None:
        return 0, {"ok": True, "mode": "remote", "status": "already-deleted", "branch": head_ref}

    remote_sha = str(((exact_ref.get("object") or {}).get("sha")) or "").strip().lower()
    if remote_sha != head_sha:
        return 0, {
            "ok": True,
            "mode": "remote",
            "status": "skipped",
            "branch": head_ref,
            "reason": f"remote-sha-mismatch ({remote_sha[:12]} != {head_sha[:12]})",
        }
    if dry_run:
        return 0, {"ok": True, "mode": "remote", "status": "dry-run", "branch": head_ref, "head_sha": head_sha}

    status_del, _, err_del = api_request("DELETE", f"/repos/{repo}/git/refs/heads/{encoded_ref}", token)
    if status_del in (200, 204):
        return 0, {"ok": True, "mode": "remote", "status": "deleted", "branch": head_ref, "head_sha": head_sha}
    if status_del == 404:
        return 0, {"ok": True, "mode": "remote", "status": "already-deleted", "branch": head_ref}
    if status_del == 422:
        re_status, re_body, re_err = api_request("GET", f"/repos/{repo}/git/ref/heads/{encoded_ref}", token)
        if re_status == 404 or (re_status == 200 and _extract_exact_ref(re_body, target_full_ref) is None):
            return 0, {"ok": True, "mode": "remote", "status": "already-deleted", "branch": head_ref}
        msg = (
            f"DELETE remote ref heads/{head_ref} returned 422 ({err_del}) "
            f"and ref remained present or unverifiable (recheck={re_status}: {re_err})"
        )
        return 0, {"ok": True, "mode": "remote", "status": "warning", "branch": head_ref, "warnings": [msg]}
    msg = f"DELETE remote ref heads/{head_ref} failed ({status_del}): {err_del}"
    return 0, {"ok": True, "mode": "remote", "status": "warning", "branch": head_ref, "warnings": [msg]}


def _extract_exact_ref(ref_body: Any, target_full_ref: str) -> dict[str, Any] | None:
    if isinstance(ref_body, dict) and ref_body.get("ref") == target_full_ref:
        return ref_body
    if isinstance(ref_body, list):
        # GitHub returns a prefix-match array when the exact ref no longer exists.
        for entry in ref_body:
            if isinstance(entry, dict) and entry.get("ref") == target_full_ref:
                return entry
    return None


def parse_worktree_porcelain_z(raw: bytes) -> list[WorktreeEntry]:
    """Parse `git worktree list --porcelain -z` into `WorktreeEntry` objects."""
    entries: list[WorktreeEntry] = []
    cur: dict[str, Any] = {}

    def _flush() -> None:
        if cur.get("path"):
            entries.append(
                WorktreeEntry(
                    path=cur["path"],
                    head=cur.get("head", ""),
                    branch=cur.get("branch", ""),
                    bare=bool(cur.get("bare", False)),
                    detached=bool(cur.get("detached", False)),
                    locked=bool(cur.get("locked", False)),
                    prunable=bool(cur.get("prunable", False)),
                )
            )
        cur.clear()

    for token in raw.split(b"\x00"):
        if not token:
            _flush()
            continue
        text = token.decode("utf-8", errors="surrogateescape")
        if text.startswith("worktree "):
            _flush()
            cur["path"] = text[len("worktree "):]
        elif text.startswith("HEAD "):
            cur["head"] = text[len("HEAD "):].strip().lower()
        elif text.startswith("branch "):
            ref = text[len("branch "):].strip()
            if ref.startswith("refs/heads/"):
                cur["branch"] = ref[len("refs/heads/"):]
        elif text == "bare":
            cur["bare"] = True
        elif text == "detached":
            cur["detached"] = True
        elif text == "locked" or text.startswith("locked "):
            cur["locked"] = True
        elif text == "prunable" or text.startswith("prunable "):
            cur["prunable"] = True
    _flush()
    return entries


def _list_local_branches(repo_root: Path) -> list[tuple[str, str]]:
    proc = _run_git(
        ["for-each-ref", "--format=%(refname:short)%00%(objectname)", "refs/heads/"],
        cwd=repo_root,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git for-each-ref failed: {err}")
    out: list[tuple[str, str]] = []
    for raw_line in proc.stdout.splitlines():
        if b"\x00" not in raw_line:
            continue
        br_b, oid_b = raw_line.split(b"\x00", 1)
        br = br_b.decode("utf-8", errors="strict")
        oid = oid_b.decode("ascii", errors="strict").strip().lower()
        if br and SHA_RE.fullmatch(oid):
            out.append((br, oid))
    return out


def _resolve_git_common_dir(cwd: Path) -> str:
    proc = _run_git(["rev-parse", "--git-common-dir"], cwd=cwd)
    if proc.returncode != 0:
        return ""
    raw = proc.stdout.decode("utf-8", errors="replace").strip()
    if not raw:
        return ""
    p = Path(raw)
    if not p.is_absolute():
        p = cwd / p
    return _norm_path(p)


def _has_in_progress_ops(cwd: Path) -> list[str]:
    try:
        return sync_local._detect_in_progress_ops(cwd, fail_closed=True)
    except sync_local.SyncLocalError:
        return ["check-failed:git-error"]


def _format_sync_receipt(sync_receipt: dict[str, Any] | None) -> dict[str, Any] | None:
    if sync_receipt is None:
        return None
    return {
        "ok": bool(sync_receipt.get("ok")),
        "sync_mode": sync_receipt.get("sync_mode"),
        "local_version": sync_receipt.get("local_version"),
        "local_head": (sync_receipt.get("local_head") or "")[:12],
        "skipped": bool(sync_receipt.get("skipped", False)),
        "message": sync_receipt.get("message") or sync_receipt.get("error") or "",
    }


def _collect_in_progress_op_branches(common_dir: Path) -> dict[str, str]:
    """Scan main & all linked worktree admin dirs for branches under active rebase/bisect.

    During a conflicted rebase or bisect, Git detaches HEAD in the worktree so
    `git worktree list --porcelain` omits `branch refs/heads/...`. Reading
    `rebase-merge/head-name`, `rebase-apply/head-name`, and `BISECT_START`
    directly under `<git-common-dir>` protects those branch refs even when
    detached or when the linked worktree path is temporarily unavailable.
    """
    git_dirs: list[Path] = [common_dir]
    wt_admin = common_dir / "worktrees"
    if wt_admin.is_dir():
        for child in sorted(wt_admin.iterdir()):
            if child.is_dir():
                git_dirs.append(child)

    in_use: dict[str, str] = {}
    for gdir in git_dirs:
        for rel_file, op_label in (
            ("rebase-merge/head-name", "rebase-merge"),
            ("rebase-apply/head-name", "rebase-apply"),
            ("BISECT_START", "bisect"),
        ):
            state_file = gdir / rel_file
            if not state_file.is_file():
                continue
            raw = state_file.read_text(encoding="utf-8", errors="strict").strip()
            if op_label == "bisect":
                if raw.startswith("refs/heads/"):
                    br = raw[len("refs/heads/"):]
                elif raw and raw != "detached HEAD" and not SHA_RE.fullmatch(raw.lower()):
                    br = raw
                else:
                    br = ""
            else:
                br = raw[len("refs/heads/"):] if raw.startswith("refs/heads/") else ""
            if br:
                in_use.setdefault(br, op_label)
    return in_use


def check_branch_merged_exact(
    *,
    branch: str,
    local_oid: str,
    repo: str,
    default_branch: str,
    token: str,
    event_pr: dict[str, Any] | None,
    api_request: ApiRequester,
) -> tuple[bool, str, int | None]:
    """Return `(eligible, reason, matched_pr_num)` for a local branch & exact SHA.

    Always performs a live open-PR check via GitHub REST API before accepting
    `event_pr` as eventual-consistency fallback evidence for the merged SHA.
    """
    if not token:
        return False, "missing-token-for-open-pr-check", None

    owner = repo.split("/", 1)[0]
    matched_pr: int | None = None
    encoded_head = urllib.parse.quote(f"{owner}:{branch}", safe="")
    truncated = False
    for page in range(1, MAX_PR_PAGES + 1):
        path = (
            f"/repos/{repo}/pulls?state=all&head={encoded_head}"
            f"&sort=updated&direction=desc&per_page={PR_PAGE_SIZE}&page={page}"
        )
        status, body, err = api_request("GET", path, token)
        if status != 200 or not isinstance(body, list):
            return False, f"api-error({status}): {err}", None
        for item in body:
            if not _is_same_repo_pr_for_branch(item, repo, branch):
                continue
            if str(item.get("state") or "").lower() == "open":
                return False, f"open-pr-active:#{item.get('number')}", None
            if matched_pr is None:
                matched_pr = _is_merged_pr_matching_sha(
                    item,
                    repo=repo,
                    branch=branch,
                    default_branch=default_branch,
                    expected_sha=local_oid,
                )
        if len(body) < PR_PAGE_SIZE:
            break
        if page == MAX_PR_PAGES:
            truncated = True
    if truncated:
        return False, "pr-history-truncated", None

    if matched_pr is None and isinstance(event_pr, dict):
        matched_pr = _is_merged_pr_matching_sha(
            event_pr,
            repo=repo,
            branch=branch,
            default_branch=default_branch,
            expected_sha=local_oid,
        )

    if matched_pr is None:
        return False, "no-matching-merged-pr", None
    return True, f"merged-pr:#{matched_pr}", matched_pr


def cleanup_local_merged_branches(
    *,
    local_repo: Path,
    policy_path: Path,
    event_data: dict[str, Any] | None = None,
    token: str = "",
    remote: str = "origin",
    run_sync_local: bool = True,
    dry_run: bool = False,
    repo_override: str = "",
    api_request: ApiRequester = github_request_json,
    sync_fn: Callable[..., dict[str, Any]] = sync_local.sync_local_repo,
) -> tuple[int, dict[str, Any]]:
    """Safely ff-only sync `local_repo` and remove exact-SHA merged branches/worktrees."""
    cfg, cfg_err = _load_cleanup_policy(policy_path, repo_override=repo_override)
    if cfg_err or cfg is None:
        return 1, {"ok": False, "mode": "local", "status": "error", "reason": cfg_err}
    cleanup_enabled = bool(cfg["enabled"])
    if not cleanup_enabled and not run_sync_local:
        return 0, {"ok": True, "mode": "local", "status": "skipped", "reason": "disabled-by-policy"}

    if not local_repo.exists():
        return 0, {
            "ok": True,
            "mode": "local",
            "status": "skipped",
            "local_repo": str(local_repo),
            "reason": "local-repo-path-not-found",
        }
    if local_repo.is_symlink() or not local_repo.is_dir():
        return 1, {
            "ok": False,
            "mode": "local",
            "status": "error",
            "local_repo": str(local_repo),
            "reason": "local repo path must be a real non-symlink directory",
        }

    repo = cfg["repo"]
    default_branch = cfg["default_branch"]

    top_proc = _run_git(["rev-parse", "--show-toplevel"], cwd=local_repo)
    if top_proc.returncode != 0:
        return 1, {
            "ok": False,
            "mode": "local",
            "status": "error",
            "local_repo": str(local_repo),
            "reason": "local repo path is not a valid git repository",
        }
    repo_root = Path(top_proc.stdout.decode("utf-8", errors="strict").strip())
    if _norm_path(repo_root) != _norm_path(local_repo):
        return 1, {
            "ok": False,
            "mode": "local",
            "status": "error",
            "local_repo": str(local_repo),
            "reason": f"local repo path is not git toplevel ({repo_root})",
        }

    url_proc = _run_git(["remote", "get-url", remote], cwd=repo_root)
    remote_url = url_proc.stdout.decode("utf-8", errors="replace").strip() if url_proc.returncode == 0 else ""
    if not remote_url_matches_repo(remote_url, repo):
        return 1, {
            "ok": False,
            "mode": "local",
            "status": "error",
            "local_repo": str(repo_root),
            "reason": f"remote {remote!r} URL {remote_url!r} does not match policy repository {repo!r}",
        }

    event_pr = (event_data or {}).get("pull_request")
    if not isinstance(event_pr, dict):
        event_pr = None
    if cleanup_enabled and not token:
        return 1, {
            "ok": False,
            "mode": "local",
            "status": "error",
            "reason": "GITHUB_TOKEN is required for live open-PR verification before local branch cleanup",
        }

    warnings: list[str] = []
    sync_receipt: dict[str, Any] | None = None
    if run_sync_local and not dry_run:
        sync_receipt = sync_fn(str(repo_root), remote=remote, branch=default_branch)
        if not sync_receipt.get("ok"):
            warnings.append(f"sync_local warning: {sync_receipt.get('error') or sync_receipt.get('message')}")
    if not cleanup_enabled:
        return 0, {
            "ok": True,
            "mode": "local",
            "status": "completed-with-warnings" if warnings else ("dry-run" if dry_run else "synced-only"),
            "local_repo": str(repo_root),
            "reason": "branch-cleanup-disabled-by-policy",
            "sync_local": _format_sync_receipt(sync_receipt),
            "removed": [],
            "would_remove": [],
            "skipped": [],
            "warnings": warnings,
        }

    wt_proc = _run_git(["worktree", "list", "--porcelain", "-z"], cwd=repo_root)
    if wt_proc.returncode != 0:
        err = wt_proc.stderr.decode("utf-8", errors="replace").strip()
        return 1, {"ok": False, "mode": "local", "status": "error", "reason": f"git worktree list failed: {err}"}
    worktrees = parse_worktree_porcelain_z(wt_proc.stdout)
    primary_norm = _norm_path(repo_root)
    common_dir_norm = _resolve_git_common_dir(repo_root)
    if not common_dir_norm:
        return 1, {"ok": False, "mode": "local", "status": "error", "reason": "failed to resolve --git-common-dir"}
    try:
        op_branches = _collect_in_progress_op_branches(Path(common_dir_norm))
    except (OSError, UnicodeDecodeError) as exc:
        return 1, {"ok": False, "mode": "local", "status": "error", "reason": f"failed to inspect in-progress worktree ops: {exc}"}

    wt_by_branch: dict[str, list[WorktreeEntry]] = {}
    for entry in worktrees:
        if entry.branch:
            wt_by_branch.setdefault(entry.branch, []).append(entry)
    main_wt_norm = _norm_path(worktrees[0].path) if worktrees else primary_norm

    try:
        local_branches = _list_local_branches(repo_root)
    except (RuntimeError, UnicodeDecodeError) as exc:
        return 1, {"ok": False, "mode": "local", "status": "error", "reason": str(exc)}

    removed: list[dict[str, Any]] = []
    would_remove: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    runner_cwd = Path.cwd()

    for br, local_oid in local_branches:
        if br == default_branch:
            continue
        active_op = op_branches.get(br)
        if active_op:
            skipped.append({"branch": br, "sha": local_oid[:12], "reason": f"in-progress-branch-op:{active_op}"})
            continue
        attached = wt_by_branch.get(br, [])
        if len(attached) > 1:
            skipped.append({"branch": br, "sha": local_oid[:12], "reason": "multiple-worktrees"})
            continue
        wt_entry = attached[0] if attached else None
        if wt_entry is not None and _norm_path(wt_entry.path) in (primary_norm, main_wt_norm):
            skipped.append({"branch": br, "sha": local_oid[:12], "reason": "checked-out-in-primary-worktree"})
            continue

        eligible, match_reason, matched_pr = check_branch_merged_exact(
            branch=br,
            local_oid=local_oid,
            repo=repo,
            default_branch=default_branch,
            token=token,
            event_pr=event_pr,
            api_request=api_request,
        )
        if not eligible:
            skipped.append({"branch": br, "sha": local_oid[:12], "reason": match_reason})
            if match_reason.startswith("api-error("):
                warnings.append(f"branch {br}: {match_reason}")
            continue

        wt_path_obj: Path | None = None
        if wt_entry is not None:
            if wt_entry.locked:
                skipped.append({"branch": br, "pr": matched_pr, "worktree": wt_entry.path, "reason": "worktree-locked"})
                continue
            if wt_entry.prunable:
                skipped.append({"branch": br, "pr": matched_pr, "worktree": wt_entry.path, "reason": "worktree-prunable"})
                continue
            cand = Path(wt_entry.path)
            if cand.is_symlink() or not cand.exists() or not cand.is_dir():
                skipped.append({"branch": br, "pr": matched_pr, "worktree": wt_entry.path, "reason": "worktree-missing-or-symlink"})
                continue
            if _is_same_or_nested(cand, repo_root) or _is_same_or_nested(cand, runner_cwd):
                skipped.append({"branch": br, "pr": matched_pr, "worktree": wt_entry.path, "reason": "worktree-overlaps-protected-dir"})
                continue
            if _resolve_git_common_dir(cand) != common_dir_norm:
                skipped.append({"branch": br, "pr": matched_pr, "worktree": wt_entry.path, "reason": "worktree-common-dir-mismatch"})
                continue
            ops = _has_in_progress_ops(cand)
            if ops:
                skipped.append({"branch": br, "pr": matched_pr, "worktree": wt_entry.path, "reason": f"in-progress-ops:{','.join(ops)}"})
                continue
            sym_proc = _run_git(["rev-parse", "--symbolic-full-name", "HEAD"], cwd=cand)
            head_proc = _run_git(["rev-parse", "HEAD"], cwd=cand)
            if (
                sym_proc.returncode != 0
                or head_proc.returncode != 0
                or sym_proc.stdout.decode("utf-8", errors="replace").strip() != f"refs/heads/{br}"
                or head_proc.stdout.decode("ascii", errors="replace").strip().lower() != local_oid
            ):
                skipped.append({"branch": br, "pr": matched_pr, "worktree": wt_entry.path, "reason": "worktree-head-changed"})
                continue
            st_proc = _run_git(
                ["status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching"],
                cwd=cand,
            )
            if st_proc.returncode != 0 or bool(st_proc.stdout):
                reason = "worktree-status-failed" if st_proc.returncode != 0 else "dirty-or-ignored-worktree"
                skipped.append({"branch": br, "pr": matched_pr, "worktree": wt_entry.path, "reason": reason})
                continue
            wt_path_obj = cand

        rec: dict[str, Any] = {
            "branch": br,
            "pr": matched_pr,
            "sha": local_oid[:12],
            "worktree": str(wt_path_obj) if wt_path_obj is not None else None,
        }
        if dry_run:
            would_remove.append(rec)
            continue

        if wt_path_obj is not None:
            wt_abs = str(wt_path_obj.resolve())
            if wt_abs.startswith("-"):
                skipped.append({**rec, "reason": "unsafe-worktree-path"})
                continue
            rm_proc = _run_git(["worktree", "remove", wt_abs], cwd=repo_root, timeout=120)
            if rm_proc.returncode != 0:
                detail = rm_proc.stderr.decode("utf-8", errors="replace").strip()[:240]
                msg = f"worktree-remove-failed: {detail}"
                skipped.append({**rec, "reason": msg})
                warnings.append(f"branch {br}: {msg}")
                continue

        # Atomic compare-and-swap deletion prevents removing a ref if a new commit raced in.
        del_proc = _run_git(["update-ref", "-d", f"refs/heads/{br}", local_oid], cwd=repo_root)
        if del_proc.returncode != 0:
            detail = del_proc.stderr.decode("utf-8", errors="replace").strip()[:240]
            msg = f"ref-delete-cas-failed: {detail}"
            skipped.append({**rec, "reason": msg})
            warnings.append(f"branch {br}: {msg}")
            continue
        removed.append(rec)

    if dry_run:
        status = "dry-run"
    elif warnings:
        status = "completed-with-warnings"
    elif removed:
        status = "cleaned"
    else:
        status = "noop"

    return 0, {
        "ok": True,
        "mode": "local",
        "status": status,
        "local_repo": str(repo_root),
        "sync_local": _format_sync_receipt(sync_receipt),
        "removed": removed,
        "would_remove": would_remove,
        "skipped": skipped,
        "warnings": warnings,
    }


def _write_step_summary(result: dict[str, Any]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    mode = result.get("mode", "unknown")
    title = "Remote Branch Cleanup" if mode == "remote" else "Local Main Sync & Branch Cleanup"
    lines = [f"## {title}", "", f"- **Status**: `{result.get('status', 'unknown')}`"]
    if result.get("branch"):
        lines.append(f"- **Branch**: `{result['branch']}`")
    if result.get("reason"):
        lines.append(f"- **Reason**: {result['reason']}")
    sync_info = result.get("sync_local")
    if isinstance(sync_info, dict):
        lines.append(
            f"- **Local Main Sync**: `{sync_info.get('sync_mode')}` "
            f"(version `{sync_info.get('local_version') or '-'}`, head `{sync_info.get('local_head') or '-'}`)"
        )
    for label, key in (("Removed Merged Branches", "removed"), ("Would Remove (Dry Run)", "would_remove")):
        items = result.get(key) or []
        if items:
            lines.append(f"- **{label}**:")
            for it in items:
                wt_note = f" (worktree `{it['worktree']}`)" if it.get("worktree") else ""
                lines.append(f"  - `{it['branch']}` (`{it['sha']}`, PR `#{it.get('pr')}`){wt_note}")
    skipped = result.get("skipped") or []
    if skipped:
        lines.append(f"- **Preserved / Skipped Branches**: {len(skipped)}")
        for it in skipped[:15]:
            lines.append(f"  - `{it['branch']}`: {it.get('reason')}")
    try:
        with open(summary_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(lines) + "\n")
    except OSError:
        pass


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fail-closed post-merge remote/local branch & worktree cleanup")
    parser.add_argument("--policy", type=Path, default=REPO_ROOT / ".autopilot" / "policy.json", help="Trusted .autopilot/policy.json")
    parser.add_argument("--event-path", type=Path, default=None, help="GitHub pull_request_target event JSON")
    parser.add_argument("--delete-remote-only", action="store_true", help="Ensure merged same-repo remote branch is deleted")
    parser.add_argument("--local-repo", type=Path, default=None, help="Local primary git repository root to sync & clean")
    parser.add_argument("--sync-local", action="store_true", help="Run scripts/sync_local.py ff-only-safe before cleanup")
    parser.add_argument("--remote", default="origin", help="Git remote name (default: origin)")
    parser.add_argument("--repo", default="", help="Optional GitHub repo slug override")
    parser.add_argument("--dry-run", action="store_true", help="Preview deletions without mutating refs or worktrees")
    args = parser.parse_args(argv)

    event_data: dict[str, Any] | None = None
    if args.event_path is not None and args.event_path.is_file():
        loaded = json.loads(args.event_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            event_data = loaded

    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if args.delete_remote_only:
        rc, result = delete_remote_merged_branch(
            policy_path=args.policy,
            event_data=event_data,
            token=token,
            dry_run=bool(args.dry_run),
            repo_override=args.repo,
        )
    elif args.local_repo is not None:
        rc, result = cleanup_local_merged_branches(
            local_repo=args.local_repo,
            policy_path=args.policy,
            event_data=event_data,
            token=token,
            remote=args.remote,
            run_sync_local=bool(args.sync_local),
            dry_run=bool(args.dry_run),
            repo_override=args.repo,
        )
    else:
        rc = 1
        result = {"ok": False, "status": "error", "reason": "specify --delete-remote-only or --local-repo <path>"}

    _write_step_summary(result)
    for w in result.get("warnings") or []:
        line = re.sub(r"[\r\n]+", " ", str(w)).strip()
        print(f"::warning::{line}", file=sys.stderr, flush=True)
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
