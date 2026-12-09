#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地主仓安全快进同步 CLI（纯 Python 标准库，零破坏性操作）。

安全策略（fail-closed，正向子命令白名单，结构级杜绝 stash/reset/checkout/merge/--force）：
1. 校验目标路径为有效 Git 仓库根目录且远端存在，执行 `git fetch <remote> --tags --prune`；
2. 根据当前分支与工作区状态执行三分支策略：
   - 情况 1：当前位于 `<branch>`（默认 `main`）且工作区干净（`dirty_count == 0` 且无进行中的合并/变基）
     -> 校验快进关系后执行 `git pull --ff-only <remote> <branch>`；若已分叉（non-ff）则 fail-closed 中止且不动工作区，返回 `sync_mode: "ff-only-pull"`；
   - 情况 2：当前位于其他分支或 detached HEAD
     -> 绝不切分支、绝不触动工作区，仅尝试非破坏性快进本地 `<branch>` 引用（`git fetch <remote> refs/heads/<branch>:refs/heads/<branch> --tags`，无 `+`、无 `--force`）；若本地 `<branch>` 已分叉则跳过并标记 `main_ref_diverged: true`，返回 `sync_mode: "ref-only-on-<branch>"`；
   - 情况 3：当前位于 `<branch>` 但工作区有未提交改动（`dirty_count > 0` 或有进行中操作）
     -> 跳过拉取保护在途改动，返回 `sync_mode: "skipped-dirty-main"`（附脏文件数）；
3. 输出机器可读 JSON 回执（`schema: "autopilot-sync-local/1"`）。
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Sequence


SCHEMA_VERSION = "autopilot-sync-local/1"
DLP_ENCRYPTION_MAGIC = b"\x88\x7d"
REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9._/@-]+$")

# 正向 Git 子命令白名单：从代码结构上永久禁止 stash/reset/checkout/switch/merge/rebase/clean
ALLOWED_GIT_SUBCOMMANDS: frozenset[str] = frozenset({
    "rev-parse",
    "remote",
    "fetch",
    "status",
    "merge-base",
    "pull",
    "check-ref-format",
})
FORBIDDEN_GIT_FLAGS: frozenset[str] = frozenset({
    "-f",
    "--force",
    "--hard",
    "--merge",
    "--rebase",
    "--autostash",
})
IN_PROGRESS_GIT_STATE_FILES: tuple[str, ...] = (
    "MERGE_HEAD",
    "REBASE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "rebase-merge",
    "rebase-apply",
)


class SyncLocalError(RuntimeError):
    """本地同步前置或执行失败异常（fail-closed）。"""


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("LC_ALL", "C")
    return env


def _assert_safe_git_args(args: Sequence[str]) -> None:
    if not args:
        raise SyncLocalError("Git 命令参数为空")
    subcmd = str(args[0])
    if subcmd not in ALLOWED_GIT_SUBCOMMANDS:
        raise SyncLocalError(f"安全策略禁止执行 Git 子命令: {subcmd!r}")
    if subcmd == "pull" and "--ff-only" not in args[1:]:
        raise SyncLocalError("安全策略强制要求 git pull 必须携带 --ff-only")
    for tok in args[1:]:
        s = str(tok)
        if s in FORBIDDEN_GIT_FLAGS or s.startswith("--force="):
            raise SyncLocalError(f"安全策略禁止使用破坏性 Git 参数: {s!r}")
        if subcmd == "fetch" and s.startswith("+") and ":" in s:
            raise SyncLocalError(f"安全策略禁止使用强制 refspec ('+'): {s!r}")


def _run_git_bytes(
    args: Sequence[str],
    *,
    cwd: Path,
    check: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    _assert_safe_git_args(args)
    cmd = ["git", *args]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            check=False,
            env=_git_env(),
        )
    except OSError as exc:
        raise SyncLocalError(f"无法执行 git 命令 {' '.join(cmd)}: {exc}") from exc
    if check and proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        out = proc.stdout.decode("utf-8", errors="replace").strip()
        detail = err or out or f"exit={proc.returncode}"
        raise SyncLocalError(f"git 命令失败 ({' '.join(cmd)}): {detail}")
    return proc


