#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""确定性发版同步 CLI（纯 Python 标准库，零第三方依赖）。

核心职责：
1. `plan`：零磁盘写入校验 `VERSION`、`README.md`、`CHANGELOG.md` 与最新 `vX.Y.Z` Git Tag 基线一致性，
   按「一业务 PR 一独立 SemVer 版本节」解析 Conventional Commits 标题、结构化 Changelog 归属索引与双档明细，
   输出结构化发版计划 JSON；
2. `apply`：始终在 `%TEMP%` 隔离 detached 临时工作树与独立事务引用命名空间 `refs/autopilot-release-tx/<tx_id>/*`
   内构建提交链与附注 Tag 对象（绝不提前移动本地分支或写入共享 `refs/tags/*`）；严格按 3 文件白名单
   `{VERSION, README.md, CHANGELOG.md}` 原子写盘（UTF-8 无 BOM、纯 LF，`README.md` 仅允许前 10 行版本徽标单行变化），
   为每个待发布提交的精确文件树逐一绑定执行 `policy.json` 配置的 `release.verify_scripts` 离线校验（生产 CLI 无任何跳检开关）；
   `--push` 模式先确认远端 `origin/<branch>` 精确基线 OID、双重校验待推区间与每提交树不变量后执行非 force
   `git push --atomic`，异常/响应丢失时只读 `git ls-remote` 核对远端收敛态，确定失败按精确 OID 零残留清理。
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Callable, Sequence
import uuid


SCHEMA_VERSION = "autopilot-release-sync/1"
ALLOWED_RELEASE_FILES: tuple[str, ...] = ("VERSION", "README.md", "CHANGELOG.md")
ALLOWED_RELEASE_FILES_SET: frozenset[str] = frozenset(ALLOWED_RELEASE_FILES)
README_VERSION_MAX_LINE = 10
TX_REF_PREFIX = "refs/autopilot-release-tx"
HEX_OID_RE = re.compile(r"^[0-9a-f]{40,64}$")
MANDATORY_CHECK_SCRIPTS: tuple[str, ...] = ()