def _run_git_text(
    args: Sequence[str],
    *,
    cwd: Path,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    proc = _run_git_bytes(args, cwd=cwd, check=check)
    return subprocess.CompletedProcess(
        args=proc.args,
        returncode=proc.returncode,
        stdout=proc.stdout.decode("utf-8", errors="replace"),
        stderr=proc.stderr.decode("utf-8", errors="replace"),
    )


def parse_porcelain_z(raw: bytes) -> list[tuple[str, str, str | None]]:
    """严格解析 `git status --porcelain=v1 -z` 原字节输出。"""
    if not raw:
        return []
    parts = raw.split(b"\x00")
    if parts and parts[-1] == b"":
        parts.pop()
    entries: list[tuple[str, str, str | None]] = []
    idx = 0
    total = len(parts)
    while idx < total:
        rec = parts[idx]
        if len(rec) < 4 or rec[2:3] != b" ":
            raise SyncLocalError(f"无法解析 git status --porcelain=v1 -z 记录: {rec!r}")
        xy = rec[:2].decode("ascii", errors="strict")
        path = rec[3:].decode("utf-8", errors="surrogateescape").replace("\\", "/")
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            if idx + 1 >= total:
                raise SyncLocalError(f"git status 重命名/拷贝记录缺少源路径: {rec!r}")
            orig_path = parts[idx + 1].decode("utf-8", errors="surrogateescape").replace("\\", "/")
            entries.append((xy, path, orig_path))
            idx += 2
        else:
            entries.append((xy, path, None))
            idx += 1
    return entries


def _validate_remote_name(remote: str) -> str:
    clean = str(remote or "").strip()
    if not clean or clean.startswith("-") or ".." in clean or not REMOTE_NAME_RE.fullmatch(clean):
        raise SyncLocalError(f"非法远端名称: {remote!r}")
    return clean


def _validate_branch_name(branch: str, *, cwd: Path) -> str:
    clean = str(branch or "").strip()
    if not clean or clean.startswith("-") or any(ch.isspace() for ch in clean):
        raise SyncLocalError(f"非法目标分支名: {branch!r}")
    proc = _run_git_text(["check-ref-format", f"refs/heads/{clean}"], cwd=cwd, check=False)
    if proc.returncode != 0:
        raise SyncLocalError(f"目标分支名不符合 Git ref 规范: {branch!r}")
    return clean


def _read_local_version(repo_root: Path) -> str:
    vp = repo_root / "VERSION"
    if vp.is_symlink() or not vp.is_file():
        return ""
    try:
        resolved = vp.resolve()
        resolved.relative_to(repo_root.resolve())
        raw = resolved.read_bytes()
    except (OSError, ValueError):
        return ""
    if raw.startswith(DLP_ENCRYPTION_MAGIC):
        return ""
    try:
        return raw.decode("utf-8-sig", errors="strict").strip()
    except UnicodeDecodeError:
        return ""


def _detect_in_progress_ops(repo_root: Path) -> list[str]:
    found: list[str] = []
    for name in IN_PROGRESS_GIT_STATE_FILES:
        proc = _run_git_text(["rev-parse", "--git-path", name], cwd=repo_root, check=False)
        if proc.returncode != 0:
            continue
        raw_path = proc.stdout.strip()
        if not raw_path:
            continue
        p = Path(raw_path)
        if not p.is_absolute():
            p = repo_root / p
        if p.exists():
            found.append(name)
    return found


def _rev_parse_optional(repo_root: Path, ref: str) -> str:
    proc = _run_git_text(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=repo_root, check=False)
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def _is_ancestor(repo_root: Path, older_commit: str, newer_commit: str) -> bool:
    """检查 older_commit 是否为 newer_commit 的祖先（仅 rc==0 返回 True，rc==1 返回 False，其余 fail-closed）。"""
    proc = _run_git_text(
        ["merge-base", "--is-ancestor", older_commit, newer_commit],
        cwd=repo_root,
        check=False,
    )
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    detail = proc.stderr.strip() or proc.stdout.strip() or f"exit={proc.returncode}"
    raise SyncLocalError(f"无法判定提交祖先关系 ({older_commit[:12]}..{newer_commit[:12]}): {detail}")


def _error_receipt(
    *,
    repo: str,
    remote: str,
    target_branch: str,
    error: str,
    branch: str = "",
    detached: bool = False,
    dirty_count: int = 0,
    sync_mode: str = "error",
    main_ref_diverged: bool = False,
    tags_fetched: bool = False,
    local_head: str = "",
    local_main_head: str = "",
    remote_main_head: str = "",
    local_version: str = "",
) -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "ok": False,
        "repo": repo,
        "remote": remote,
        "target_branch": target_branch,
        "branch": branch,
        "detached": detached,
        "dirty_count": dirty_count,
        "sync_mode": sync_mode,
        "skipped": False,
        "main_ref_diverged": main_ref_diverged,
        "main_ref_updated": False,
        "tags_fetched": tags_fetched,
        "local_head": local_head,
        "local_main_head": local_main_head,
        "remote_main_head": remote_main_head,
        "local_version": local_version,
        "message": error,
        "error": error,
    }