def _resolve_mandatory_check_scripts(repo_root: Path | None, policy_path: Path | None = None) -> tuple[str, ...]:
    """从 policy JSON（`AUTOPILOT_POLICY_PATH` / `.autopilot/policy.json`）读取 `release.verify_scripts`。"""
    candidates: list[Path] = []
    if policy_path is not None:
        if policy_path.is_absolute():
            candidates.append(policy_path)
        elif repo_root is not None:
            candidates.append(repo_root / policy_path)
    env_pol = str(os.environ.get("AUTOPILOT_POLICY_PATH") or "").strip()
    if env_pol:
        ep = Path(env_pol)
        if ep.is_absolute():
            candidates.append(ep)
        elif repo_root is not None:
            candidates.append(repo_root / ep)
    if repo_root is not None:
        candidates.append(repo_root / ".autopilot" / "policy.json")
    for pol_path in candidates:
        if not pol_path.is_file():
            continue
        try:
            pol = json.loads(pol_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        raw = ((pol.get("release") or {}) if isinstance(pol, dict) else {}).get("verify_scripts")
        if isinstance(raw, list) and all(isinstance(x, str) and x.strip() for x in raw):
            return tuple(x.strip().replace("\\", "/") for x in raw)
        if isinstance(raw, list) and len(raw) == 0:
            return ()
    return MANDATORY_CHECK_SCRIPTS

MINOR_TYPES: frozenset[str] = frozenset({"feat"})
PATCH_TYPES: frozenset[str] = frozenset({
    "fix",
    "refactor",
    "docs",
    "chore",
    "ci",
    "test",
    "perf",
    "build",
})
KNOWN_TYPES: frozenset[str] = MINOR_TYPES | PATCH_TYPES

DLP_ENCRYPTION_MAGIC = b"\x88\x7d"
UTF8_BOM = b"\xef\xbb\xbf"

SEMVER_STRICT_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
SEMVER_LOOSE_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?$")
RELEASE_TAG_RE = re.compile(r"^v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
README_VERSION_BADGE_RE = re.compile(
    r"\[VERSION\]\(VERSION\)[^`\n]*`([0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?)`"
)
CONVENTIONAL_TITLE_RE = re.compile(
    r"^(?P<type>[a-z][a-z0-9_-]*)(?:\((?P<scope>[^()\r\n]+)\))?(?P<bang>!)?:\s+(?P<summary>.+?)\s*$"
)
TRAILING_PR_SUFFIX_RE = re.compile(r"\s*[（(]#\d+[)）]\s*$")
BULLET_TRAILING_PR_RE = re.compile(r"(?:（#(\d+)）|\(#(\d+)\))\s*$")
REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9._/@-]+$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

CHANGELOG_H2_RE = re.compile(r"^##\s+\[([^\]]+)\](.*)$")
CHANGELOG_BODY_H2_RE = re.compile(
    r"^##\s+changelog(?:\s*[（(][^)\n]*[)）])?\s*$",
    re.IGNORECASE,
)
ANY_H1_H2_RE = re.compile(r"^#{1,2}\s+")
H3_HEADING_RE = re.compile(r"^###\s+(.+?)\s*$")
FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
BULLET_LINE_RE = re.compile(r"^ {0,1}[-*]\s+(.*)$")
# 新规范正式版本归属引用行（仅限版本节前导区 `> **PR #N**...`，支持历史多 PR 归属头如 `> **PR #12 / #13**`）
FORMAL_PR_HEADER_RE = re.compile(
    r"^>\s*\*\*PR\s*#(\d+)((?:\s*[/,，、]\s*(?:PR\s*)?#\d+)*)\*\*(?:\s*(?:[（(:：—–-]|$))"
)
# 历史合并版本节（无 `> **PR #N**` 前导归属头时）：仅识别顶层列表项行尾归属尾标 `（#N）` / `(#N)` / `（#12、#13）`
LEGACY_BULLET_TRAILING_PR_GROUP_RE = re.compile(
    r"(?:（\s*(#\d+(?:\s*[,，、/]\s*#\d+)*)\s*）|\(\s*(#\d+(?:\s*[,，、/]\s*#\d+)*)\s*\))\s*$"
)
LEGACY_CROSSREF_PREFIX_RE = re.compile(
    r"(?:参见|详见|见|承接|参考|关联|引入自|源自|来自|修复|针对|对应|see|ref|from|per|via)\s*$",
    re.IGNORECASE,
)
PLACEHOLDER_BULLET_RE = re.compile(
    r"^(?:n/?a|none|null|nil|todo|tbd|无|暂无|待补|待补充|待填写|-+|\.+)$",
    re.IGNORECASE,
)

CANONICAL_SECTIONS: tuple[tuple[str, str], ...] = (
    ("Added", "### Added（新增）"),
    ("Changed", "### Changed（变更与优化）"),
    ("Fixed", "### Fixed（修复与加固）"),
    ("Docs & Chore", "### Docs & Chore（文档、知识库与工程治理）"),
)
CANONICAL_SECTION_HEADING: dict[str, str] = dict(CANONICAL_SECTIONS)
CANONICAL_SECTION_ORDER: tuple[str, ...] = tuple(k for k, _ in CANONICAL_SECTIONS)

SECTION_ALIASES: dict[str, str] = {
    "added": "Added",
    "added（新增）": "Added",
    "added (新增)": "Added",
    "added(新增)": "Added",
    "新增": "Added",
    "feat": "Added",
    "changed": "Changed",
    "changed（变更与优化）": "Changed",
    "changed (变更与优化)": "Changed",
    "changed(变更与优化)": "Changed",
    "变更": "Changed",
    "变更与优化": "Changed",
    "优化": "Changed",
    "refactor": "Changed",
    "fixed": "Fixed",
    "fixed（修复与加固）": "Fixed",
    "fixed (修复与加固)": "Fixed",
    "fixed(修复与加固)": "Fixed",
    "修复": "Fixed",
    "修复与加固": "Fixed",
    "fix": "Fixed",
    "docs & chore": "Docs & Chore",
    "docs&chore": "Docs & Chore",
    "docs & chore（文档、知识库与工程治理）": "Docs & Chore",
    "docs & chore (文档、知识库与工程治理)": "Docs & Chore",
    "docs & chore(文档、知识库与工程治理)": "Docs & Chore",
    "docs": "Docs & Chore",
    "chore": "Docs & Chore",
    "ci": "Docs & Chore",
    "文档": "Docs & Chore",
    "文档与工程治理": "Docs & Chore",
    "文档、知识库与工程治理": "Docs & Chore",
    "工程治理": "Docs & Chore",
}

DEFAULT_SECTION_BY_TYPE: dict[str, str] = {
    "feat": "Added",
    "fix": "Fixed",
    "refactor": "Changed",
    "perf": "Changed",
    "docs": "Docs & Chore",
    "chore": "Docs & Chore",
    "ci": "Docs & Chore",
    "test": "Docs & Chore",
    "build": "Docs & Chore",
}


class ReleaseSyncError(RuntimeError):
    """发版同步失败异常（fail-closed）。"""


@dataclass(frozen=True)
class PRSpec:
    pr: int
    title: str
    override_type: str = ""
    override_scope: str = ""
    override_summary: str = ""
    override_bump: str = ""
    date: str = ""
    body: str = ""
    notes_raw: Any = None
    notes_is_json: bool = False
    has_explicit_notes: bool = False


@dataclass(frozen=True)
class ParsedTitle:
    cc_type: str
    cc_scope: str
    summary: str
    bump: str

    @property
    def type_scope_label(self) -> str:
        return f"{self.cc_type}({self.cc_scope})" if self.cc_scope else self.cc_type


@dataclass(frozen=True)
class ChangelogInfo:
    unreleased_line_idx: int
    top_version: str
    insert_offset: int
    existing_versions: frozenset[str]
    archived_prs: dict[int, str]


@dataclass(frozen=True)
class BaselineState:
    version: str
    version_tuple: tuple[int, int, int]
    latest_tag: str | None
    latest_tag_tuple: tuple[int, int, int] | None
    all_tags: frozenset[str]
    tag_gap: bool
    version_bytes: bytes
    readme_bytes: bytes
    readme_text: str
    readme_badge_line: int
    changelog_bytes: bytes
    changelog_text: str
    changelog_info: ChangelogInfo


@dataclass(frozen=True)
class PlannedRelease:
    pr: int
    title: str
    cc_type: str
    cc_scope: str
    type_scope_label: str
    summary: str
    bump: str
    version: str
    version_tuple: tuple[int, int, int]
    tag: str
    date: str
    notes_source: str
    sections: dict[str, list[str]]
    changelog_snippet: str
    step_version_bytes: bytes
    step_readme_bytes: bytes
    step_changelog_bytes: bytes


@dataclass(frozen=True)
class ReleasePlan:
    baseline: BaselineState
    releases: tuple[PlannedRelease, ...]
    skipped_prs: tuple[dict[str, Any], ...]
    final_version: str
    date: str
    changelog_fragment: str


DEFAULT_RELEASE_GIT_NAME = "Release Bot"
DEFAULT_RELEASE_GIT_EMAIL = "release-bot@local"


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("LC_ALL", "C")
    return env


def _git_identity_args(cwd: Path) -> list[str]:
    """当环境与仓库均未显式配置 Git 身份时按需注入最小兜底 -c 参数，不覆盖已有身份。"""
    env = os.environ
    has_env_name = bool((env.get("GIT_AUTHOR_NAME") or "").strip() and (env.get("GIT_COMMITTER_NAME") or "").strip())
    has_env_email = bool((env.get("GIT_AUTHOR_EMAIL") or "").strip() and (env.get("GIT_COMMITTER_EMAIL") or "").strip())
    args: list[str] = []
    if not has_env_name and not _run_git_text(["config", "--get", "user.name"], cwd=cwd, check=False).stdout.strip():
        args.extend(["-c", f"user.name={DEFAULT_RELEASE_GIT_NAME}"])
    if not has_env_email and not _run_git_text(["config", "--get", "user.email"], cwd=cwd, check=False).stdout.strip():
        args.extend(["-c", f"user.email={DEFAULT_RELEASE_GIT_EMAIL}"])
    return args


def _run_git_bytes(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    git_dir: Path | None = None,
    check: bool = True,
    input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    cmd: list[str] = ["git"]
    if git_dir is not None:
        cmd.extend(["--git-dir", str(git_dir)])
    cmd.extend(args)
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            input=input_bytes,
            capture_output=True,
            timeout=180,
            check=False,
            env=_git_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise ReleaseSyncError(f"git 命令执行超时 ({exc.timeout}s): {' '.join(cmd)}") from exc
    except OSError as exc:
        raise ReleaseSyncError(f"无法执行 git 命令 {' '.join(cmd)}: {exc}") from exc
    if check and proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        out = proc.stdout.decode("utf-8", errors="replace").strip()
        detail = err or out or f"exit={proc.returncode}"
        raise ReleaseSyncError(f"git 命令失败 ({' '.join(cmd)}): {detail}")
    return proc


def _run_git_text(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    git_dir: Path | None = None,
    check: bool = True,
    input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[str]:
    proc = _run_git_bytes(
        args,
        cwd=cwd,
        git_dir=git_dir,
        check=check,
        input_bytes=input_bytes,
    )
    return subprocess.CompletedProcess(
        args=proc.args,
        returncode=proc.returncode,
        stdout=proc.stdout.decode("utf-8", errors="replace"),
        stderr=proc.stderr.decode("utf-8", errors="replace"),
    )


def validate_remote_name(remote: str) -> str:
    clean = str(remote or "").strip()
    if not clean or clean.startswith("-") or ".." in clean or not REMOTE_NAME_RE.fullmatch(clean):
        raise ReleaseSyncError(f"非法远端名称: {remote!r}")
    return clean


def validate_branch_name(branch: str, *, cwd: Path | None = None, git_dir: Path | None = None) -> str:
    clean = str(branch or "").strip()
    if not clean or clean.startswith("-") or any(ch.isspace() for ch in clean):
        raise ReleaseSyncError(f"非法分支名称: {branch!r}")
    proc = _run_git_text(
        ["check-ref-format", f"refs/heads/{clean}"],
        cwd=cwd,
        git_dir=git_dir,
        check=False,
    )
    if proc.returncode != 0:
        raise ReleaseSyncError(f"分支名不符合 Git ref 规范: {branch!r}")
    return clean


def validate_date_str(date_str: str) -> str:
    clean = str(date_str or "").strip()
    if not DATE_RE.fullmatch(clean):
        raise ReleaseSyncError(f"非法发版日期格式（需 YYYY-MM-DD）: {date_str!r}")
    try:
        datetime.strptime(clean, "%Y-%m-%d")
    except ValueError as exc:
        raise ReleaseSyncError(f"无效日历日期: {date_str!r}") from exc
    return clean


def parse_semver(text: str) -> tuple[int, int, int]:
    clean = str(text or "").strip()
    m = SEMVER_STRICT_RE.fullmatch(clean)
    if not m:
        raise ReleaseSyncError(f"非法 SemVer 版本号（仅允许严格 X.Y.Z）: {text!r}")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def format_semver(ver: tuple[int, int, int]) -> str:
    return f"{ver[0]}.{ver[1]}.{ver[2]}"


def bump_semver(ver: tuple[int, int, int], bump: str) -> tuple[int, int, int]:
    major, minor, patch = ver
    if bump == "minor":
        return major, minor + 1, 0
    if bump == "patch":
        return major, minor, patch + 1
    raise ReleaseSyncError(f"不支持的版本递增级别（仅允许 patch/minor，major 须主人确认）: {bump!r}")


def parse_porcelain_z(raw: bytes) -> list[tuple[str, str, str | None]]:
    """严格解析 `git status --porcelain=v1 -z` 原字节输出（正确消费重命名/拷贝双路径记录）。"""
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
            raise ReleaseSyncError(f"无法解析 git status --porcelain=v1 -z 记录: {rec!r}")
        xy = rec[:2].decode("ascii", errors="strict")
        path = rec[3:].decode("utf-8", errors="surrogateescape").replace("\\", "/")
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            if idx + 1 >= total:
                raise ReleaseSyncError(f"git status 重命名/拷贝记录缺少源路径: {rec!r}")
            orig_path = parts[idx + 1].decode("utf-8", errors="surrogateescape").replace("\\", "/")
            entries.append((xy, path, orig_path))
            idx += 2
        else:
            entries.append((xy, path, None))
            idx += 1
    return entries


def _git_status_entries(repo_root: Path) -> list[tuple[str, str, str | None]]:
    proc = _run_git_bytes(
        ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd=repo_root,
        check=True,
    )
    return parse_porcelain_z(proc.stdout)


def _git_diff_names(repo_root: Path, *, cached: bool = False) -> list[str]:
    args = ["diff"]
    if cached:
        args.append("--cached")
    args.extend(["--name-only", "-z"])
    proc = _run_git_bytes(args, cwd=repo_root, check=True)
    if not proc.stdout:
        return []
    out: list[str] = []
    for item in proc.stdout.split(b"\x00"):
        if not item:
            continue
        out.append(item.decode("utf-8", errors="surrogateescape").replace("\\", "/"))
    return out


def _ensure_repo_regular_file(repo_root: Path, rel_path: str) -> Path:
    root_res = repo_root.resolve()
    target = root_res / rel_path
    if target.is_symlink():
        raise ReleaseSyncError(f"禁止操作符号链接文件: {rel_path}")
    if not target.is_file():
        raise ReleaseSyncError(f"缺少必需仓库文件: {rel_path}")
    resolved = target.resolve()
    try:
        resolved.relative_to(root_res)
    except ValueError as exc:
        raise ReleaseSyncError(f"文件路径逃逸仓库根目录: {rel_path}") from exc
    return target


def assert_strict_lf_bytes(raw: bytes, label: str) -> str:
    """校验文件原字节：非 DLP 密文、无 UTF-8 BOM、合法 UTF-8、纯 LF（crlf=0, cr=0）。"""
    if raw.startswith(DLP_ENCRYPTION_MAGIC):
        raise ReleaseSyncError(f"{label} 命中企业 DLP 加密密文头 (0x88 0x7D)，拒绝读写")
    if raw.startswith(UTF8_BOM):
        raise ReleaseSyncError(f"{label} 包含禁止的 UTF-8 BOM 头")
    if b"\r\n" in raw or b"\r" in raw:
        raise ReleaseSyncError(f"{label} 包含非纯 LF 换行符（检测到 CR/CRLF），请先规范化或配置 core.autocrlf=false")
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ReleaseSyncError(f"{label} 不是合法 UTF-8 文本: {exc}") from exc


def _read_repo_strict_lf_file(repo_root: Path, rel_path: str) -> tuple[bytes, str]:
    target = _ensure_repo_regular_file(repo_root, rel_path)
    raw = target.read_bytes()
    text = assert_strict_lf_bytes(raw, rel_path)
    return raw, text


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    if path.is_symlink():
        raise ReleaseSyncError(f"禁止覆写符号链接目标: {path}")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(path.parent),
            prefix=".autopilot_release_tmp_",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(path))
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _read_external_text_file(path: Path, label: str) -> str:
    if not path.is_file():
        raise ReleaseSyncError(f"{label} 文件不存在: {path}")
    raw = path.read_bytes()
    if raw.startswith(DLP_ENCRYPTION_MAGIC):
        raise ReleaseSyncError(f"{label} 命中企业 DLP 加密密文头 (0x88 0x7D): {path}")
    try:
        text = raw.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as exc:
        raise ReleaseSyncError(f"{label} 不是合法 UTF-8 文件 ({path}): {exc}") from exc
    return text.replace("\r\n", "\n").replace("\r", "\n")


def list_git_tags(repo_root: Path) -> list[str]:
    proc = _run_git_text(["tag", "--list"], cwd=repo_root, check=True)
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def find_latest_release_tag(tags: Sequence[str]) -> tuple[str | None, tuple[int, int, int] | None]:
    best_ver: tuple[int, int, int] | None = None
    best_tag: str | None = None
    for tag in tags:
        m = RELEASE_TAG_RE.fullmatch(tag.strip())
        if not m:
            continue
        ver = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if best_ver is None or ver > best_ver:
            best_ver = ver
            best_tag = tag.strip()
    return best_tag, best_ver


def _update_fence_state(line: str, fence_char: str, fence_len: int) -> tuple[str, int, bool]:
    """更新 Markdown 代码围栏状态，返回 `(new_char, new_len, is_fence_boundary_line)`。"""
    if not fence_char:
        m = FENCE_OPEN_RE.match(line)
        if m:
            tok = m.group(1)
            return tok[0], len(tok), True
        return "", 0, False
    close_re = re.compile(rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}}\s*$")
    if close_re.match(line):
        return "", 0, True
    return fence_char, fence_len, False


def _extract_section_attributed_prs(section_lines: Sequence[str]) -> list[int]:
    """按结构化归属语法解析单个正式版本节的归属 PR 号（杜绝正文交叉引用误污染）。

    规则（按仓库真实 CHANGELOG 演进严格界定）：
    1. **新规范正式归属头（`v2.0.1`..当前及所有 `release_sync.py` 生成节）**：
       仅在版本标题下方的前导区（第一个 `### ` 小节标题或顶层列表项之前，跳过代码围栏与 HTML 注释）
       识别以 `> **PR #N**`（或历史多 PR 头 `> **PR #12 / #13**`）开头的正式归属引用行，
       仅提取加粗归属标记 `**PR #...**` 内的 PR 号，忽略摘要正文及全节 bullet 中的一切 `#M` 交叉引用。
    2. **历史合并归档节（无 `> **PR #...**` 正式前导归属头时，如早期 `v2.1.0`/`v2.3.0` 格式）**：
       仅从顶层列表项（`^ {0,1}[-*] `，合并纯缩进续行但排除嵌套子列表）的行尾归属尾标
       `（#N）` / `(#N)` / `（#12、#13）` 提取归属 PR 号，且显式排除行尾紧邻交叉引用引导词
       （如 `参见 (#42)`、`见 (#42)`、`承接 (#42)`）以及行中交叉引用（如 `承接 PR #42`、`修复 (#42)`）。
    """
    raw_block = "".join(section_lines)
    cleaned_lines = _strip_html_comments_outside_fences(raw_block).splitlines()

    formal_header_prs: list[int] = []
    seen_formal: set[int] = set()
    logical_bullets: list[str] = []

    fence_char = ""
    fence_len = 0
    in_preamble = True
    cur_bullet_idx: int | None = None

    for raw_ln in cleaned_lines:
        ln = raw_ln.rstrip()
        fence_char, fence_len, is_fence = _update_fence_state(ln, fence_char, fence_len)
        if is_fence or fence_char:
            cur_bullet_idx = None
            continue

        stripped = ln.strip()
        if not stripped:
            cur_bullet_idx = None
            continue

        if in_preamble:
            m_hdr = FORMAL_PR_HEADER_RE.match(stripped)
            if m_hdr:
                nums = [int(m_hdr.group(1))]
                extra = m_hdr.group(2) or ""
                for n_str in re.findall(r"#(\d+)", extra):
                    nums.append(int(n_str))
                for n in nums:
                    if n not in seen_formal:
                        seen_formal.add(n)
                        formal_header_prs.append(n)
                continue
            if H3_HEADING_RE.match(stripped) or BULLET_LINE_RE.match(ln):
                in_preamble = False
            elif stripped.startswith(">"):
                continue
            else:
                in_preamble = False

        # 若该节已存在正式归属头，唯一以正式归属头为准，不再扫描正文条目
        if formal_header_prs:
            continue

        if H3_HEADING_RE.match(stripped) or stripped.startswith(">"):
            cur_bullet_idx = None
            continue

        m_bullet = BULLET_LINE_RE.match(ln)
        if m_bullet:
            logical_bullets.append(m_bullet.group(1).strip())
            cur_bullet_idx = len(logical_bullets) - 1
            continue

        if ln.startswith(("  ", "\t")) and cur_bullet_idx is not None:
            # 嵌套子列表不作为父条目的行尾归属尾标
            if stripped.startswith(("- ", "* ")):
                cur_bullet_idx = None
            else:
                logical_bullets[cur_bullet_idx] = logical_bullets[cur_bullet_idx] + " " + stripped
            continue

        cur_bullet_idx = None

    if formal_header_prs:
        return formal_header_prs

    legacy_prs: list[int] = []
    seen_legacy: set[int] = set()
    for bullet in logical_bullets:
        m_tail = LEGACY_BULLET_TRAILING_PR_GROUP_RE.search(bullet)
        if not m_tail:
            continue
        prefix = bullet[: m_tail.start()].rstrip()
        if LEGACY_CROSSREF_PREFIX_RE.search(prefix):
            continue
        grp_text = m_tail.group(1) or m_tail.group(2) or ""
        for n_str in re.findall(r"#(\d+)", grp_text):
            n = int(n_str)
            if n not in seen_legacy:
                seen_legacy.add(n)
                legacy_prs.append(n)
    return legacy_prs


def parse_changelog_structure(text: str) -> ChangelogInfo:
    """结构化解析 CHANGELOG.md：定位 `[Unreleased]`、首个正式版本节与全部已归档 PR 号。"""
    lines = text.splitlines(keepends=True)
    fence_char = ""
    fence_len = 0
    unreleased_idx: int | None = None
    formal_sections: list[tuple[str, int, int]] = []  # (version, line_idx, char_offset)
    offset = 0

    for idx, raw_line in enumerate(lines):
        line = raw_line.rstrip("\n")
        fence_char, fence_len, is_fence = _update_fence_state(line, fence_char, fence_len)
        if not is_fence and not fence_char:
            m = CHANGELOG_H2_RE.match(line)
            if m:
                label = m.group(1).strip()
                if label.lower() == "unreleased":
                    if unreleased_idx is not None:
                        raise ReleaseSyncError("CHANGELOG.md 存在重复的 `## [Unreleased]` 节")
                    unreleased_idx = idx
                elif SEMVER_LOOSE_RE.fullmatch(label):
                    formal_sections.append((label, idx, offset))
        offset += len(raw_line)

    if unreleased_idx is None:
        raise ReleaseSyncError("CHANGELOG.md 缺少 `## [Unreleased]` 锚点节")
    if not formal_sections:
        raise ReleaseSyncError("CHANGELOG.md 缺少正式版本节 `## [X.Y.Z]`")

    if formal_sections[0][1] < unreleased_idx:
        raise ReleaseSyncError("CHANGELOG.md 中存在位于 `## [Unreleased]` 之前的正式版本节")
    after_unreleased = [s for s in formal_sections if s[1] > unreleased_idx]
    if not after_unreleased:
        raise ReleaseSyncError("CHANGELOG.md 中 `## [Unreleased]` 下方不存在正式版本节")

    existing_versions: set[str] = set()
    for ver, _, _ in formal_sections:
        if ver in existing_versions:
            raise ReleaseSyncError(f"CHANGELOG.md 存在重复版本节 `## [{ver}]`")
        existing_versions.add(ver)

    top_version, _, insert_offset = after_unreleased[0]

    archived_prs: dict[int, str] = {}
    for sec_idx, (sec_ver, start_line, _) in enumerate(formal_sections):
        end_line = formal_sections[sec_idx + 1][1] if sec_idx + 1 < len(formal_sections) else len(lines)
        for pr_num in _extract_section_attributed_prs(lines[start_line + 1 : end_line]):
            archived_prs.setdefault(pr_num, sec_ver)

    return ChangelogInfo(
        unreleased_line_idx=unreleased_idx,
        top_version=top_version,
        insert_offset=insert_offset,
        existing_versions=frozenset(existing_versions),
        archived_prs=archived_prs,
    )


def inspect_baseline(repo_root: Path, *, allow_tag_gap: bool = False) -> BaselineState:
    """校验仓库基线一致性：`VERSION` == `README.md` 头部版本 == `CHANGELOG.md` 顶部节 == 最新 `vX.Y.Z` Tag。"""
    ver_bytes, ver_text = _read_repo_strict_lf_file(repo_root, "VERSION")
    base_version = ver_text.strip()
    base_tuple = parse_semver(base_version)

    readme_bytes, readme_text = _read_repo_strict_lf_file(repo_root, "README.md")
    matches = list(README_VERSION_BADGE_RE.finditer(readme_text))
    if len(matches) != 1:
        raise ReleaseSyncError(
            f"README.md 版本徽标 `[VERSION](VERSION)...` 须精确命中 1 次，实际命中 {len(matches)} 次"
        )
    readme_ver = matches[0].group(1)
    if readme_ver != base_version:
        raise ReleaseSyncError(
            f"README.md 头部版本 ({readme_ver!r}) 与 VERSION ({base_version!r}) 不一致，拒绝发版"
        )
    readme_badge_line = readme_text.count("\n", 0, matches[0].start()) + 1
    if readme_badge_line > README_VERSION_MAX_LINE:
        raise ReleaseSyncError(
            f"README.md 版本徽标必须位于前 {README_VERSION_MAX_LINE} 行内，实际位于第 {readme_badge_line} 行"
        )

    cl_bytes, cl_text = _read_repo_strict_lf_file(repo_root, "CHANGELOG.md")
    cl_info = parse_changelog_structure(cl_text)
    if cl_info.top_version != base_version:
        raise ReleaseSyncError(
            f"CHANGELOG.md 顶部首个正式版本节 ({cl_info.top_version!r}) 与 VERSION ({base_version!r}) 不一致"
        )

    tags = list_git_tags(repo_root)
    latest_tag, latest_tag_tuple = find_latest_release_tag(tags)
    tag_gap = latest_tag_tuple != base_tuple
    tag_not_ancestor = False
    if not tag_gap and latest_tag is not None:
        anc = _run_git_text(
            ["merge-base", "--is-ancestor", f"refs/tags/{latest_tag}^{{commit}}", "HEAD"],
            cwd=repo_root,
            check=False,
        )
        if anc.returncode == 1:
            tag_gap = True
            tag_not_ancestor = True
        elif anc.returncode != 0:
            detail = anc.stderr.strip() or anc.stdout.strip() or f"exit={anc.returncode}"
            raise ReleaseSyncError(f"无法校验基线 Tag {latest_tag} 与 HEAD 的祖先关系: {detail}")
    if tag_gap and not allow_tag_gap:
        if tag_not_ancestor:
            raise ReleaseSyncError(
                f"当前最新 Tag {latest_tag} 不在 HEAD 历史祖先链上，基线状态漂移；"
                "默认 fail-closed 中止（仅人工恢复时可显式传入 --allow-tag-gap）"
            )
        raise ReleaseSyncError(
            f"VERSION ({base_version}) 与当前仓库最新 vX.Y.Z Git Tag ({latest_tag or '<无>'}) 漂移；"
            "默认 fail-closed 中止（仅人工恢复时可显式传入 --allow-tag-gap）"
        )

    return BaselineState(
        version=base_version,
        version_tuple=base_tuple,
        latest_tag=latest_tag,
        latest_tag_tuple=latest_tag_tuple,
        all_tags=frozenset(tags),
        tag_gap=tag_gap,
        version_bytes=ver_bytes,
        readme_bytes=readme_bytes,
        readme_text=readme_text,
        readme_badge_line=readme_badge_line,
        changelog_bytes=cl_bytes,
        changelog_text=cl_text,
        changelog_info=cl_info,
    )


def parse_pr_title(
    title: str,
    *,
    override_type: str = "",
    override_scope: str = "",
    override_summary: str = "",
    override_bump: str = "",
) -> ParsedTitle:
    """按 Conventional Commits 解析 PR 标题并计算 SemVer 递增级别（未识别类型默认 fail-closed）。"""
    raw_title = str(title or "").strip()
    if not raw_title:
        raise ReleaseSyncError("PR 标题不能为空")

    eff_bump_override = str(override_bump or "").strip().lower()
    if eff_bump_override and eff_bump_override not in ("patch", "minor"):
        raise ReleaseSyncError(
            f"非法 --bump 值 {override_bump!r}（仅允许 patch 或 minor，major 须主人确认）"
        )

    eff_type_override = str(override_type or "").strip().lower()
    eff_scope_override = str(override_scope or "").strip()
    eff_summary_override = str(override_summary or "").strip()

    m = CONVENTIONAL_TITLE_RE.match(raw_title)
    if m:
        if m.group("bang"):
            raise ReleaseSyncError(
                f"检测到破坏性变更标记 '!' ({raw_title!r})：主版本 MAJOR 递增必须经主人显式确认，自动发版 fail-closed 中止"
            )
        parsed_type = m.group("type").lower()
        parsed_scope = (m.group("scope") or "").strip()
        parsed_summary = m.group("summary").strip()
    else:
        parsed_type = ""
        parsed_scope = ""
        parsed_summary = raw_title

    cc_type = eff_type_override or parsed_type
    cc_scope = eff_scope_override if eff_scope_override else parsed_scope
    if any(ch in cc_scope for ch in ("\r", "\n", "`")):
        raise ReleaseSyncError(f"PR scope 包含非法换行或反引号字符: {cc_scope!r}")
    summary = re.sub(r"\s+", " ", eff_summary_override or parsed_summary).strip()
    summary = TRAILING_PR_SUFFIX_RE.sub("", summary).strip()
    if not summary:
        raise ReleaseSyncError(f"PR 摘要不能为空: {title!r}")

    if cc_type == "chore" and cc_scope.lower() == "release":
        raise ReleaseSyncError(f"禁止将纯发版提交 ({raw_title!r}) 作为业务 PR 再次归档发版")

    if eff_bump_override:
        bump = eff_bump_override
        if not cc_type:
            cc_type = "feat" if bump == "minor" else "chore"
    else:
        if not cc_type:
            raise ReleaseSyncError(
                f"PR 标题不符合 Conventional Commits 规范 (`<type>(<scope>): <summary>`): {raw_title!r}；"
                "如需强制指定递增级别，请显式传入 --bump patch|minor"
            )
        if cc_type in MINOR_TYPES:
            bump = "minor"
        elif cc_type in PATCH_TYPES:
            bump = "patch"
        else:
            raise ReleaseSyncError(
                f"未识别的 Conventional Commits 类型 {cc_type!r} (标题: {raw_title!r})；"
                f"已识别类型: {sorted(KNOWN_TYPES)}；否则须显式传入 --bump patch|minor"
            )

    return ParsedTitle(cc_type=cc_type, cc_scope=cc_scope, summary=summary, bump=bump)


def _canonicalize_section_name(raw_name: str) -> str:
    norm = re.sub(r"\s+", " ", str(raw_name or "").strip()).lower()
    if norm in SECTION_ALIASES:
        return SECTION_ALIASES[norm]
    raise ReleaseSyncError(
        f"未识别的 Changelog 分类小节 {raw_name!r}；允许分类: {', '.join(CANONICAL_SECTION_ORDER)}"
    )


def _strip_html_comments_outside_fences(text: str) -> str:
    """仅在代码围栏之外移除单行/多行 HTML 注释，避免误删代码块示例。"""
    lines = text.splitlines(keepends=True)
    out_chunks: list[str] = []
    plain_buf: list[str] = []
    fence_char = ""
    fence_len = 0

    def _flush_plain() -> None:
        if plain_buf:
            chunk = "".join(plain_buf)
            chunk = re.sub(r"<!--.*?-->", "", chunk, flags=re.DOTALL)
            out_chunks.append(chunk)
            plain_buf.clear()

    for raw_line in lines:
        ln = raw_line.rstrip("\n")
        new_char, new_len, is_boundary = _update_fence_state(ln, fence_char, fence_len)
        if is_boundary and not fence_char:
            _flush_plain()
            out_chunks.append(raw_line)
        elif fence_char:
            out_chunks.append(raw_line)
        else:
            plain_buf.append(raw_line)
        fence_char, fence_len = new_char, new_len

    _flush_plain()
    return "".join(out_chunks)


def _clean_and_validate_bullet(raw_item: str) -> str:
    text = re.sub(r"\s+", " ", str(raw_item or "").strip())
    if not text or PLACEHOLDER_BULLET_RE.fullmatch(text):
        raise ReleaseSyncError(f"Changelog 条目为空或为无效占位符: {raw_item!r}")
    return text


def _parse_markdown_notes_block(block: str, *, default_section: str) -> dict[str, list[str]]:
    cleaned = _strip_html_comments_outside_fences(block)
    lines = cleaned.splitlines()
    sections: dict[str, list[str]] = {}
    current_section: str | None = None
    current_bullet_idx: int | None = None
    fence_char = ""
    fence_len = 0

    for raw_line in lines:
        line = raw_line.rstrip()
        fence_char, fence_len, is_boundary = _update_fence_state(line, fence_char, fence_len)
        if is_boundary or fence_char:
            continue
        stripped = line.strip()
        if not stripped:
            current_bullet_idx = None
            continue
        if CHANGELOG_BODY_H2_RE.match(stripped):
            current_bullet_idx = None
            continue
        if stripped.startswith(">"):
            current_bullet_idx = None
            continue
        m_h3 = H3_HEADING_RE.match(stripped)
        if m_h3:
            current_section = _canonicalize_section_name(m_h3.group(1))
            sections.setdefault(current_section, [])
            current_bullet_idx = None
            continue
        m_bullet = BULLET_LINE_RE.match(line)
        if m_bullet:
            item = _clean_and_validate_bullet(m_bullet.group(1))
            sec = current_section or default_section
            sections.setdefault(sec, []).append(item)
            current_bullet_idx = len(sections[sec]) - 1
            continue
        if line.startswith(("  ", "\t")) and current_bullet_idx is not None:
            sec = current_section or default_section
            cont = stripped[2:].strip() if stripped.startswith(("- ", "* ")) else stripped
            if cont:
                sections[sec][current_bullet_idx] = sections[sec][current_bullet_idx] + " " + cont
            continue
        if PLACEHOLDER_BULLET_RE.fullmatch(stripped):
            raise ReleaseSyncError(f"Changelog 明细仅包含占位符 {stripped!r}，拒绝生成低质量记录")
        raise ReleaseSyncError(f"Changelog 明细包含无法归类的非列表行: {stripped!r}")

    return {k: v for k, v in sections.items() if v}


def extract_changelog_from_pr_body(body: str, *, default_section: str) -> dict[str, list[str]]:
    """从 PR 正文中提取非空 `## Changelog` 段落（完整识别代码围栏，防止伪标题截断）。"""
    text = str(body or "").replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        return {}
    lines = text.splitlines()
    fence_char = ""
    fence_len = 0
    in_changelog = False
    collected: list[str] = []

    for line in lines:
        fence_char, fence_len, is_boundary = _update_fence_state(line, fence_char, fence_len)
        if not is_boundary and not fence_char:
            if not in_changelog:
                if CHANGELOG_BODY_H2_RE.match(line.strip()):
                    in_changelog = True
                continue
            if ANY_H1_H2_RE.match(line.strip()):
                break
        if in_changelog:
            collected.append(line)

    if not in_changelog:
        return {}
    block = "\n".join(collected)
    if not _strip_html_comments_outside_fences(block).strip():
        return {}
    return _parse_markdown_notes_block(block, default_section=default_section)


def parse_json_notes_payload(payload: Any) -> tuple[dict[str, list[str]], str]:
    """解析 JSON 格式的 Changelog 明细（支持 `{section: [...]}` 或 `{"summary": ..., "sections": {...}}`）。"""
    if not isinstance(payload, dict):
        raise ReleaseSyncError(f"JSON notes 顶层必须为对象，实际为 {type(payload).__name__}")
    summary_override = ""
    raw_sections: dict[str, Any]
    if "sections" in payload:
        unknown_top = [
            k for k in payload.keys()
            if k not in ("sections", "summary") and not str(k).startswith("_")
        ]
        if unknown_top:
            raise ReleaseSyncError(f"JSON notes 包含未知顶层字段: {unknown_top}")
        if not isinstance(payload["sections"], dict):
            raise ReleaseSyncError("JSON notes 的 `sections` 字段必须为对象")
        raw_sections = payload["sections"]
        if "summary" in payload and payload["summary"] is not None:
            if not isinstance(payload["summary"], str):
                raise ReleaseSyncError("JSON notes 的 `summary` 字段必须为字符串")
            summary_override = payload["summary"].strip()
    else:
        raw_sections = {}
        for k, v in payload.items():
            if str(k).startswith("_"):
                continue
            if k == "summary":
                if v is not None:
                    if not isinstance(v, str):
                        raise ReleaseSyncError("JSON notes 的 `summary` 字段必须为字符串")
                    summary_override = v.strip()
                continue
            raw_sections[k] = v

    sections: dict[str, list[str]] = {}
    for sec_key, items in raw_sections.items():
        canon = _canonicalize_section_name(sec_key)
        if not isinstance(items, list):
            raise ReleaseSyncError(f"JSON notes 分类 {sec_key!r} 必须为字符串数组")
        cleaned_items: list[str] = []
        for idx, it in enumerate(items):
            if not isinstance(it, str):
                raise ReleaseSyncError(f"JSON notes 分类 {sec_key!r} 第 {idx} 项必须为字符串")
            cleaned_items.append(_clean_and_validate_bullet(it))
        if cleaned_items:
            sections.setdefault(canon, []).extend(cleaned_items)

    return sections, summary_override


def parse_notes_content(
    raw_content: Any,
    *,
    is_json: bool,
    default_section: str,
) -> tuple[dict[str, list[str]], str]:
    if isinstance(raw_content, dict):
        return parse_json_notes_payload(raw_content)
    if not isinstance(raw_content, str):
        raise ReleaseSyncError(f"notes 内容必须为字符串或 JSON 对象，实际为 {type(raw_content).__name__}")
    text = raw_content.replace("\r\n", "\n").replace("\r", "\n")
    stripped = text.strip()
    if not stripped:
        return {}, ""
    if is_json or stripped.startswith("{") or stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
        except ValueError as exc:
            raise ReleaseSyncError(f"无法解析 JSON notes: {exc}") from exc
        return parse_json_notes_payload(parsed)
    return _parse_markdown_notes_block(text, default_section=default_section), ""


def normalize_bullet_pr_tag(item: str, pr_number: int) -> str:
    clean = item.strip()
    m = BULLET_TRAILING_PR_RE.search(clean)
    if m:
        existing_num = int(m.group(1) or m.group(2))
        if existing_num == pr_number:
            return clean[: m.start()].rstrip() + f"（#{pr_number}）"
    return f"{clean}（#{pr_number}）"


def resolve_pr_notes(
    spec: PRSpec,
    *,
    default_section: str,
) -> tuple[dict[str, list[str]], str, str]:
    """按双档优先级解析 Changelog 明细：显式 notes-file/notes > PR 正文 `## Changelog` > fail-closed。"""
    if spec.has_explicit_notes:
        sections, summary_override = parse_notes_content(
            spec.notes_raw,
            is_json=spec.notes_is_json,
            default_section=default_section,
        )
        if not sections:
            raise ReleaseSyncError(f"PR #{spec.pr} 显式传入的 --notes-file/notes 不包含有效变更条目")
        source = "notes-file"
    elif spec.body.strip():
        sections = extract_changelog_from_pr_body(spec.body, default_section=default_section)
        summary_override = ""
        if not sections:
            raise ReleaseSyncError(
                f"PR #{spec.pr} 正文中未找到非空 `## Changelog` 段落，且未提供 `--notes-file`；"
                "为避免生成低质量笼统单行记录，请传入 `--notes-file <md_or_json>`"
            )
        source = "pr-body"
    else:
        raise ReleaseSyncError(
            f"PR #{spec.pr} 未提供 `--notes-file` 且缺少含 `## Changelog` 的 PR 正文；"
            "请显式传入 `--notes-file <md_or_json>` 或 `--body-file <pr_body.md>`"
        )

    ordered: dict[str, list[str]] = {}
    for canon_key in CANONICAL_SECTION_ORDER:
        items = sections.get(canon_key)
        if items:
            ordered[canon_key] = [normalize_bullet_pr_tag(it, spec.pr) for it in items]
    if not ordered:
        raise ReleaseSyncError(f"PR #{spec.pr} 解析后无有效 Changelog 条目")
    return ordered, summary_override, source


def render_version_section(
    *,
    version: str,
    date: str,
    pr: int,
    type_scope_label: str,
    summary: str,
    sections: dict[str, list[str]],
) -> str:
    lines: list[str] = [
        f"## [{version}] - {date}",
        "",
        f"> **PR #{pr}**（`{type_scope_label}`）：{summary}",
    ]
    for canon_key in CANONICAL_SECTION_ORDER:
        items = sections.get(canon_key)
        if not items:
            continue
        lines.append("")
        lines.append(CANONICAL_SECTION_HEADING[canon_key])
        for item in items:
            lines.append(f"- {item}")
    return "\n".join(lines)


def apply_readme_version_update(readme_text: str, new_version: str) -> tuple[str, int]:
    """精准替换 README.md 头部版本徽标中的版本号，并硬断言全文件仅此单行变化。"""
    matches = list(README_VERSION_BADGE_RE.finditer(readme_text))
    if len(matches) != 1:
        raise ReleaseSyncError(
            f"README.md 版本徽标须精确命中 1 次，实际命中 {len(matches)} 次"
        )
    m = matches[0]
    new_text = readme_text[: m.start(1)] + new_version + readme_text[m.end(1) :]
    old_lines = readme_text.splitlines()
    new_lines = new_text.splitlines()
    if len(old_lines) != len(new_lines):
        raise ReleaseSyncError("README.md 更新后行数发生变化，违反单行精确替换不变量")
    changed = [i for i, (a, b) in enumerate(zip(old_lines, new_lines), 1) if a != b]
    expected_line = readme_text.count("\n", 0, m.start()) + 1
    if expected_line > README_VERSION_MAX_LINE:
        raise ReleaseSyncError(
            f"README.md 版本徽标仅允许位于前 {README_VERSION_MAX_LINE} 行内，实际位于第 {expected_line} 行"
        )
    if changed != [expected_line]:
        raise ReleaseSyncError(
            f"README.md 预期仅第 {expected_line} 行变更，实际变更行: {changed}"
        )
    return new_text, expected_line


def apply_changelog_insert(
    changelog_text: str,
    info: ChangelogInfo,
    blocks_newest_first: Sequence[str],
) -> str:
    """在 `## [Unreleased]` 注释行下方、首个既有正式版本节上方按倒序插入新版本节。"""
    prefix = changelog_text[: info.insert_offset].rstrip("\n")
    suffix = changelog_text[info.insert_offset :]
    inserted = "\n\n".join(blocks_newest_first)
    out = f"{prefix}\n\n{inserted}\n\n{suffix}"
    if not out.endswith("\n"):
        out += "\n"
    return out


def build_release_plan(
    repo_root: Path,
    pr_specs: Sequence[PRSpec],
    *,
    default_date: str,
    allow_tag_gap: bool = False,
    skip_archived: bool = False,
) -> ReleasePlan:
    """零磁盘写入构建发版计划。"""
    if not pr_specs:
        raise ReleaseSyncError("至少需要提供 1 个业务 PR 才能生成发版计划")
    validated_default_date = validate_date_str(default_date)
    baseline = inspect_baseline(repo_root, allow_tag_gap=allow_tag_gap)

    seen_prs: set[int] = set()
    for spec in pr_specs:
        if spec.pr <= 0:
            raise ReleaseSyncError(f"PR 编号必须为正整数，实际为 {spec.pr!r}")
        if spec.pr in seen_prs:
            raise ReleaseSyncError(f"输入批次中存在重复 PR 编号 #{spec.pr}")
        seen_prs.add(spec.pr)

    skipped: list[dict[str, Any]] = []
    active_specs: list[PRSpec] = []
    for spec in pr_specs:
        if spec.pr in baseline.changelog_info.archived_prs:
            existing_ver = baseline.changelog_info.archived_prs[spec.pr]
            if skip_archived:
                skipped.append({"pr": spec.pr, "reason": "already-archived", "existing_version": existing_ver})
                continue
            raise ReleaseSyncError(
                f"PR #{spec.pr} 已归档于 CHANGELOG.md 版本节 `## [{existing_ver}]`，拒绝重复归档"
            )
        active_specs.append(spec)

    if not active_specs:
        return ReleasePlan(
            baseline=baseline,
            releases=(),
            skipped_prs=tuple(skipped),
            final_version=baseline.version,
            date=validated_default_date,
            changelog_fragment="",
        )

    cur_tuple = baseline.version_tuple
    cumulative_blocks_newest_first: list[str] = []
    planned: list[PlannedRelease] = []

    for spec in active_specs:
        entry_date = validate_date_str(spec.date) if spec.date else validated_default_date
        parsed_title = parse_pr_title(
            spec.title,
            override_type=spec.override_type,
            override_scope=spec.override_scope,
            override_summary=spec.override_summary,
            override_bump=spec.override_bump,
        )
        default_sec = DEFAULT_SECTION_BY_TYPE.get(parsed_title.cc_type, "Docs & Chore")
        sections, notes_summary, notes_source = resolve_pr_notes(spec, default_section=default_sec)
        final_summary = re.sub(
            r"\s+",
            " ",
            spec.override_summary.strip() or notes_summary or parsed_title.summary,
        ).strip()
        final_summary = TRAILING_PR_SUFFIX_RE.sub("", final_summary).strip()
        if not final_summary:
            raise ReleaseSyncError(f"PR #{spec.pr} 摘要不能为空")

        next_tuple = bump_semver(cur_tuple, parsed_title.bump)
        next_ver = format_semver(next_tuple)
        next_tag = f"v{next_ver}"

        if next_ver in baseline.changelog_info.existing_versions:
            raise ReleaseSyncError(f"目标版本 `## [{next_ver}]` 已存在于 CHANGELOG.md，拒绝冲突覆盖")
        if next_tag in baseline.all_tags:
            raise ReleaseSyncError(f"目标 Git Tag `{next_tag}` 已存在，拒绝冲突覆盖")
        if baseline.latest_tag_tuple is not None and next_tuple <= baseline.latest_tag_tuple:
            raise ReleaseSyncError(
                f"计算得到的新版本 {next_ver} 不大于现有最新 Tag {baseline.latest_tag}，拒绝回退"
            )

        snippet = render_version_section(
            version=next_ver,
            date=entry_date,
            pr=spec.pr,
            type_scope_label=parsed_title.type_scope_label,
            summary=final_summary,
            sections=sections,
        )
        # 倒序插在最前面：最新合入的 PR 位于 CHANGELOG 最顶部
        cumulative_blocks_newest_first.insert(0, snippet)

        step_ver_bytes = f"{next_ver}\n".encode("utf-8")
        step_readme_text, _ = apply_readme_version_update(baseline.readme_text, next_ver)
        step_readme_bytes = step_readme_text.encode("utf-8")
        step_cl_text = apply_changelog_insert(
            baseline.changelog_text,
            baseline.changelog_info,
            cumulative_blocks_newest_first,
        )
        step_cl_bytes = step_cl_text.encode("utf-8")

        assert_strict_lf_bytes(step_ver_bytes, "VERSION(planned)")
        assert_strict_lf_bytes(step_readme_bytes, "README.md(planned)")
        assert_strict_lf_bytes(step_cl_bytes, "CHANGELOG.md(planned)")

        planned.append(
            PlannedRelease(
                pr=spec.pr,
                title=spec.title.strip(),
                cc_type=parsed_title.cc_type,
                cc_scope=parsed_title.cc_scope,
                type_scope_label=parsed_title.type_scope_label,
                summary=final_summary,
                bump=parsed_title.bump,
                version=next_ver,
                version_tuple=next_tuple,
                tag=next_tag,
                date=entry_date,
                notes_source=notes_source,
                sections=sections,
                changelog_snippet=snippet,
                step_version_bytes=step_ver_bytes,
                step_readme_bytes=step_readme_bytes,
                step_changelog_bytes=step_cl_bytes,
            )
        )
        cur_tuple = next_tuple

    return ReleasePlan(
        baseline=baseline,
        releases=tuple(planned),
        skipped_prs=tuple(skipped),
        final_version=planned[-1].version,
        date=planned[-1].date,
        changelog_fragment="\n\n".join(cumulative_blocks_newest_first),
    )


def format_plan_json(plan: ReleasePlan) -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "command": "plan",
        "ok": True,
        "noop": len(plan.releases) == 0,
        "base_version": plan.baseline.version,
        "latest_tag": plan.baseline.latest_tag,
        "tag_gap": plan.baseline.tag_gap,
        "final_version": plan.final_version,
        "date": plan.date,
        "files": list(ALLOWED_RELEASE_FILES) if plan.releases else [],
        "skipped_prs": list(plan.skipped_prs),
        "releases": [
            {
                "pr": rel.pr,
                "title": rel.title,
                "type": rel.cc_type,
                "scope": rel.cc_scope,
                "summary": rel.summary,
                "bump": rel.bump,
                "version": rel.version,
                "tag": rel.tag,
                "date": rel.date,
                "notes_source": rel.notes_source,
                "sections": rel.sections,
                "changelog_snippet": rel.changelog_snippet,
            }
            for rel in plan.releases
        ],
        "changelog_fragment": plan.changelog_fragment,
    }


def _resolve_repo_worktree_root(repo_dir: Path) -> Path:
    if not repo_dir.exists() or not repo_dir.is_dir():
        raise ReleaseSyncError(f"仓库工作树目录不存在: {repo_dir}")
    inside = _run_git_text(["rev-parse", "--is-inside-work-tree"], cwd=repo_dir, check=False)
    if inside.returncode != 0 or inside.stdout.strip().lower() != "true":
        raise ReleaseSyncError(f"目标目录不是有效的 Git 工作树: {repo_dir}")
    top = _run_git_text(["rev-parse", "--show-toplevel"], cwd=repo_dir, check=True).stdout.strip()
    top_res = Path(top).resolve()
    given_res = repo_dir.resolve()
    if given_res != top_res:
        raise ReleaseSyncError(
            f"--repo-dir 必须指向 Git 仓库根目录（传入 {given_res}，实际仓库根 {top_res}）"
        )
    return top_res


def _assert_clean_worktree_before_apply(repo_root: Path) -> None:
    entries = _git_status_entries(repo_root)
    if not entries:
        return
    unauthorized = [p for _, p, _ in entries if p not in ALLOWED_RELEASE_FILES_SET]
    all_paths = [f"{xy.strip() or '??'} {p}" for xy, p, _ in entries]
    if unauthorized:
        raise ReleaseSyncError(
            f"工作树存在白名单 {sorted(ALLOWED_RELEASE_FILES_SET)} 之外的未授权改动/未跟踪文件: {unauthorized} "
            f"(全部状态: {all_paths})"
        )
    raise ReleaseSyncError(
        f"发版前工作树必须完全干净，当前存在未提交改动: {all_paths}"
    )