def sync_local_repo(
    repo_path: Path | str,
    *,
    remote: str = "origin",
    branch: str = "main",
) -> dict[str, Any]:
    """对本地 Git 主仓执行非破坏性安全快进同步，返回 `autopilot-sync-local/1` 结构化回执。"""
    raw_repo = Path(repo_path)
    repo_str = str(raw_repo)
    try:
        clean_remote = _validate_remote_name(remote)
    except SyncLocalError as exc:
        return _error_receipt(repo=repo_str, remote=str(remote), target_branch=str(branch), error=str(exc))

    if not raw_repo.exists() or not raw_repo.is_dir():
        return _error_receipt(
            repo=repo_str,
            remote=clean_remote,
            target_branch=str(branch),
            error=f"目标仓库目录不存在: {raw_repo}",
        )

    inside = _run_git_text(["rev-parse", "--is-inside-work-tree"], cwd=raw_repo, check=False)
    if inside.returncode != 0 or inside.stdout.strip().lower() != "true":
        return _error_receipt(
            repo=str(raw_repo.resolve()),
            remote=clean_remote,
            target_branch=str(branch),
            error=f"目标目录不是有效的 Git 工作树: {raw_repo}",
        )

    top_proc = _run_git_text(["rev-parse", "--show-toplevel"], cwd=raw_repo, check=False)
    if top_proc.returncode != 0 or not top_proc.stdout.strip():
        return _error_receipt(
            repo=str(raw_repo.resolve()),
            remote=clean_remote,
            target_branch=str(branch),
            error="无法解析目标 Git 仓库根目录",
        )
    repo_root = Path(top_proc.stdout.strip()).resolve()
    if raw_repo.resolve() != repo_root:
        return _error_receipt(
            repo=str(raw_repo.resolve()),
            remote=clean_remote,
            target_branch=str(branch),
            error=f"--repo 必须指向 Git 仓库根目录（传入 {raw_repo.resolve()}，实际仓库根 {repo_root}）",
        )

    try:
        clean_branch = _validate_branch_name(branch, cwd=repo_root)
    except SyncLocalError as exc:
        return _error_receipt(repo=str(repo_root), remote=clean_remote, target_branch=str(branch), error=str(exc))

    remote_check = _run_git_text(["remote", "get-url", "--", clean_remote], cwd=repo_root, check=False)
    if remote_check.returncode != 0:
        detail = remote_check.stderr.strip() or f"远端 {clean_remote!r} 不存在"
        return _error_receipt(
            repo=str(repo_root),
            remote=clean_remote,
            target_branch=clean_branch,
            error=f"远端校验失败 ({clean_remote}): {detail}",
            local_head=_rev_parse_optional(repo_root, "HEAD"),
            local_main_head=_rev_parse_optional(repo_root, f"refs/heads/{clean_branch}"),
            local_version=_read_local_version(repo_root),
        )

    # 1. 拉取远端分支引用与全部 Tag（清理已删远端引用）
    fetch_proc = _run_git_text(["fetch", clean_remote, "--tags", "--prune"], cwd=repo_root, check=False)
    if fetch_proc.returncode != 0:
        detail = fetch_proc.stderr.strip() or fetch_proc.stdout.strip() or f"exit={fetch_proc.returncode}"
        return _error_receipt(
            repo=str(repo_root),
            remote=clean_remote,
            target_branch=clean_branch,
            error=f"git fetch {clean_remote} --tags --prune 失败: {detail}",
            local_head=_rev_parse_optional(repo_root, "HEAD"),
            local_main_head=_rev_parse_optional(repo_root, f"refs/heads/{clean_branch}"),
            local_version=_read_local_version(repo_root),
        )

    remote_ref = f"refs/remotes/{clean_remote}/{clean_branch}"
    remote_main_head = _rev_parse_optional(repo_root, remote_ref)
    if not remote_main_head:
        return _error_receipt(
            repo=str(repo_root),
            remote=clean_remote,
            target_branch=clean_branch,
            error=f"远端 {clean_remote} 缺少分支引用 {remote_ref}",
            tags_fetched=True,
            local_head=_rev_parse_optional(repo_root, "HEAD"),
            local_main_head=_rev_parse_optional(repo_root, f"refs/heads/{clean_branch}"),
            local_version=_read_local_version(repo_root),
        )

    # 2. 检查当前分支、工作区脏状态与进行中操作
    branch_proc = _run_git_text(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root, check=False)
    if branch_proc.returncode != 0:
        return _error_receipt(
            repo=str(repo_root),
            remote=clean_remote,
            target_branch=clean_branch,
            error=f"无法读取当前分支 (HEAD): {branch_proc.stderr.strip()}",
            tags_fetched=True,
            remote_main_head=remote_main_head,
            local_version=_read_local_version(repo_root),
        )
    cur_branch = branch_proc.stdout.strip()
    detached = cur_branch == "HEAD"

    status_proc = _run_git_bytes(["status", "--porcelain=v1", "-z", "--untracked-files=all"], cwd=repo_root, check=False)
    if status_proc.returncode != 0:
        return _error_receipt(
            repo=str(repo_root),
            remote=clean_remote,
            target_branch=clean_branch,
            error=f"git status 失败: {status_proc.stderr.decode('utf-8', errors='replace').strip()}",
            branch=cur_branch,
            detached=detached,
            tags_fetched=True,
            remote_main_head=remote_main_head,
            local_version=_read_local_version(repo_root),
        )
    try:
        dirty_entries = parse_porcelain_z(status_proc.stdout)
    except SyncLocalError as exc:
        return _error_receipt(
            repo=str(repo_root),
            remote=clean_remote,
            target_branch=clean_branch,
            error=str(exc),
            branch=cur_branch,
            detached=detached,
            tags_fetched=True,
            remote_main_head=remote_main_head,
            local_version=_read_local_version(repo_root),
        )
    dirty_count = len(dirty_entries)
    in_progress_ops = _detect_in_progress_ops(repo_root)
    local_head_before = _rev_parse_optional(repo_root, "HEAD")
    local_main_before = _rev_parse_optional(repo_root, f"refs/heads/{clean_branch}")

    # 3. 严格三分支非破坏性同步策略
    try:
        # 情况 1 & 情况 3：当前正处于目标分支（默认 main）
        if not detached and cur_branch == clean_branch:
            if dirty_count > 0 or in_progress_ops:
                diverged = False
                if local_head_before:
                    diverged = not _is_ancestor(repo_root, local_head_before, remote_main_head)
                reason_parts: list[str] = []
                if dirty_count > 0:
                    reason_parts.append(f"{dirty_count} 处未提交改动")
                if in_progress_ops:
                    reason_parts.append(f"进行中 Git 操作 {in_progress_ops}")
                msg = (
                    f"当前位于 {clean_branch} 且工作区存在{'与'.join(reason_parts)}，"
                    "已跳过拉取以保护在途改动（仅拉取远端引用与 Tag）"
                )
                return {
                    "schema": SCHEMA_VERSION,
                    "ok": True,
                    "repo": str(repo_root),
                    "remote": clean_remote,
                    "target_branch": clean_branch,
                    "branch": cur_branch,
                    "detached": False,
                    "dirty_count": dirty_count,
                    "in_progress_ops": in_progress_ops,
                    "sync_mode": "skipped-dirty-main",
                    "skipped": True,
                    "main_ref_diverged": diverged,
                    "main_ref_updated": False,
                    "tags_fetched": True,
                    "local_head": local_head_before,
                    "local_main_head": local_main_before,
                    "remote_main_head": remote_main_head,
                    "local_version": _read_local_version(repo_root),
                    "message": msg,
                    "error": "",
                }

            # 情况 1：在 main 且工作区完全干净 -> 校验 fast-forward 后执行 git pull --ff-only
            if not local_head_before or not _is_ancestor(repo_root, local_head_before, remote_main_head):
                err = (
                    f"本地 {clean_branch} ({local_head_before[:12] if local_head_before else '<无>'}) "
                    f"与 {clean_remote}/{clean_branch} ({remote_main_head[:12]}) 已分叉或含未推送提交；"
                    "拒绝非快进合并（fail-closed，工作区保持不动）"
                )
                return _error_receipt(
                    repo=str(repo_root),
                    remote=clean_remote,
                    target_branch=clean_branch,
                    error=err,
                    branch=cur_branch,
                    detached=False,
                    dirty_count=0,
                    sync_mode="ff-only-pull",
                    main_ref_diverged=True,
                    tags_fetched=True,
                    local_head=local_head_before,
                    local_main_head=local_main_before,
                    remote_main_head=remote_main_head,
                    local_version=_read_local_version(repo_root),
                )

            pull_proc = _run_git_text(
                ["pull", "--ff-only", clean_remote, clean_branch],
                cwd=repo_root,
                check=False,
            )
            local_head_after = _rev_parse_optional(repo_root, "HEAD")
            local_main_after = _rev_parse_optional(repo_root, f"refs/heads/{clean_branch}")
            if pull_proc.returncode != 0:
                detail = pull_proc.stderr.strip() or pull_proc.stdout.strip() or f"exit={pull_proc.returncode}"
                return _error_receipt(
                    repo=str(repo_root),
                    remote=clean_remote,
                    target_branch=clean_branch,
                    error=f"git pull --ff-only {clean_remote} {clean_branch} 失败: {detail}",
                    branch=cur_branch,
                    detached=False,
                    dirty_count=0,
                    sync_mode="ff-only-pull",
                    main_ref_diverged=True,
                    tags_fetched=True,
                    local_head=local_head_after,
                    local_main_head=local_main_after,
                    remote_main_head=remote_main_head,
                    local_version=_read_local_version(repo_root),
                )

            updated = local_head_after != local_head_before
            msg = (
                f"已快进同步 {clean_branch} 至 {local_head_after[:12]}"
                if updated
                else f"本地 {clean_branch} 已是最新 ({local_head_after[:12]})"
            )
            return {
                "schema": SCHEMA_VERSION,
                "ok": True,
                "repo": str(repo_root),
                "remote": clean_remote,
                "target_branch": clean_branch,
                "branch": cur_branch,
                "detached": False,
                "dirty_count": 0,
                "in_progress_ops": [],
                "sync_mode": "ff-only-pull",
                "skipped": False,
                "main_ref_diverged": False,
                "main_ref_updated": updated,
                "tags_fetched": True,
                "local_head": local_head_after,
                "local_main_head": local_main_after,
                "remote_main_head": remote_main_head,
                "local_version": _read_local_version(repo_root),
                "message": msg,
                "error": "",
            }

        # 情况 2：当前位于其他分支或 detached HEAD -> 绝不切分支、不动工作区，仅快进本地 main 引用
        mode_suffix = "detached" if detached else cur_branch
        sync_mode = f"ref-only-on-{mode_suffix}"

        if local_main_before:
            if not _is_ancestor(repo_root, local_main_before, remote_main_head):
                err = (
                    f"当前位于 {cur_branch}（工作区未动），本地 {clean_branch} ({local_main_before[:12]}) "
                    f"与 {clean_remote}/{clean_branch} ({remote_main_head[:12]}) 已分叉或含未推送提交；"
                    "已跳过本地分支引用更新（fail-closed）"
                )
                return _error_receipt(
                    repo=str(repo_root),
                    remote=clean_remote,
                    target_branch=clean_branch,
                    error=err,
                    branch=cur_branch,
                    detached=detached,
                    dirty_count=dirty_count,
                    sync_mode=sync_mode,
                    main_ref_diverged=True,
                    tags_fetched=True,
                    local_head=local_head_before,
                    local_main_head=local_main_before,
                    remote_main_head=remote_main_head,
                    local_version=_read_local_version(repo_root),
                )
            if local_main_before == remote_main_head:
                return {
                    "schema": SCHEMA_VERSION,
                    "ok": True,
                    "repo": str(repo_root),
                    "remote": clean_remote,
                    "target_branch": clean_branch,
                    "branch": cur_branch,
                    "detached": detached,
                    "dirty_count": dirty_count,
                    "in_progress_ops": in_progress_ops,
                    "sync_mode": sync_mode,
                    "skipped": False,
                    "main_ref_diverged": False,
                    "main_ref_updated": False,
                    "tags_fetched": True,
                    "local_head": local_head_before,
                    "local_main_head": local_main_before,
                    "remote_main_head": remote_main_head,
                    "local_version": _read_local_version(repo_root),
                    "message": (
                        f"当前位于 {cur_branch}（工作区未动），本地 {clean_branch} 引用已是最新 ({local_main_before[:12]})"
                    ),
                    "error": "",
                }

        ref_fetch = _run_git_text(
            ["fetch", clean_remote, f"refs/heads/{clean_branch}:refs/heads/{clean_branch}", "--tags"],
            cwd=repo_root,
            check=False,
        )
        local_head_after = _rev_parse_optional(repo_root, "HEAD")
        local_main_after = _rev_parse_optional(repo_root, f"refs/heads/{clean_branch}")
        if ref_fetch.returncode != 0:
            detail = ref_fetch.stderr.strip() or ref_fetch.stdout.strip() or f"exit={ref_fetch.returncode}"
            is_diverged = "non-fast-forward" in detail.lower() or "rejected" in detail.lower()
            return _error_receipt(
                repo=str(repo_root),
                remote=clean_remote,
                target_branch=clean_branch,
                error=f"非破坏性快进本地 {clean_branch} 引用失败（工作区未动）: {detail}",
                branch=cur_branch,
                detached=detached,
                dirty_count=dirty_count,
                sync_mode=sync_mode,
                main_ref_diverged=is_diverged,
                tags_fetched=True,
                local_head=local_head_after,
                local_main_head=local_main_after,
                remote_main_head=remote_main_head,
                local_version=_read_local_version(repo_root),
            )

        updated = local_main_after != local_main_before
        return {
            "schema": SCHEMA_VERSION,
            "ok": True,
            "repo": str(repo_root),
            "remote": clean_remote,
            "target_branch": clean_branch,
            "branch": cur_branch,
            "detached": detached,
            "dirty_count": dirty_count,
            "in_progress_ops": in_progress_ops,
            "sync_mode": sync_mode,
            "skipped": False,
            "main_ref_diverged": False,
            "main_ref_updated": updated,
            "tags_fetched": True,
            "local_head": local_head_after,
            "local_main_head": local_main_after,
            "remote_main_head": remote_main_head,
            "local_version": _read_local_version(repo_root),
            "message": (
                f"当前位于 {cur_branch}（工作区与当前分支未动），已安全快进本地 {clean_branch} 引用至 {local_main_after[:12]}"
            ),
            "error": "",
        }
    except SyncLocalError as exc:
        return _error_receipt(
            repo=str(repo_root),
            remote=clean_remote,
            target_branch=clean_branch,
            error=str(exc),
            branch=cur_branch,
            detached=detached,
            dirty_count=dirty_count,
            tags_fetched=True,
            local_head=_rev_parse_optional(repo_root, "HEAD"),
            local_main_head=_rev_parse_optional(repo_root, f"refs/heads/{clean_branch}"),
            remote_main_head=remote_main_head,
            local_version=_read_local_version(repo_root),
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sync_local.py",
        description="本地主仓安全快进同步 CLI（绝不执行 stash/reset/checkout/merge/--force）",
    )
    parser.add_argument("--repo", required=True, help="本地 Git 仓库根目录路径")
    parser.add_argument("--remote", default="origin", help="远端名称（默认 origin）")
    parser.add_argument("--branch", default="main", help="主线分支名（默认 main）")
    parser.add_argument("--json", dest="as_json", action="store_true", help="以结构化 JSON 输出回执")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    receipt = sync_local_repo(args.repo, remote=args.remote, branch=args.branch)
    if args.as_json:
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
    else:
        status = "OK" if receipt["ok"] else "FAILED"
        print(
            f"[{status}] mode={receipt['sync_mode']} branch={receipt['branch']} "
            f"dirty={receipt['dirty_count']} version={receipt['local_version'] or '-'} "
            f"head={receipt['local_head'][:12] if receipt['local_head'] else '-'}: {receipt['message']}"
        )
    return 0 if receipt["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