def _generate_tx_id() -> str:
    return f"{datetime.now().strftime('%Y%m%dT%H%M%S')}-{os.getpid()}-{uuid.uuid4().hex[:12]}"


def _validate_oid(oid: str, context: str) -> str:
    clean = str(oid or "").strip().lower()
    if not HEX_OID_RE.fullmatch(clean):
        raise ReleaseSyncError(f"{context} 返回非法 Git 对象 ID: {oid!r}")
    return clean


def _git_diff_tree_names(repo_root: Path, commit_oid: str) -> list[str]:
    proc = _run_git_bytes(
        ["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", "-z", commit_oid],
        cwd=repo_root,
        check=True,
    )
    if not proc.stdout:
        return []
    return [
        tok.decode("utf-8", errors="surrogateescape").replace("\\", "/")
        for tok in proc.stdout.split(b"\x00")
        if tok
    ]


def _git_cat_blob(repo_root: Path, spec: str) -> bytes:
    return _run_git_bytes(["cat-file", "blob", spec], cwd=repo_root, check=True).stdout


def _git_ls_remote(
    remote: str,
    ref_patterns: Sequence[str],
    *,
    cwd: Path | None = None,
    git_dir: Path | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """只读查询远端精确引用 OID，返回 `(refs, peeled_refs)`。"""
    args = ["ls-remote", "--", remote, *ref_patterns]
    proc = _run_git_text(args, cwd=cwd, git_dir=git_dir, check=True)
    refs: dict[str, str] = {}
    peeled: dict[str, str] = {}
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split("\t", 1)
        if len(parts) != 2:
            raise ReleaseSyncError(f"无法解析 git ls-remote 输出行: {raw_line!r}")
        oid = _validate_oid(parts[0], "git ls-remote")
        refname = parts[1].strip()
        if refname.endswith("^{}"):
            peeled[refname[:-3]] = oid
        else:
            refs[refname] = oid
    return refs, peeled


def _cleanup_tx_refs(
    tx_refs: Sequence[tuple[str, str]],
    *,
    cwd: Path | None = None,
    git_dir: Path | None = None,
) -> None:
    """按精确对象 ID 删除事务命名空间 `refs/autopilot-release-tx/<tx_id>/*` 下的全部暂存引用。"""
    for refname, expected_oid in reversed(tx_refs):
        if not refname.startswith(f"{TX_REF_PREFIX}/"):
            continue
        _run_git_text(
            ["update-ref", "-d", refname, expected_oid],
            cwd=cwd,
            git_dir=git_dir,
            check=False,
        )


def _create_annotated_tag_object(
    wt_dir: Path,
    *,
    commit_sha: str,
    tag_name: str,
    message: str,
) -> str:
    """通过 `git mktag` 构造真实附注 Tag 对象（不提前写入共享 `refs/tags/*`）。"""
    if not RELEASE_TAG_RE.fullmatch(tag_name):
        raise ReleaseSyncError(f"非法发版 Tag 名称: {tag_name!r}")
    oid = _validate_oid(commit_sha, "annotated tag target commit")
    ident = _run_git_text([*_git_identity_args(wt_dir), "var", "GIT_COMMITTER_IDENT"], cwd=wt_dir, check=True).stdout.strip()
    if not ident:
        raise ReleaseSyncError("无法解析 GIT_COMMITTER_IDENT，无法构造附注 Tag 对象")
    clean_msg = message.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n") + "\n"
    payload = (
        f"object {oid}\n"
        f"type commit\n"
        f"tag {tag_name}\n"
        f"tagger {ident}\n"
        f"\n"
        f"{clean_msg}"
    ).encode("utf-8")
    tag_oid = _validate_oid(
        _run_git_text(["mktag"], cwd=wt_dir, check=True, input_bytes=payload).stdout.strip(),
        f"git mktag ({tag_name})",
    )
    obj_type = _run_git_text(["cat-file", "-t", tag_oid], cwd=wt_dir, check=True).stdout.strip()
    if obj_type != "tag":
        raise ReleaseSyncError(f"生成的对象 {tag_oid} 类型为 {obj_type!r}，期望附注 tag")
    peeled = _validate_oid(
        _run_git_text(["rev-parse", f"{tag_oid}^{{commit}}"], cwd=wt_dir, check=True).stdout.strip(),
        f"tag peel ({tag_name})",
    )
    if peeled != oid:
        raise ReleaseSyncError(f"附注 Tag {tag_name} ({tag_oid[:12]}) 指向 {peeled[:12]}，与目标提交 {oid[:12]} 不一致")
    return tag_oid


def _assert_post_write_invariants(
    repo_root: Path,
    *,
    original_readme_bytes: bytes,
    expected_readme_line: int,
) -> None:
    if expected_readme_line < 1 or expected_readme_line > README_VERSION_MAX_LINE:
        raise ReleaseSyncError(
            f"README.md 版本徽标仅允许位于前 {README_VERSION_MAX_LINE} 行内，实际为第 {expected_readme_line} 行"
        )
    entries = _git_status_entries(repo_root)
    untracked = [p for xy, p, _ in entries if xy == "??"]
    if untracked:
        raise ReleaseSyncError(f"检测到未跟踪文件（严禁混入白名单外文件）: {untracked}")
    status_paths = {p for _, p, _ in entries}
    bad_status = sorted(status_paths - ALLOWED_RELEASE_FILES_SET)
    if bad_status:
        raise ReleaseSyncError(
            f"git status 检测到白名单 {sorted(ALLOWED_RELEASE_FILES_SET)} 之外的改动文件: {bad_status}"
        )
    for is_cached in (False, True):
        diff_paths = set(_git_diff_names(repo_root, cached=is_cached))
        bad_diff = sorted(diff_paths - ALLOWED_RELEASE_FILES_SET)
        if bad_diff:
            label = "git diff --cached" if is_cached else "git diff"
            raise ReleaseSyncError(
                f"{label} 检测到白名单 {sorted(ALLOWED_RELEASE_FILES_SET)} 之外的改动文件: {bad_diff}"
            )

    for rel in ALLOWED_RELEASE_FILES:
        raw, _ = _read_repo_strict_lf_file(repo_root, rel)
        if not raw.endswith(b"\n"):
            raise ReleaseSyncError(f"{rel} 必须以 LF 换行符结尾")

    new_readme_text = (repo_root / "README.md").read_bytes().decode("utf-8", errors="strict")
    old_readme_text = original_readme_bytes.decode("utf-8", errors="strict")
    old_lines = old_readme_text.splitlines()
    new_lines = new_readme_text.splitlines()
    if len(old_lines) != len(new_lines):
        raise ReleaseSyncError("README.md 写盘后行数发生漂移")
    changed = [i for i, (a, b) in enumerate(zip(old_lines, new_lines), 1) if a != b]
    if changed != [expected_readme_line]:
        raise ReleaseSyncError(
            f"README.md 写盘后仅允许第 {expected_readme_line} 行变更，实际变更行: {changed}"
        )


def _run_mandatory_checks(repo_root: Path, _step: PlannedRelease | None = None) -> list[str]:
    expected_scripts = _resolve_mandatory_check_scripts(repo_root)
    executed: list[str] = []
    for rel in expected_scripts:
        script_path = _ensure_repo_regular_file(repo_root, rel)
        try:
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(script_path)],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ReleaseSyncError(f"本地强制校验超时 ({exc.timeout}s): {rel}") from exc
        except OSError as exc:
            raise ReleaseSyncError(f"无法启动本地强制校验 {rel}: {exc}") from exc
        if proc.returncode != 0:
            tail_err = (proc.stderr or "").strip()[-1200:]
            tail_out = (proc.stdout or "").strip()[-1200:]
            raise ReleaseSyncError(
                f"本地强制校验失败: {rel} (exit={proc.returncode})\n"
                f"STDOUT:\n{tail_out}\nSTDERR:\n{tail_err}"
            )
        executed.append(rel)
    return executed


def _write_release_triplet(
    repo_root: Path,
    *,
    version_bytes: bytes,
    readme_bytes: bytes,
    changelog_bytes: bytes,
) -> None:
    _atomic_write_bytes(repo_root / "VERSION", version_bytes)
    _atomic_write_bytes(repo_root / "README.md", readme_bytes)
    _atomic_write_bytes(repo_root / "CHANGELOG.md", changelog_bytes)


def _assert_repo_branch_and_resolve_base(
    repo_root: Path,
    *,
    remote: str,
    branch: str,
    push: bool,
    no_fetch: bool,
    allow_detached: bool,
    tx_prefix: str,
    tx_refs: list[tuple[str, str]],
) -> str:
    """校验普通工作树状态并解析隔离事务基线 OID。

    - `--push` 模式：严禁 `--no-fetch` / `--allow-detached` / detached HEAD / 非目标分支；
      先将 `remote/branch` 拉入私有事务引用 `{tx_prefix}/remote-base`，再比对本地 `HEAD`
      与远端基线 OID：本地领先、落后、分叉一律 fail-closed 拒绝，绝不夹带任何本地业务提交。
    - 非推送模式：校验工作树干净与分支守门后，以当前 `HEAD` 作为隔离演练基线（绝不修改原分支）。
    """
    _assert_clean_worktree_before_apply(repo_root)
    cur = _run_git_text(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root, check=True).stdout.strip()

    if push:
        if allow_detached:
            raise ReleaseSyncError("禁止在 --push 模式下使用 --allow-detached")
        if no_fetch:
            raise ReleaseSyncError("禁止在 --push 模式下使用 --no-fetch：必须先拉取确认远端主线精确基线")
        if cur == "HEAD":
            raise ReleaseSyncError(
                f"当前处于 detached HEAD，拒绝在普通工作树执行 --push 发版；"
                f"请先切回 {branch!r} 并对齐 {remote}/{branch}，或改用 --bare-cache"
            )
        if cur != branch:
            raise ReleaseSyncError(
                f"禁止在非目标分支 {cur!r} 上执行发版推送（期望目标分支 {branch!r}）"
            )

        _run_git_text(["remote", "get-url", "--", remote], cwd=repo_root, check=True)
        tx_remote_base_ref = f"{tx_prefix}/remote-base"
        _run_git_text(
            ["fetch", "--no-tags", remote, f"+refs/heads/{branch}:{tx_remote_base_ref}"],
            cwd=repo_root,
            check=True,
        )
        remote_base_oid = _validate_oid(
            _run_git_text(
                ["rev-parse", "--verify", f"{tx_remote_base_ref}^{{commit}}"],
                cwd=repo_root,
                check=True,
            ).stdout.strip(),
            f"remote base ({remote}/{branch})",
        )
        tx_refs.append((tx_remote_base_ref, remote_base_oid))

        local_head_oid = _validate_oid(
            _run_git_text(["rev-parse", "--verify", "HEAD^{commit}"], cwd=repo_root, check=True).stdout.strip(),
            "local HEAD",
        )
        counts = _run_git_text(
            ["rev-list", "--left-right", "--count", f"{local_head_oid}...{remote_base_oid}"],
            cwd=repo_root,
            check=True,
        ).stdout.strip().split()
        if len(counts) != 2:
            raise ReleaseSyncError(f"无法解析本地与远端提交偏移计数: {counts!r}")
        ahead, behind = int(counts[0]), int(counts[1])
        if ahead > 0 and behind == 0:
            raise ReleaseSyncError(
                f"本地分支 {branch!r} 领先远端 {remote}/{branch} {ahead} 个未推送提交"
                f"（本地 {local_head_oid[:12]} vs 远端 {remote_base_oid[:12]}），"
                "拒绝发版推送以防误推未审业务提交；请先对齐远端或改用 --bare-cache"
            )
        if ahead == 0 and behind > 0:
            raise ReleaseSyncError(
                f"本地分支 {branch!r} 落后远端 {remote}/{branch} {behind} 个提交"
                f"（本地 {local_head_oid[:12]} vs 远端 {remote_base_oid[:12]}），"
                "拒绝发版推送；请先同步远端或改用 --bare-cache"
            )
        if ahead > 0 and behind > 0:
            raise ReleaseSyncError(
                f"本地分支 {branch!r} 与远端 {remote}/{branch} 已分叉（领先 {ahead} / 落后 {behind}，"
                f"本地 {local_head_oid[:12]} vs 远端 {remote_base_oid[:12]}），"
                "拒绝发版推送；请先对齐远端或改用 --bare-cache"
            )
        if local_head_oid != remote_base_oid:
            raise ReleaseSyncError(
                f"本地 {branch!r} ({local_head_oid[:12]}) 与远端 {remote}/{branch} ({remote_base_oid[:12]}) OID 不一致，拒绝推送"
            )
        return remote_base_oid

    # 非推送本地演练模式
    if cur == "HEAD":
        if not allow_detached:
            head_sha = _run_git_text(["rev-parse", "HEAD"], cwd=repo_root, check=True).stdout.strip()
            raise ReleaseSyncError(
                f"当前处于 detached HEAD ({head_sha[:12]})，拒绝发版演练"
                f"（请切回 {branch!r} 分支，或仅在非推送测试时显式传入 --allow-detached）"
            )
    elif cur != branch:
        raise ReleaseSyncError(
            f"禁止在非目标分支 {cur!r} 上执行发版 apply（期望目标分支 {branch!r}）"
        )
    return _validate_oid(
        _run_git_text(["rev-parse", "--verify", "HEAD^{commit}"], cwd=repo_root, check=True).stdout.strip(),
        "local HEAD",
    )


def _verify_remote_tags_before_push(
    plan: ReleasePlan,
    *,
    remote: str,
    allow_tag_gap: bool,
    cwd: Path | None = None,
    git_dir: Path | None = None,
    ls_remote_runner: Callable[..., tuple[dict[str, str], dict[str, str]]] | None = None,
) -> None:
    """只读检查远端已有 Tag，拦截目标 Tag 冲突与远端基线 Tag 漂移。"""
    runner = ls_remote_runner or _git_ls_remote
    remote_refs, _ = runner(remote, ["refs/tags/*"], cwd=cwd, git_dir=git_dir)
    remote_tag_names = {
        ref[len("refs/tags/") :]
        for ref in remote_refs
        if ref.startswith("refs/tags/")
    }
    for step in plan.releases:
        if step.tag in remote_tag_names:
            existing_oid = remote_refs.get(f"refs/tags/{step.tag}", "")
            raise ReleaseSyncError(
                f"远端 {remote} 已存在目标 Tag {step.tag} ({existing_oid[:12]})，拒绝覆盖"
            )
    if not allow_tag_gap:
        remote_latest_tag, remote_latest_tuple = find_latest_release_tag(sorted(remote_tag_names))
        if remote_latest_tuple != plan.baseline.version_tuple:
            raise ReleaseSyncError(
                f"远端 {remote} 最新 vX.Y.Z Tag ({remote_latest_tag or '<无>'}) "
                f"与基线 VERSION ({plan.baseline.version}) 漂移，拒绝推送"
            )


def _verify_tx_commit_chain(
    wt_dir: Path,
    *,
    base_oid: str,
    plan: ReleasePlan,
    release_records: Sequence[dict[str, Any]],
    tx_head_ref: str,
) -> None:
    """推送前双重不变量校验：精确待推提交区间 + 逐提交 3 文件白名单/README 单行/校验树哈希/附注 Tag 证明。"""
    if not release_records or len(release_records) != len(plan.releases):
        raise ReleaseSyncError("发版事务提交记录数量与计划不一致，中止发布")

    final_commit_sha = release_records[-1]["commit_sha"]
    head_ref_oid = _validate_oid(
        _run_git_text(["rev-parse", "--verify", tx_head_ref], cwd=wt_dir, check=True).stdout.strip(),
        "tx head ref",
    )
    if head_ref_oid != final_commit_sha:
        raise ReleaseSyncError(
            f"事务头引用 {tx_head_ref} ({head_ref_oid[:12]}) 与最终提交 ({final_commit_sha[:12]}) 不一致"
        )

    rev_list_out = _run_git_text(
        ["rev-list", "--reverse", f"{base_oid}..{final_commit_sha}"],
        cwd=wt_dir,
        check=True,
    ).stdout
    actual_oids = [ln.strip().lower() for ln in rev_list_out.splitlines() if ln.strip()]
    expected_oids = [rec["commit_sha"] for rec in release_records]
    if actual_oids != expected_oids:
        raise ReleaseSyncError(
            f"待推提交区间 {base_oid[:12]}..{final_commit_sha[:12]} 违反精确生成序列不变量："
            f"实际 {actual_oids} != 期望 {expected_oids}"
        )

    expected_readme_line = plan.baseline.readme_badge_line
    if expected_readme_line < 1 or expected_readme_line > README_VERSION_MAX_LINE:
        raise ReleaseSyncError(
            f"README.md 版本徽标行号越界（须 <= {README_VERSION_MAX_LINE}，实际 {expected_readme_line}）"
        )

    for idx, (step, rec) in enumerate(zip(plan.releases, release_records)):
        commit_sha = rec["commit_sha"]
        expected_parent = base_oid if idx == 0 else release_records[idx - 1]["commit_sha"]

        parent_tokens = (
            _run_git_text(["rev-list", "--parents", "-n", "1", commit_sha], cwd=wt_dir, check=True)
            .stdout.strip()
            .split()
        )
        if parent_tokens != [commit_sha, expected_parent]:
            raise ReleaseSyncError(
                f"待推提交 {commit_sha[:12]} ({step.tag}) 父提交链异常: {parent_tokens} != {[commit_sha, expected_parent]}"
            )

        expected_checks = _resolve_mandatory_check_scripts(wt_dir)
        if not rec.get("checks_passed") or tuple(rec.get("checks_run", ())) != expected_checks:
            raise ReleaseSyncError(
                f"待推提交 {commit_sha[:12]} ({step.tag}) 缺少完整强制校验通过凭证"
            )

        actual_tree = _validate_oid(
            _run_git_text(["rev-parse", f"{commit_sha}^{{tree}}"], cwd=wt_dir, check=True).stdout.strip(),
            f"commit tree ({step.tag})",
        )
        if actual_tree != rec["tree_sha"]:
            raise ReleaseSyncError(
                f"待推提交 {commit_sha[:12]} ({step.tag}) 文件树哈希 {actual_tree[:12]} "
                f"与校验通过树 {rec['tree_sha'][:12]} 不一致"
            )

        changed_files = _git_diff_tree_names(wt_dir, commit_sha)
        changed_set = set(changed_files)
        if not changed_set or not changed_set.issubset(ALLOWED_RELEASE_FILES_SET):
            raise ReleaseSyncError(
                f"待推提交 {commit_sha[:12]} ({step.tag}) 变更文件违反 3 文件白名单: {sorted(changed_set)}"
            )

        for rel, expected_bytes in (
            ("VERSION", step.step_version_bytes),
            ("README.md", step.step_readme_bytes),
            ("CHANGELOG.md", step.step_changelog_bytes),
        ):
            blob_bytes = _git_cat_blob(wt_dir, f"{commit_sha}:{rel}")
            assert_strict_lf_bytes(blob_bytes, f"{commit_sha[:12]}:{rel}")
            if blob_bytes != expected_bytes:
                raise ReleaseSyncError(
                    f"待推提交 {commit_sha[:12]} ({step.tag}) 的 {rel} 内容与计划校验快照不一致"
                )

        parent_readme_text = _git_cat_blob(wt_dir, f"{expected_parent}:README.md").decode("utf-8", errors="strict")
        curr_readme_text = step.step_readme_bytes.decode("utf-8", errors="strict")
        old_lines = parent_readme_text.splitlines()
        new_lines = curr_readme_text.splitlines()
        if len(old_lines) != len(new_lines):
            raise ReleaseSyncError(f"待推提交 {commit_sha[:12]} ({step.tag}) 改变了 README.md 总行数")
        readme_changed = [i for i, (a, b) in enumerate(zip(old_lines, new_lines), 1) if a != b]
        if readme_changed != [expected_readme_line]:
            raise ReleaseSyncError(
                f"待推提交 {commit_sha[:12]} ({step.tag}) 仅允许 README.md 第 {expected_readme_line} 行变更，"
                f"实际变更行: {readme_changed}"
            )

        tx_tag_ref = rec["tx_tag_ref"]
        tag_oid = _validate_oid(
            _run_git_text(["rev-parse", "--verify", tx_tag_ref], cwd=wt_dir, check=True).stdout.strip(),
            f"tx tag ref ({step.tag})",
        )
        if tag_oid != rec["tag_sha"]:
            raise ReleaseSyncError(
                f"事务 Tag 引用 {tx_tag_ref} ({tag_oid[:12]}) 与记录 ({rec['tag_sha'][:12]}) 不一致"
            )
        if _run_git_text(["cat-file", "-t", tx_tag_ref], cwd=wt_dir, check=True).stdout.strip() != "tag":
            raise ReleaseSyncError(f"事务 Tag {tx_tag_ref} 不是附注 Tag 对象")
        if (
            _run_git_text(["rev-parse", f"{tx_tag_ref}^{{commit}}"], cwd=wt_dir, check=True).stdout.strip().lower()
            != commit_sha
        ):
            raise ReleaseSyncError(f"事务 Tag {tx_tag_ref} 未指向提交 {commit_sha[:12]}")


def _reconcile_remote_after_ambiguous_push(
    *,
    remote: str,
    branch: str,
    base_oid: str,
    release_records: Sequence[dict[str, Any]],
    cwd: Path | None = None,
    git_dir: Path | None = None,
    ls_remote_runner: Callable[..., tuple[dict[str, str], dict[str, str]]] | None = None,
) -> tuple[str, str]:
    """推送异常或响应丢失后只读核对远端精确 OID，返回 `(status, detail)`。

    status 枚举：
    - `converged`: 远端分支与全部计划 Tag 均精确等于本次事务 OID（远端已原子生效）
    - `unchanged`: 远端分支仍为 `base_oid` 且零计划 Tag 落地（远端未生效，可直接重试）
    - `remote-advanced`: 远端分支已被并发推进且零计划 Tag 落地（non-ff 拒绝）
    - `partial-or-unknown`: 无法核对远端或出现部分/异构状态
    """
    final_commit_sha = release_records[-1]["commit_sha"]
    head_ref = f"refs/heads/{branch}"
    tag_refs = [f"refs/tags/{rec['tag']}" for rec in release_records]
    runner = ls_remote_runner or _git_ls_remote
    try:
        remote_refs, remote_peeled = runner(remote, [head_ref, *tag_refs], cwd=cwd, git_dir=git_dir)
    except Exception as exc:  # noqa: BLE001
        return "partial-or-unknown", f"只读 ls-remote 核对远端失败: {exc}"

    actual_head = remote_refs.get(head_ref)
    present_tags = {t: remote_refs[t] for t in tag_refs if t in remote_refs}

    all_tags_match = True
    for rec in release_records:
        t_ref = f"refs/tags/{rec['tag']}"
        if remote_refs.get(t_ref) != rec["tag_sha"]:
            all_tags_match = False
            break
        if t_ref in remote_peeled and remote_peeled[t_ref] != rec["commit_sha"]:
            all_tags_match = False
            break

    if actual_head == final_commit_sha and all_tags_match:
        return (
            "converged",
            f"远端已原子生效（推送响应丢失已核实收敛：{head_ref}={final_commit_sha[:12]}，"
            f"已验证全部 {len(release_records)} 个附注 Tag 精确 OID）",
        )

    if actual_head == base_oid and not present_tags:
        return (
            "unchanged",
            f"已核实远端未生效（{head_ref} 仍保持原基线 {base_oid[:12]}，零新 Tag 落地），"
            "已清理事务引用且本地状态零污染，可直接重试原命令",
        )

    if actual_head is not None and actual_head not in (base_oid, final_commit_sha) and not present_tags:
        return (
            "remote-advanced",
            f"远端 {head_ref} 已被并发推进至 {actual_head[:12]}（原基线 {base_oid[:12]}），"
            "非快进推送被原子拒绝（严禁 --force），零新 Tag 落地且本地状态零污染",
        )

    return (
        "partial-or-unknown",
        f"远端处于部分或异常状态：{head_ref}={actual_head or '<missing>'} "
        f"(期望基线 {base_oid[:12]} / 目标 {final_commit_sha[:12]}), "
        f"远端已存在计划 Tag={ {k: v[:12] for k, v in present_tags.items()} }；"
        "已清理本地事务引用且未强改本地分支，请人工核对远端状态",
    )


def _sync_repo_after_confirmed_push(
    repo_root: Path,
    *,
    remote: str,
    branch: str,
    expected_base_oid: str,
    final_commit_sha: str,
    pushed_tags: Sequence[str],
) -> tuple[bool, str, str]:
    """推送确认成功后，仅在原普通工作树仍干净且位于目标分支时执行安全 `--ff-only` 同步。"""
    try:
        entries = _git_status_entries(repo_root)
        cur = _run_git_text(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root, check=True).stdout.strip()
        cur_oid = _run_git_text(["rev-parse", "--verify", "HEAD^{commit}"], cwd=repo_root, check=True).stdout.strip().lower()
        if entries or cur != branch or cur_oid != expected_base_oid:
            return (
                True,
                "skipped-local-changed",
                f"远端已推送成功，但原工作树当前状态已变化（branch={cur}, dirty={bool(entries)}, head={cur_oid[:12]}），跳过本地快进同步",
            )
        tag_refspecs = [f"refs/tags/{tag}:refs/tags/{tag}" for tag in pushed_tags]
        _run_git_text(
            [
                "fetch",
                "--no-tags",
                remote,
                f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}",
                *tag_refspecs,
            ],
            cwd=repo_root,
            check=True,
        )
        _run_git_text(
            ["-c", "core.autocrlf=false", "-c", "core.eol=lf", "merge", "--ff-only", final_commit_sha],
            cwd=repo_root,
            check=True,
        )
        new_oid = _run_git_text(["rev-parse", "HEAD"], cwd=repo_root, check=True).stdout.strip().lower()
        if new_oid != final_commit_sha:
            return (
                False,
                "post-push-local-sync-mismatch",
                f"远端已推送成功，但本地快进后 HEAD ({new_oid[:12]}) 与目标 ({final_commit_sha[:12]}) 不一致",
            )
        return True, "ff-only-synced", f"本地 {branch!r} 与附注 Tag 已安全快进同步至 {final_commit_sha[:12]}"
    except Exception as exc:  # noqa: BLE001
        return False, "post-push-local-sync-warning", f"远端已推送成功，但本地同步出现告警: {exc}"


def _default_push_runner(wt_dir: Path, push_args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return _run_git_text(push_args, cwd=wt_dir, check=False)


def _execute_release_transaction(
    *,
    repo_root: Path | None,
    bare_cache: Path | None,
    pr_specs: Sequence[PRSpec],
    default_date: str,
    remote: str,
    branch: str,
    no_fetch: bool,
    allow_tag_gap: bool,
    skip_archived: bool,
    dry_run: bool,
    push: bool,
    allow_detached: bool,
    _check_runner: Callable[[Path, PlannedRelease], Sequence[str]] | None = None,
    _tag_creator: Callable[..., str] | None = None,
    _push_runner: Callable[[Path, Sequence[str]], subprocess.CompletedProcess[str]] | None = None,
    _ls_remote_runner: Callable[..., tuple[dict[str, str], dict[str, str]]] | None = None,
) -> dict[str, Any]:
    """统一事务引擎：无论 `--repo-dir` 或 `--bare-cache`，均在独立临时工作树与私有事务引用下执行。"""
    if (repo_root is None) == (bare_cache is None):
        raise ReleaseSyncError("必须且仅能指定 repo_root 或 bare_cache 之一")

    validate_remote_name(remote)
    is_bare_mode = bare_cache is not None
    bare_res: Path | None = None
    repo_res: Path | None = None

    if is_bare_mode:
        assert bare_cache is not None
        if not bare_cache.exists() or not bare_cache.is_dir():
            raise ReleaseSyncError(f"裸仓库缓存目录不存在: {bare_cache}")
        bare_res = bare_cache.resolve()
        is_bare = _run_git_text(["rev-parse", "--is-bare-repository"], git_dir=bare_res, check=False)
        if is_bare.returncode != 0 or is_bare.stdout.strip().lower() != "true":
            raise ReleaseSyncError(f"--bare-cache 不是有效的裸 Git 仓库: {bare_res}")
        branch = validate_branch_name(branch, git_dir=bare_res)
        _run_git_text(["remote", "get-url", "--", remote], git_dir=bare_res, check=True)
        if push and allow_detached:
            raise ReleaseSyncError("禁止在 --push 模式下使用 --allow-detached")
        if push and no_fetch:
            raise ReleaseSyncError("禁止在 --push 模式下使用 --no-fetch：必须先拉取确认远端主线精确基线")
        git_ops_kwargs: dict[str, Any] = {"git_dir": bare_res}
    else:
        assert repo_root is not None
        repo_res = _resolve_repo_worktree_root(repo_root)
        branch = validate_branch_name(branch, cwd=repo_res)
        git_ops_kwargs = {"cwd": repo_res}

    tx_id = _generate_tx_id()
    tx_prefix = f"{TX_REF_PREFIX}/{tx_id}"
    tx_refs: list[tuple[str, str]] = []
    parent_tmp: Path | None = None
    wt_dir: Path | None = None
    wt_added = False

    pushed = False
    push_reconciled = False
    push_reconcile_detail = ""
    release_records: list[dict[str, Any]] = []
    plan: ReleasePlan | None = None
    tx_base_oid = ""
    early_result: dict[str, Any] | None = None

    eff_check_runner = _check_runner or _run_mandatory_checks
    eff_tag_creator = _tag_creator or _create_annotated_tag_object
    eff_push_runner = _push_runner or _default_push_runner

    try:
        if is_bare_mode:
            assert bare_res is not None
            if not no_fetch:
                _run_git_text(
                    [
                        "fetch",
                        remote,
                        "--tags",
                        "--prune",
                        f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}",
                    ],
                    git_dir=bare_res,
                    check=True,
                )
            base_ref = f"refs/remotes/{remote}/{branch}"
            base_check = _run_git_text(
                ["rev-parse", "--verify", f"{base_ref}^{{commit}}"],
                git_dir=bare_res,
                check=False,
            )
            if base_check.returncode != 0:
                raise ReleaseSyncError(f"裸仓缓存中缺少基线引用 {base_ref}")
            tx_base_oid = _validate_oid(base_check.stdout.strip(), base_ref)
        else:
            assert repo_res is not None
            tx_base_oid = _assert_repo_branch_and_resolve_base(
                repo_res,
                remote=remote,
                branch=branch,
                push=push,
                no_fetch=no_fetch,
                allow_detached=allow_detached,
                tx_prefix=tx_prefix,
                tx_refs=tx_refs,
            )

        parent_tmp = Path(tempfile.mkdtemp(prefix="autopilot_release_wt_"))
        wt_dir = parent_tmp / "worktree"
        _run_git_text(
            [
                "-c",
                "core.autocrlf=false",
                "-c",
                "core.eol=lf",
                "worktree",
                "add",
                "--detach",
                str(wt_dir),
                tx_base_oid,
            ],
            check=True,
            **git_ops_kwargs,
        )
        wt_added = True

        plan = build_release_plan(
            wt_dir,
            pr_specs,
            default_date=default_date,
            allow_tag_gap=allow_tag_gap,
            skip_archived=skip_archived,
        )

        if not plan.releases:
            early_result = {
                "schema": SCHEMA_VERSION,
                "command": "apply",
                "ok": True,
                "noop": True,
                "dry_run": dry_run,
                "base_version": plan.baseline.version,
                "version": plan.baseline.version,
                "tag": plan.baseline.latest_tag or "",
                "commit_sha": tx_base_oid,
                "tag_sha": "",
                "pushed": False,
                "push_reconciled": False,
                "remote": remote,
                "branch": branch,
                "files": [],
                "checks_run": [],
                "checks_skipped": False,
                "skipped_prs": list(plan.skipped_prs),
                "releases": [],
            }
        else:
            if push:
                _verify_remote_tags_before_push(
                    plan,
                    remote=remote,
                    allow_tag_gap=allow_tag_gap,
                    ls_remote_runner=_ls_remote_runner,
                    **git_ops_kwargs,
                )

            if dry_run:
                early_result = {
                    "schema": SCHEMA_VERSION,
                    "command": "apply",
                    "ok": True,
                    "noop": False,
                    "dry_run": True,
                    "base_version": plan.baseline.version,
                    "version": plan.final_version,
                    "tag": plan.releases[-1].tag,
                    "commit_sha": "",
                    "tag_sha": "",
                    "pushed": False,
                    "push_reconciled": False,
                    "remote": remote,
                    "branch": branch,
                    "files": list(ALLOWED_RELEASE_FILES),
                    "checks_run": [],
                    "checks_skipped": True,
                    "skipped_prs": list(plan.skipped_prs),
                    "releases": [
                        {
                            "pr": rel.pr,
                            "version": rel.version,
                            "tag": rel.tag,
                            "date": rel.date,
                            "bump": rel.bump,
                            "notes_source": rel.notes_source,
                            "commit_sha": "",
                            "tree_sha": "",
                            "tag_sha": "",
                            "checks_run": [],
                            "checks_passed": False,
                        }
                        for rel in plan.releases
                    ],
                    "changelog_fragment": plan.changelog_fragment,
                }
            else:
                # 阶段 1：逐版本原子写盘 -> 3 文件白名单与纯 LF 校验 -> 逐提交树绑定三项强制校验 -> 提交并写私有事务 Tag
                prev_readme_bytes = plan.baseline.readme_bytes
                for step in plan.releases:
                    _write_release_triplet(
                        wt_dir,
                        version_bytes=step.step_version_bytes,
                        readme_bytes=step.step_readme_bytes,
                        changelog_bytes=step.step_changelog_bytes,
                    )
                    _assert_post_write_invariants(
                        wt_dir,
                        original_readme_bytes=prev_readme_bytes,
                        expected_readme_line=plan.baseline.readme_badge_line,
                    )
                    _run_git_text(
                        ["-c", "core.autocrlf=false", "-c", "core.eol=lf", "add", "--", *ALLOWED_RELEASE_FILES],
                        cwd=wt_dir,
                        check=True,
                    )
                    staged = set(_git_diff_names(wt_dir, cached=True))
                    if not staged or not staged.issubset(ALLOWED_RELEASE_FILES_SET):
                        raise ReleaseSyncError(
                            f"暂存区文件集合违反 3 文件白名单不变量 ({step.tag}): {sorted(staged)}"
                        )
                    pre_check_tree_sha = _validate_oid(
                        _run_git_text(["write-tree"], cwd=wt_dir, check=True).stdout.strip(),
                        f"pre-check tree ({step.tag})",
                    )

                    expected_checks = _resolve_mandatory_check_scripts(wt_dir)
                    step_checks = list(eff_check_runner(wt_dir, step))
                    if tuple(step_checks) != expected_checks:
                        raise ReleaseSyncError(
                            f"版本 {step.tag} 未完整执行全部强制校验："
                            f"实际 {step_checks} != 期望 {list(expected_checks)}"
                        )

                    # 校验完成后确认工作树零脏污且待提交树哈希未被任何校验脚本篡改
                    _assert_post_write_invariants(
                        wt_dir,
                        original_readme_bytes=prev_readme_bytes,
                        expected_readme_line=plan.baseline.readme_badge_line,
                    )
                    _run_git_text(
                        ["-c", "core.autocrlf=false", "-c", "core.eol=lf", "add", "--", *ALLOWED_RELEASE_FILES],
                        cwd=wt_dir,
                        check=True,
                    )
                    post_check_tree_sha = _validate_oid(
                        _run_git_text(["write-tree"], cwd=wt_dir, check=True).stdout.strip(),
                        f"post-check tree ({step.tag})",
                    )
                    if post_check_tree_sha != pre_check_tree_sha:
                        raise ReleaseSyncError(
                            f"版本 {step.tag} 校验期间工作树发生漂移（{pre_check_tree_sha[:12]} -> {post_check_tree_sha[:12]}），中止发版"
                        )

                    _run_git_text(
                        [
                            *_git_identity_args(wt_dir),
                            "-c",
                            "core.autocrlf=false",
                            "-c",
                            "core.eol=lf",
                            "commit",
                            "-m",
                            f"chore(release): {step.tag}",
                        ],
                        cwd=wt_dir,
                        check=True,
                    )
                    commit_sha = _validate_oid(
                        _run_git_text(["rev-parse", "HEAD"], cwd=wt_dir, check=True).stdout.strip(),
                        f"release commit ({step.tag})",
                    )
                    commit_tree_sha = _validate_oid(
                        _run_git_text(["rev-parse", "HEAD^{tree}"], cwd=wt_dir, check=True).stdout.strip(),
                        f"release commit tree ({step.tag})",
                    )
                    if commit_tree_sha != pre_check_tree_sha:
                        raise ReleaseSyncError(
                            f"版本 {step.tag} 提交树 {commit_tree_sha[:12]} 与校验通过树 {pre_check_tree_sha[:12]} 不一致"
                        )

                    tag_sha = _validate_oid(
                        eff_tag_creator(
                            wt_dir,
                            commit_sha=commit_sha,
                            tag_name=step.tag,
                            message=f"Release {step.tag} (PR #{step.pr})",
                        ),
                        f"release tag ({step.tag})",
                    )
                    tx_tag_ref = f"{tx_prefix}/tags/{step.tag}"
                    zero_oid = "0" * len(tag_sha)
                    _run_git_text(
                        ["update-ref", tx_tag_ref, tag_sha, zero_oid],
                        cwd=wt_dir,
                        check=True,
                    )
                    tx_refs.append((tx_tag_ref, tag_sha))
                    prev_readme_bytes = step.step_readme_bytes
                    release_records.append(
                        {
                            "pr": step.pr,
                            "version": step.version,
                            "tag": step.tag,
                            "date": step.date,
                            "bump": step.bump,
                            "notes_source": step.notes_source,
                            "commit_sha": commit_sha,
                            "tree_sha": commit_tree_sha,
                            "tag_sha": tag_sha,
                            "checks_run": step_checks,
                            "checks_passed": True,
                            "tx_tag_ref": tx_tag_ref,
                        }
                    )

                # 阶段 2：写入事务头引用并做推送前双重不变量全链校验
                final_commit_sha = release_records[-1]["commit_sha"]
                tx_head_ref = f"{tx_prefix}/head"
                _run_git_text(
                    ["update-ref", tx_head_ref, final_commit_sha, "0" * len(final_commit_sha)],
                    cwd=wt_dir,
                    check=True,
                )
                tx_refs.append((tx_head_ref, final_commit_sha))

                _verify_tx_commit_chain(
                    wt_dir,
                    base_oid=tx_base_oid,
                    plan=plan,
                    release_records=release_records,
                    tx_head_ref=tx_head_ref,
                )

                # 阶段 3：可选原子快进推送（严禁 --force；异常/响应丢失先只读核对远端再决定收敛或回滚）
                if push:
                    _run_git_text(["remote", "get-url", "--", remote], cwd=wt_dir, check=True)
                    refspecs = [f"{tx_head_ref}:refs/heads/{branch}"] + [
                        f"{rec['tx_tag_ref']}:refs/tags/{rec['tag']}" for rec in release_records
                    ]
                    if any(rs_item.startswith("+") for rs_item in refspecs):
                        raise ReleaseSyncError(f"禁止强制 refspec 推送: {refspecs}")
                    push_args = ["push", "--atomic", remote, *refspecs]
                    if any(
                        tok in ("-f", "--force", "--mirror", "--prune") or tok.startswith("--force")
                        for tok in push_args
                    ):
                        raise ReleaseSyncError("严禁使用 --force 推送")

                    push_err_detail = ""
                    push_ambiguous = False
                    try:
                        push_proc = eff_push_runner(wt_dir, push_args)
                    except (subprocess.TimeoutExpired, OSError, ReleaseSyncError) as exc:
                        push_ambiguous = True
                        push_err_detail = str(exc)
                    else:
                        if push_proc.returncode == 0:
                            pushed = True
                        else:
                            push_ambiguous = True
                            push_err_detail = (
                                (push_proc.stderr or "").strip()
                                or (push_proc.stdout or "").strip()
                                or f"exit={push_proc.returncode}"
                            )

                    if push_ambiguous:
                        rec_status, rec_detail = _reconcile_remote_after_ambiguous_push(
                            remote=remote,
                            branch=branch,
                            base_oid=tx_base_oid,
                            release_records=release_records,
                            cwd=wt_dir,
                            ls_remote_runner=_ls_remote_runner,
                        )
                        if rec_status == "converged":
                            pushed = True
                            push_reconciled = True
                            push_reconcile_detail = rec_detail
                        else:
                            created_tag_names = [rec["tag"] for rec in release_records]
                            raise ReleaseSyncError(
                                f"原子快进推送至 {remote} ({branch} + {created_tag_names}) 失败（严禁 --force）: "
                                f"{push_err_detail} | 远端核对结果 [{rec_status}]: {rec_detail}"
                            )
    finally:
        # 无论成功、失败或非推送演练，均按精确 OID 清理全部私有事务引用并销毁隔离工作树
        _cleanup_tx_refs(tx_refs, **git_ops_kwargs)
        if wt_added and wt_dir is not None:
            _run_git_text(
                ["worktree", "remove", "--force", str(wt_dir)],
                check=False,
                **git_ops_kwargs,
            )
            _run_git_text(["worktree", "prune"], check=False, **git_ops_kwargs)
        if parent_tmp is not None:
            shutil.rmtree(parent_tmp, ignore_errors=True)

    if early_result is not None:
        return early_result

    assert plan is not None
    assert release_records
    final_commit_sha = release_records[-1]["commit_sha"]

    # 阶段 4：仅在远端推送已确认生效后，安全快进同步本地主仓或刷新裸仓跟踪引用
    local_sync_ok = True
    local_sync_status = "not-pushed-zero-residue"
    local_sync_detail = "非推送模式已完成逐提交校验与事务构建并零残留清理（未改动本地分支与共享 Tag）"
    if pushed:
        if is_bare_mode:
            assert bare_res is not None
            try:
                _run_git_text(
                    [
                        "fetch",
                        remote,
                        "--tags",
                        "--prune",
                        f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}",
                    ],
                    git_dir=bare_res,
                    check=True,
                )
                local_sync_status = "bare-cache-refreshed"
                local_sync_detail = f"裸仓跟踪引用 {remote}/{branch} 与远端 Tag 已刷新"
            except Exception as exc:  # noqa: BLE001
                local_sync_ok = False
                local_sync_status = "bare-cache-refresh-warning"
                local_sync_detail = f"远端已推送成功，但裸仓刷新出现告警: {exc}"
        else:
            assert repo_res is not None
            local_sync_ok, local_sync_status, local_sync_detail = _sync_repo_after_confirmed_push(
                repo_res,
                remote=remote,
                branch=branch,
                expected_base_oid=tx_base_oid,
                final_commit_sha=final_commit_sha,
                pushed_tags=[rec["tag"] for rec in release_records],
            )

    public_releases = [
        {k: v for k, v in rec.items() if k != "tx_tag_ref"}
        for rec in release_records
    ]
    last_rec = public_releases[-1]
    return {
        "schema": SCHEMA_VERSION,
        "command": "apply",
        "ok": True,
        "noop": False,
        "dry_run": False,
        "base_version": plan.baseline.version,
        "version": last_rec["version"],
        "tag": last_rec["tag"],
        "commit_sha": last_rec["commit_sha"],
        "tree_sha": last_rec["tree_sha"],
        "tag_sha": last_rec["tag_sha"],
        "pushed": pushed,
        "push_reconciled": push_reconciled,
        "push_reconcile_detail": push_reconcile_detail,
        "local_sync_ok": local_sync_ok,
        "local_sync_status": local_sync_status,
        "local_sync_detail": local_sync_detail,
        "remote": remote,
        "branch": branch,
        "files": list(ALLOWED_RELEASE_FILES),
        "checks_run": list(last_rec.get("checks_run") or ()),
        "checks_skipped": False,
        "skipped_prs": list(plan.skipped_prs),
        "releases": public_releases,
    }


def _with_bare_cache_worktree(
    bare_cache: Path,
    *,
    remote: str,
    branch: str,
    no_fetch: bool,
    fn,
) -> dict[str, Any]:
    if not bare_cache.exists() or not bare_cache.is_dir():
        raise ReleaseSyncError(f"裸仓库缓存目录不存在: {bare_cache}")
    bare_res = bare_cache.resolve()
    is_bare = _run_git_text(
        ["rev-parse", "--is-bare-repository"],
        git_dir=bare_res,
        check=False,
    )
    if is_bare.returncode != 0 or is_bare.stdout.strip().lower() != "true":
        raise ReleaseSyncError(f"--bare-cache 不是有效的裸 Git 仓库: {bare_res}")

    validate_remote_name(remote)
    validate_branch_name(branch, git_dir=bare_res)
    _run_git_text(["remote", "get-url", "--", remote], git_dir=bare_res, check=True)

    if not no_fetch:
        _run_git_text(
            [
                "fetch",
                remote,
                "--tags",
                "--prune",
                f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}",
            ],
            git_dir=bare_res,
            check=True,
        )

    base_ref = f"refs/remotes/{remote}/{branch}"
    base_check = _run_git_text(
        ["rev-parse", "--verify", f"{base_ref}^{{commit}}"],
        git_dir=bare_res,
        check=False,
    )
    if base_check.returncode != 0:
        raise ReleaseSyncError(f"裸仓缓存中缺少基线引用 {base_ref}")
    base_oid = _validate_oid(base_check.stdout.strip(), base_ref)

    parent_tmp = Path(tempfile.mkdtemp(prefix="autopilot_release_wt_"))
    wt_dir = parent_tmp / "worktree"
    wt_added = False
    try:
        _run_git_text(
            [
                "-c",
                "core.autocrlf=false",
                "-c",
                "core.eol=lf",
                "worktree",
                "add",
                "--detach",
                str(wt_dir),
                base_oid,
            ],
            git_dir=bare_res,
            check=True,
        )
        wt_added = True
        return fn(wt_dir)
    finally:
        if wt_added:
            _run_git_text(
                ["worktree", "remove", "--force", str(wt_dir)],
                git_dir=bare_res,
                check=False,
            )
            _run_git_text(["worktree", "prune"], git_dir=bare_res, check=False)
        shutil.rmtree(parent_tmp, ignore_errors=True)


def _load_prs_from_json(prs_json_path: Path) -> list[PRSpec]:
    raw_text = _read_external_text_file(prs_json_path, "--prs-json")
    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        raise ReleaseSyncError(f"无法解析 --prs-json ({prs_json_path}): {exc}") from exc

    if isinstance(data, dict):
        if "prs" not in data or not isinstance(data["prs"], list):
            raise ReleaseSyncError("--prs-json 对象必须包含数组字段 `prs`")
        items = data["prs"]
    elif isinstance(data, list):
        items = data
    else:
        raise ReleaseSyncError("--prs-json 顶层必须为 JSON 数组或含 `prs` 字段的对象")

    if not items:
        raise ReleaseSyncError("--prs-json PR 列表为空")

    base_dir = prs_json_path.resolve().parent
    specs: list[PRSpec] = []
    for idx, entry in enumerate(items):
        if not isinstance(entry, dict):
            raise ReleaseSyncError(f"--prs-json 第 {idx} 项必须为 JSON 对象")
        raw_pr = entry.get("pr", entry.get("number"))
        if isinstance(raw_pr, bool) or not isinstance(raw_pr, int) or raw_pr <= 0:
            raise ReleaseSyncError(f"--prs-json 第 {idx} 项缺少正整数 `pr`/`number`: {raw_pr!r}")
        title = entry.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ReleaseSyncError(f"--prs-json 第 {idx} 项 (PR #{raw_pr}) 缺少非空 `title`")

        body_text = ""
        if entry.get("body") is not None:
            if not isinstance(entry["body"], str):
                raise ReleaseSyncError(f"PR #{raw_pr} 的 `body` 必须为字符串")
            body_text = entry["body"]
        elif entry.get("body_file"):
            bf = Path(str(entry["body_file"]))
            if not bf.is_absolute():
                bf = base_dir / bf
            body_text = _read_external_text_file(bf, f"PR #{raw_pr} body_file")

        has_notes = False
        notes_raw: Any = None
        notes_is_json = False
        if entry.get("notes_file"):
            nf = Path(str(entry["notes_file"]))
            if not nf.is_absolute():
                nf = base_dir / nf
            notes_raw = _read_external_text_file(nf, f"PR #{raw_pr} notes_file")
            notes_is_json = nf.suffix.lower() == ".json"
            has_notes = True
        elif "notes" in entry and entry["notes"] is not None:
            notes_raw = entry["notes"]
            notes_is_json = isinstance(notes_raw, dict)
            has_notes = True

        specs.append(
            PRSpec(
                pr=raw_pr,
                title=title.strip(),
                override_type=str(entry.get("type") or "").strip(),
                override_scope=str(entry.get("scope") or "").strip(),
                override_summary=str(entry.get("summary") or "").strip(),
                override_bump=str(entry.get("bump") or "").strip(),
                date=str(entry.get("date") or "").strip(),
                body=body_text,
                notes_raw=notes_raw,
                notes_is_json=notes_is_json,
                has_explicit_notes=has_notes,
            )
        )
    return specs


def _load_prs_from_cli_args(args: argparse.Namespace) -> list[PRSpec]:
    has_json = bool(args.prs_json)
    has_single = any([
        args.pr is not None,
        bool(args.title),
        bool(args.pr_type),
        bool(args.scope),
        bool(args.summary),
        bool(args.bump),
        bool(args.body_file),
        bool(args.notes_file),
    ])
    if has_json and has_single:
        raise ReleaseSyncError("--prs-json 与单 PR 参数 (--pr/--title/--body-file/--notes-file 等) 互斥")
    if has_json:
        return _load_prs_from_json(Path(args.prs_json))
    if args.pr is None or not args.title:
        raise ReleaseSyncError("请提供 --prs-json <file>，或同时提供 --pr <N> 与 --title \"...\"")

    body_text = ""
    if args.body_file:
        body_text = _read_external_text_file(Path(args.body_file), "--body-file")

    has_notes = False
    notes_raw: Any = None
    notes_is_json = False
    if args.notes_file:
        nf = Path(args.notes_file)
        notes_raw = _read_external_text_file(nf, "--notes-file")
        notes_is_json = nf.suffix.lower() == ".json"
        has_notes = True

    return [
        PRSpec(
            pr=int(args.pr),
            title=str(args.title).strip(),
            override_type=str(args.pr_type or "").strip(),
            override_scope=str(args.scope or "").strip(),
            override_summary=str(args.summary or "").strip(),
            override_bump=str(args.bump or "").strip(),
            body=body_text,
            notes_raw=notes_raw,
            notes_is_json=notes_is_json,
            has_explicit_notes=has_notes,
        )
    ]


def _add_common_args(p: argparse.ArgumentParser) -> None:
    target = p.add_mutually_exclusive_group()
    target.add_argument("--repo-dir", default="", help="Git 仓库工作树根目录路径（默认当前目录）")
    target.add_argument("--bare-cache", default="", help="本地裸仓缓存目录（自动拉取并创建/清理临时隔离工作树）")
    p.add_argument("--remote", default="origin", help="远端名称（默认 origin）")
    p.add_argument("--branch", default="main", help="主线目标分支（默认 main）")
    p.add_argument("--no-fetch", action="store_true", help="配合 --bare-cache 跳过 git fetch（仅离线调试）")
    p.add_argument("--prs-json", default="", help="按合入顺序排列的 PR 列表 JSON 文件")
    p.add_argument("--pr", type=int, default=None, help="单 PR 编号")
    p.add_argument("--title", default="", help="单 PR Conventional Commits 标题")
    p.add_argument("--type", dest="pr_type", default="", help="显式覆盖 PR 类型（feat/fix/refactor/docs/chore/ci/...）")
    p.add_argument("--scope", default="", help="显式覆盖 PR scope")
    p.add_argument("--summary", default="", help="显式覆盖 Changelog 引用行精炼主题")
    p.add_argument("--bump", choices=("patch", "minor"), default="", help="显式指定递增级别（仅限 patch/minor）")
    p.add_argument("--body-file", default="", help="包含 `## Changelog` 段落的 PR 正文 Markdown 文件")
    p.add_argument("--notes-file", default="", help="显式 Changelog 明细文件（Markdown 或 JSON）")
    p.add_argument(
        "--date",
        default="",
        help="发版日期 YYYY-MM-DD（默认本机当天日期）",
    )
    p.add_argument(
        "--allow-tag-gap",
        action="store_true",
        help="仅人工恢复时使用：允许在 VERSION 与最新 vX.Y.Z Git Tag 不一致时继续计算新版本",
    )
    p.add_argument(
        "--skip-archived",
        action="store_true",
        help="幂等跳过已在 CHANGELOG.md 归档的 PR（默认遇到已归档 PR 严格 fail-closed 报错）",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="release_sync.py",
        description="确定性发版同步工具（一 PR 一 SemVer 版本节 + 3 文件白名单 + 原子快进推送）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="零写入校验基线并输出结构化发版计划 JSON")
    _add_common_args(p_plan)

    p_apply = sub.add_parser("apply", help="在隔离事务中更新 3 文件、逐提交树强制校验、构建附注 Tag 并可选原子推送")
    _add_common_args(p_apply)
    p_apply.add_argument("--dry-run", action="store_true", help="仅演练校验与计划输出，不写盘、不提交、不推送")
    p_apply.add_argument("--push", action="store_true", help="从已确认远端基线隔离构建并原子快进推送主线分支与附注 Tag（严禁 --force）")
    p_apply.add_argument(
        "--allow-detached",
        action="store_true",
        help="仅允许在非推送本地演练时于 detached HEAD 执行 apply（与 --push 互斥）",
    )
    return parser


def _run_cli_internal(
    argv: Sequence[str] | None = None,
    *,
    _check_runner: Callable[[Path, PlannedRelease], Sequence[str]] | None = None,
    _tag_creator: Callable[..., str] | None = None,
    _push_runner: Callable[[Path, Sequence[str]], subprocess.CompletedProcess[str]] | None = None,
    _ls_remote_runner: Callable[..., tuple[dict[str, str], dict[str, str]]] | None = None,
) -> tuple[int, dict[str, Any]]:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    default_date = args.date.strip() if args.date else datetime.now().strftime("%Y-%m-%d")
    pr_specs = _load_prs_from_cli_args(args)
    remote = validate_remote_name(args.remote)

    if args.command == "plan":
        if args.bare_cache:
            res = _with_bare_cache_worktree(
                Path(args.bare_cache),
                remote=remote,
                branch=args.branch,
                no_fetch=bool(args.no_fetch),
                fn=lambda wt: format_plan_json(
                    build_release_plan(
                        wt,
                        pr_specs,
                        default_date=default_date,
                        allow_tag_gap=bool(args.allow_tag_gap),
                        skip_archived=bool(args.skip_archived),
                    )
                ),
            )
            return 0, res
        repo_root = _resolve_repo_worktree_root(Path(args.repo_dir or "."))
        validate_branch_name(args.branch, cwd=repo_root)
        plan = build_release_plan(
            repo_root,
            pr_specs,
            default_date=default_date,
            allow_tag_gap=bool(args.allow_tag_gap),
            skip_archived=bool(args.skip_archived),
        )
        return 0, format_plan_json(plan)

    if args.command == "apply":
        res = _execute_release_transaction(
            repo_root=None if args.bare_cache else Path(args.repo_dir or "."),
            bare_cache=Path(args.bare_cache) if args.bare_cache else None,
            pr_specs=pr_specs,
            default_date=default_date,
            remote=remote,
            branch=args.branch,
            no_fetch=bool(args.no_fetch),
            allow_tag_gap=bool(args.allow_tag_gap),
            skip_archived=bool(args.skip_archived),
            dry_run=bool(args.dry_run),
            push=bool(args.push),
            allow_detached=bool(args.allow_detached),
            _check_runner=_check_runner,
            _tag_creator=_tag_creator,
            _push_runner=_push_runner,
            _ls_remote_runner=_ls_remote_runner,
        )
        return 0, res

    raise ReleaseSyncError(f"不支持的子命令: {args.command}")


def run_cli(argv: Sequence[str] | None = None) -> tuple[int, dict[str, Any]]:
    return _run_cli_internal(argv)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        rc, payload = run_cli(argv)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return rc
    except Exception as exc:  # noqa: BLE001
        err_payload = {
            "schema": SCHEMA_VERSION,
            "ok": False,
            "error": str(exc),
        }
        print(json.dumps(err_payload, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
