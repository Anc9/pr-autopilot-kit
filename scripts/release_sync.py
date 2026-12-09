#!/usr/bin/env python3
"""确定性发版同步 CLI（纯 Python 标准库，fail-closed）。

- `plan`：零磁盘写入校验 `VERSION`、`README.md`（前 10 行唯一徽标）、`CHANGELOG.md` 与最新 `vX.Y.Z` Tag 基线一致性，
  按「一 PR 一独立 SemVer 版本节」解析 Conventional Commits 标题与明细并输出 JSON 计划。
- `apply`：在临时隔离 detached worktree 与私有事务引用 `refs/autopilot-release-tx/<tx_id>/*` 中原子写入
  `{VERSION, README.md, CHANGELOG.md}`（UTF-8 无 BOM、纯 LF、`README.md` 仅允许徽标单行变化），
  逐提交运行 `policy.json` 的 `release.verify_scripts` 并锁定树哈希；`--push` 执行非 force `git push --atomic`，
  异常时通过只读 `git ls-remote` 核对远端收敛态，并在 `finally` 中零残留清理临时工作树与事务引用。
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
_WIN_NO_WINDOW: dict[str, object] = {"startupinfo": subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=subprocess.SW_HIDE)} if hasattr(subprocess, "STARTF_USESHOWWINDOW") else {}
import sys
import tempfile
from typing import Any, Callable, Sequence
import uuid

SCHEMA_VERSION = "autopilot-release-sync/1"
ALLOWED_RELEASE_FILES: tuple[str, ...] = ("VERSION", "README.md", "CHANGELOG.md")
ALLOWED_RELEASE_FILES_SET: frozenset[str] = frozenset(ALLOWED_RELEASE_FILES)
README_VERSION_MAX_LINE = 10
TX_REF_PREFIX = "refs/autopilot-release-tx"
DEFAULT_RELEASE_GIT_NAME = "Release Bot"
DEFAULT_RELEASE_GIT_EMAIL = "release-bot@local"
DLP_ENCRYPTION_MAGIC = b"\x88\x7d"
UTF8_BOM = b"\xef\xbb\xbf"
HEX_OID_RE = re.compile(r"^[0-9a-f]{40,64}$")
MINOR_TYPES: frozenset[str] = frozenset({"feat"})
PATCH_TYPES: frozenset[str] = frozenset({"fix", "refactor", "docs", "chore", "ci", "test", "perf", "build"})
KNOWN_TYPES: frozenset[str] = MINOR_TYPES | PATCH_TYPES

SEMVER_STRICT_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
SEMVER_LOOSE_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?$")
RELEASE_TAG_RE = re.compile(r"^v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
README_VERSION_BADGE_RE = re.compile(r"\[VERSION\]\(VERSION\)[^`\n]*`([0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?)`")
CONVENTIONAL_TITLE_RE = re.compile(r"^(?P<type>[a-z][a-z0-9_-]*)(?:\((?P<scope>[^()\r\n]+)\))?(?P<bang>!)?:\s+(?P<summary>.+?)\s*$")
TRAILING_PR_SUFFIX_RE = re.compile(r"\s*[（(]#\d+[)）]\s*$")
BULLET_TRAILING_PR_RE = re.compile(r"(?:（#(\d+)）|\(#(\d+)\))\s*$")
REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9._/@-]+$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CHANGELOG_H2_RE = re.compile(r"^##\s+\[([^\]]+)\](.*)$")
CHANGELOG_BODY_H2_RE = re.compile(r"^##\s+changelog(?:\s*[（(][^)\n]*[)）])?\s*$", re.IGNORECASE)
ANY_H1_H2_RE = re.compile(r"^#{1,2}\s+")
H3_HEADING_RE = re.compile(r"^###\s+(.+?)\s*$")
FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
BULLET_LINE_RE = re.compile(r"^ {0,1}[-*]\s+(.*)$")
FORMAL_PR_HEADER_RE = re.compile(r"^>\s*\*\*PR\s*#(\d+)((?:\s*[/,，、]\s*(?:PR\s*)?#\d+)*)\*\*(?:\s*(?:[（(:：—–-]|$))")
LEGACY_PR_TAIL_RE = re.compile(r"(?:（\s*(#\d+(?:\s*[,，、/]\s*#\d+)*)\s*）|\(\s*(#\d+(?:\s*[,，、/]\s*#\d+)*)\s*\))\s*$")
LEGACY_CROSSREF_RE = re.compile(r"(?:参见|详见|见|承接|参考|关联|引入自|源自|来自|修复|针对|对应|see|ref|from|per|via)\s*$", re.IGNORECASE)
PLACEHOLDER_BULLET_RE = re.compile(r"^(?:n/?a|none|null|nil|todo|tbd|无|暂无|待补|待补充|待填写|-+|\.+)$", re.IGNORECASE)
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)

CANONICAL_SECTIONS: tuple[tuple[str, str], ...] = (
    ("Added", "### Added（新增）"),
    ("Changed", "### Changed（变更与优化）"),
    ("Fixed", "### Fixed（修复与加固）"),
    ("Docs & Chore", "### Docs & Chore（文档、知识库与工程治理）"),
)
CANONICAL_SECTION_HEADING: dict[str, str] = dict(CANONICAL_SECTIONS)
CANONICAL_SECTION_ORDER: tuple[str, ...] = tuple(k for k, _ in CANONICAL_SECTIONS)
SECTION_ALIASES: dict[str, str] = {
    alias: canon
    for canon, aliases in (
        ("Added", ("added", "added（新增）", "added (新增)", "added(新增)", "新增", "feat")),
        ("Changed", ("changed", "changed（变更与优化）", "changed (变更与优化)", "changed(变更与优化)", "变更", "变更与优化", "优化", "refactor")),
        ("Fixed", ("fixed", "fixed（修复与加固）", "fixed (修复与加固)", "fixed(修复与加固)", "修复", "修复与加固", "fix")),
        ("Docs & Chore", ("docs & chore", "docs&chore", "docs & chore（文档、知识库与工程治理）", "docs & chore (文档、知识库与工程治理)", "docs & chore(文档、知识库与工程治理)", "docs", "chore", "ci", "文档", "文档与工程治理", "文档、知识库与工程治理", "工程治理")),
    )
    for alias in aliases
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
    readme_bytes: bytes
    readme_text: str
    readme_badge_line: int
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


def _iter_policy_candidates(repo_root: Path | None, policy_path: Path | None = None) -> list[Path]:
    candidates: list[Path] = []
    for raw_p in (policy_path, Path(env) if (env := str(os.environ.get("AUTOPILOT_POLICY_PATH") or "").strip()) else None):
        if raw_p is not None and (raw_p.is_absolute() or repo_root is not None):
            candidates.append(raw_p if raw_p.is_absolute() else repo_root / raw_p)  # type: ignore[operator]
    if repo_root is not None:
        candidates.append(repo_root / ".autopilot" / "policy.json")
    return candidates


def resolve_create_tags(repo_root: Path | None, policy_path: Path | None = None) -> bool:
    """按 `policy_path` → `AUTOPILOT_POLICY_PATH` → `.autopilot/policy.json` 读取 `release.create_tags`（默认 True）。"""
    for pol_path in _iter_policy_candidates(repo_root, policy_path):
        if not pol_path.is_file():
            continue
        try:
            pol = json.loads(pol_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ReleaseSyncError(f"无法解析策略文件 {pol_path}: {exc}") from exc
        if not isinstance(pol, dict):
            raise ReleaseSyncError(f"策略文件根节点必须为 JSON 对象: {pol_path}")
        rel = pol.get("release")
        if rel is None:
            return True
        if not isinstance(rel, dict):
            raise ReleaseSyncError(f"策略文件 release 字段必须为 JSON 对象: {pol_path}")
        if "create_tags" not in rel:
            return True
        val = rel["create_tags"]
        if not isinstance(val, bool):
            raise ReleaseSyncError(f"非法 release.create_tags 值: {val!r}（期望布尔值 true/false）")
        return val
    return True


def _resolve_mandatory_check_scripts(repo_root: Path | None, policy_path: Path | None = None) -> tuple[str, ...]:
    """按 `policy_path` → `AUTOPILOT_POLICY_PATH` → `.autopilot/policy.json` 读取 `release.verify_scripts`。"""
    for pol_path in _iter_policy_candidates(repo_root, policy_path):
        if not pol_path.is_file():
            continue
        try:
            pol = json.loads(pol_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        raw = ((pol.get("release") or {}) if isinstance(pol, dict) else {}).get("verify_scripts")
        if isinstance(raw, list) and all(isinstance(x, str) and x.strip() for x in raw):
            return tuple(x.strip().replace("\\", "/") for x in raw)
    return ()


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("LC_ALL", "C")
    return env


def _git_bytes(args: Sequence[str], *, cwd: Path, check: bool = True, input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    cmd = ["git", *args]
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), input=input_bytes, capture_output=True, timeout=180, check=False, env=_git_env(), **_WIN_NO_WINDOW)
    except subprocess.TimeoutExpired as exc:
        raise ReleaseSyncError(f"git 命令执行超时 ({exc.timeout}s): {' '.join(cmd)}") from exc
    except OSError as exc:
        raise ReleaseSyncError(f"无法执行 git 命令 {' '.join(cmd)}: {exc}") from exc
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip() or f"exit={proc.returncode}"
        raise ReleaseSyncError(f"git 命令失败 ({' '.join(cmd)}): {detail}")
    return proc


def _git(args: Sequence[str], *, cwd: Path, check: bool = True, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    raw = input_text.encode("utf-8") if input_text is not None else None
    proc = _git_bytes(args, cwd=cwd, check=check, input_bytes=raw)
    return subprocess.CompletedProcess(proc.args, proc.returncode, proc.stdout.decode("utf-8", errors="replace"), proc.stderr.decode("utf-8", errors="replace"))


def _git_identity_args(cwd: Path) -> list[str]:
    env, args = os.environ, []
    for kind, fallback in (("name", DEFAULT_RELEASE_GIT_NAME), ("email", DEFAULT_RELEASE_GIT_EMAIL)):
        uk = kind.upper()
        if not ((env.get(f"GIT_AUTHOR_{uk}") or "").strip() and (env.get(f"GIT_COMMITTER_{uk}") or "").strip()):
            if not _git(["config", "--get", f"user.{kind}"], cwd=cwd, check=False).stdout.strip():
                args.extend(["-c", f"user.{kind}={fallback}"])
    return args


def _validate_oid(raw: str, label: str) -> str:
    oid = (raw or "").strip().lower()
    if not HEX_OID_RE.fullmatch(oid):
        raise ReleaseSyncError(f"{label} 返回非法 Git OID: {raw!r}")
    return oid


def validate_date_str(date_str: str) -> str:
    s = str(date_str or "").strip()
    if not DATE_RE.fullmatch(s):
        raise ReleaseSyncError(f"非法日期格式 {date_str!r}（期望 YYYY-MM-DD）")
    try:
        datetime.strptime(s, "%Y-%m-%d")
    except ValueError as exc:
        raise ReleaseSyncError(f"无效日期 {date_str!r}: {exc}") from exc
    return s


def parse_semver(ver: str) -> tuple[int, int, int]:
    m = SEMVER_STRICT_RE.fullmatch(str(ver or "").strip())
    if not m:
        raise ReleaseSyncError(f"非法严格 SemVer 版本号: {ver!r}")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def assert_strict_lf_bytes(raw: bytes, label: str) -> str:
    if raw.startswith(DLP_ENCRYPTION_MAGIC):
        raise ReleaseSyncError(f"{label} 疑似处于 DLP 加密态，拒绝发版")
    if raw.startswith(UTF8_BOM):
        raise ReleaseSyncError(f"{label} 包含非法 UTF-8 BOM")
    if b"\r" in raw:
        raise ReleaseSyncError(f"{label} 包含非 LF 换行符 (CR/CRLF)")
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ReleaseSyncError(f"{label} 不是有效的 UTF-8 文本: {exc}") from exc


def _ensure_repo_file(repo_root: Path, rel: str) -> Path:
    root_res = repo_root.resolve()
    cur = root_res
    for part in Path(rel.replace("\\", "/")).parts:
        if part in ("", ".") or part == "..":
            raise ReleaseSyncError(f"非法仓内相对路径: {rel!r}")
        cur = cur / part
        if cur.is_symlink():
            raise ReleaseSyncError(f"禁止符号链接文件: {rel!r}")
    if not cur.is_file():
        raise ReleaseSyncError(f"缺少必需文件: {rel!r}")
    try:
        cur.resolve().relative_to(root_res)
    except ValueError as exc:
        raise ReleaseSyncError(f"文件路径越界仓库根目录: {rel!r}") from exc
    return cur


def _read_lf(repo_root: Path, rel: str) -> tuple[bytes, str]:
    raw = _ensure_repo_file(repo_root, rel).read_bytes()
    return raw, assert_strict_lf_bytes(raw, rel)


def _atomic_write(path: Path, data: bytes) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _status_paths(cwd: Path) -> tuple[set[str], list[str]]:
    raw = _git_bytes(["status", "--porcelain=v1", "-z", "--untracked-files=all"], cwd=cwd).stdout
    parts = [p for p in raw.split(b"\x00") if p]
    paths: set[str] = set()
    untracked: list[str] = []
    i = 0
    while i < len(parts):
        rec = parts[i]
        xy = rec[:2].decode("ascii", errors="replace")
        p1 = rec[3:].decode("utf-8", errors="replace").replace("\\", "/")
        paths.add(p1)
        if xy == "??":
            untracked.append(p1)
        if ("R" in xy or "C" in xy) and i + 1 < len(parts):
            paths.add(parts[i + 1].decode("utf-8", errors="replace").replace("\\", "/"))
            i += 2
        else:
            i += 1
    return paths, untracked


def _update_fence(line: str, f_char: str, f_len: int) -> tuple[str, int, bool]:
    m = FENCE_OPEN_RE.match(line)
    if not m:
        return f_char, f_len, False
    tok = m.group(1)
    if not f_char:
        return tok[0], len(tok), True
    if tok[0] == f_char and len(tok) >= f_len and not line[m.end() :].strip():
        return "", 0, True
    return f_char, f_len, False


def _extract_section_prs(section_lines: Sequence[str]) -> list[int]:
    formal: list[int] = []
    legacy_bullets: list[str] = []
    fc, fl, in_preamble = "", 0, True
    for raw in section_lines:
        line = raw.rstrip("\n")
        fc, fl, boundary = _update_fence(line, fc, fl)
        if boundary or fc:
            in_preamble = False
            continue
        st = line.strip()
        if not st:
            continue
        if in_preamble and (mf := FORMAL_PR_HEADER_RE.match(st)):
            for n in (mf.group(1), *re.findall(r"#(\d+)", mf.group(2) or "")):
                num = int(n)
                if num not in formal:
                    formal.append(num)
            continue
        in_preamble = False
        if mb := BULLET_LINE_RE.match(line):
            legacy_bullets.append(mb.group(1).strip())
        elif line.startswith("  ") and legacy_bullets:
            legacy_bullets[-1] += " " + st
    if formal:
        return formal
    found: list[int] = []
    for bullet in legacy_bullets:
        mt = LEGACY_PR_TAIL_RE.search(bullet)
        if not mt or LEGACY_CROSSREF_RE.search(bullet[: mt.start()].rstrip()):
            continue
        for n in re.findall(r"#(\d+)", mt.group(1) or mt.group(2) or ""):
            num = int(n)
            if num not in found:
                found.append(num)
    return found


def parse_changelog_structure(text: str) -> ChangelogInfo:
    lines = text.splitlines(keepends=True)
    fc, fl, offset = "", 0, 0
    unrel_idx: int | None = None
    sections: list[tuple[str, int, int]] = []
    for idx, raw in enumerate(lines):
        line = raw.rstrip("\n")
        fc, fl, boundary = _update_fence(line, fc, fl)
        if not boundary and not fc and (m := CHANGELOG_H2_RE.match(line)):
            label = m.group(1).strip()
            if label.lower() == "unreleased":
                if unrel_idx is not None:
                    raise ReleaseSyncError("CHANGELOG.md 存在重复的 `## [Unreleased]` 节")
                unrel_idx = idx
            elif SEMVER_LOOSE_RE.fullmatch(label):
                sections.append((label, idx, offset))
        offset += len(raw)
    if unrel_idx is None:
        raise ReleaseSyncError("CHANGELOG.md 缺少 `## [Unreleased]` 锚点节")
    if not sections:
        raise ReleaseSyncError("CHANGELOG.md 缺少正式版本节 `## [X.Y.Z]`")
    if sections[0][1] < unrel_idx:
        raise ReleaseSyncError("CHANGELOG.md 中存在位于 `## [Unreleased]` 之前的正式版本节")
    existing: set[str] = set()
    for ver, _, _ in sections:
        if ver in existing:
            raise ReleaseSyncError(f"CHANGELOG.md 存在重复版本节 `## [{ver}]`")
        existing.add(ver)
    archived: dict[int, str] = {}
    for i, (ver, start, _) in enumerate(sections):
        end = sections[i + 1][1] if i + 1 < len(sections) else len(lines)
        for pr_num in _extract_section_prs(lines[start + 1 : end]):
            archived.setdefault(pr_num, ver)
    return ChangelogInfo(unrel_idx, sections[0][0], sections[0][2], frozenset(existing), archived)


def _find_readme_badge(readme_text: str) -> tuple[re.Match[str], int]:
    matches = list(README_VERSION_BADGE_RE.finditer(readme_text))
    if len(matches) != 1:
        raise ReleaseSyncError(f"README.md 版本徽标 `[VERSION](VERSION)...` 须精确命中 1 次，实际命中 {len(matches)} 次")
    line_no = readme_text.count("\n", 0, matches[0].start()) + 1
    if line_no > README_VERSION_MAX_LINE:
        raise ReleaseSyncError(f"README.md 版本徽标必须位于前 {README_VERSION_MAX_LINE} 行内，实际位于第 {line_no} 行")
    return matches[0], line_no


def _parse_release_tag(tag: str) -> tuple[int, int, int] | None:
    m = RELEASE_TAG_RE.fullmatch(tag)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def inspect_baseline(repo_root: Path, *, allow_tag_gap: bool = False, create_tags: bool = True) -> BaselineState:
    _, ver_text = _read_lf(repo_root, "VERSION")
    base_ver = ver_text.strip()
    base_tuple = parse_semver(base_ver)
    readme_bytes, readme_text = _read_lf(repo_root, "README.md")
    badge_m, badge_line = _find_readme_badge(readme_text)
    if badge_m.group(1) != base_ver:
        raise ReleaseSyncError(f"README.md 头部版本 ({badge_m.group(1)!r}) 与 VERSION ({base_ver!r}) 不一致")
    _, cl_text = _read_lf(repo_root, "CHANGELOG.md")
    cl_info = parse_changelog_structure(cl_text)
    if cl_info.top_version != base_ver:
        raise ReleaseSyncError(f"CHANGELOG.md 顶部正式版本节 ({cl_info.top_version!r}) 与 VERSION ({base_ver!r}) 不一致")
    if not create_tags:
        return BaselineState(base_ver, base_tuple, None, None, frozenset(), False, readme_bytes, readme_text, badge_line, cl_text, cl_info)
    tags = [t.strip() for t in _git(["tag", "-l"], cwd=repo_root).stdout.splitlines() if t.strip()]
    parsed_tags = [(vt, t) for t in tags if (vt := _parse_release_tag(t)) is not None]
    latest_tuple, latest_tag = max(parsed_tags) if parsed_tags else (None, None)
    tag_gap = latest_tuple != base_tuple
    if not tag_gap and latest_tag:
        anc = _git(["merge-base", "--is-ancestor", f"refs/tags/{latest_tag}^{{commit}}", "HEAD"], cwd=repo_root, check=False)
        if anc.returncode == 1:
            tag_gap = True
            if not allow_tag_gap:
                raise ReleaseSyncError(f"最新 Tag {latest_tag} 不在 HEAD 祖先链上，拒绝发版（可显式传 --allow-tag-gap）")
        elif anc.returncode != 0:
            raise ReleaseSyncError(f"无法校验基线 Tag {latest_tag} 祖先关系: {anc.stderr.strip()}")
    if tag_gap and not allow_tag_gap:
        raise ReleaseSyncError(f"VERSION ({base_ver}) 与最新 Git Tag ({latest_tag or '<无>'}) 漂移，拒绝发版")
    return BaselineState(base_ver, base_tuple, latest_tag, latest_tuple, frozenset(tags), tag_gap, readme_bytes, readme_text, badge_line, cl_text, cl_info)


def parse_pr_title(
    title: str,
    *,
    override_type: str = "",
    override_scope: str = "",
    override_summary: str = "",
    override_bump: str = "",
) -> ParsedTitle:
    raw = str(title or "").strip()
    if not raw:
        raise ReleaseSyncError("PR 标题不能为空")
    ov_bump = str(override_bump or "").strip().lower()
    if ov_bump and ov_bump not in ("patch", "minor"):
        raise ReleaseSyncError(f"非法 --bump 值 {override_bump!r}（仅允许 patch 或 minor）")
    m = CONVENTIONAL_TITLE_RE.match(raw)
    if m and m.group("bang"):
        raise ReleaseSyncError(f"检测到破坏性变更标记 '!' ({raw!r})：MAJOR 递增须主人确认，自动发版中止")
    cc_type = str(override_type or "").strip().lower() or (m.group("type").lower() if m else "")
    cc_scope = str(override_scope or "").strip() or ((m.group("scope") or "").strip() if m else "")
    if any(ch in cc_scope for ch in ("\r", "\n", "`")):
        raise ReleaseSyncError(f"PR scope 包含非法字符: {cc_scope!r}")
    base_sum = str(override_summary or "").strip() or (m.group("summary").strip() if m else raw)
    summary = TRAILING_PR_SUFFIX_RE.sub("", re.sub(r"\s+", " ", base_sum).strip()).strip()
    if not summary:
        raise ReleaseSyncError(f"PR 摘要不能为空: {title!r}")
    if cc_type == "chore" and cc_scope.lower() == "release":
        raise ReleaseSyncError(f"禁止将纯发版提交 ({raw!r}) 作为业务 PR 再次归档发版")
    if ov_bump:
        bump, cc_type = ov_bump, cc_type or ("feat" if ov_bump == "minor" else "chore")
    elif cc_type in MINOR_TYPES:
        bump = "minor"
    elif cc_type in PATCH_TYPES:
        bump = "patch"
    else:
        raise ReleaseSyncError(f"PR 标题不符合 Conventional Commits 规范 ({raw!r})；已识别类型: {sorted(KNOWN_TYPES)}")
    return ParsedTitle(cc_type, cc_scope, summary, bump)


def _canon_section(raw_name: str) -> str:
    key = re.sub(r"\s+", " ", str(raw_name or "").strip()).lower()
    if key in SECTION_ALIASES:
        return SECTION_ALIASES[key]
    raise ReleaseSyncError(f"未识别的 Changelog 分类小节 {raw_name!r}；允许: {', '.join(CANONICAL_SECTION_ORDER)}")


def _clean_bullet(raw: str) -> str:
    text = re.sub(r"\s+", " ", str(raw or "").strip())
    if not text or PLACEHOLDER_BULLET_RE.fullmatch(text):
        raise ReleaseSyncError(f"Changelog 条目为空或占位符: {raw!r}")
    return text


def _strip_html_comments(block: str) -> str:
    out: list[str] = []
    buf: list[str] = []
    fc, fl = "", 0
    for line in block.splitlines(keepends=True):
        fc, fl, boundary = _update_fence(line.rstrip("\n"), fc, fl)
        if boundary or fc:
            if buf:
                out.append(HTML_COMMENT_RE.sub("", "".join(buf)))
                buf.clear()
            out.append(line)
        else:
            buf.append(line)
    if buf:
        out.append(HTML_COMMENT_RE.sub("", "".join(buf)))
    return "".join(out)


def _parse_md_notes(block: str, *, default_section: str) -> dict[str, list[str]]:
    cleaned = _strip_html_comments(block)
    sections: dict[str, list[str]] = {}
    cur_sec = default_section
    fc, fl = "", 0
    for line in cleaned.splitlines():
        fc, fl, boundary = _update_fence(line, fc, fl)
        st = line.strip()
        if not boundary and not fc:
            if not st:
                continue
            if mh := H3_HEADING_RE.match(st):
                cur_sec = _canon_section(mh.group(1))
                continue
            if mb := BULLET_LINE_RE.match(line):
                sections.setdefault(cur_sec, []).append(_clean_bullet(mb.group(1)))
                continue
        if (line.startswith("  ") or fc or boundary) and sections.get(cur_sec):
            cont = st[2:].strip() if (not fc and st.startswith(("- ", "* "))) else st
            if cont:
                sections[cur_sec][-1] += " " + cont
            continue
        if PLACEHOLDER_BULLET_RE.fullmatch(st):
            raise ReleaseSyncError(f"Changelog 明细仅包含占位符 {st!r}")
        raise ReleaseSyncError(f"Changelog 明细包含无法归类的非列表行: {st!r}")
    return {k: v for k, v in sections.items() if v}


def extract_changelog_from_pr_body(body: str, *, default_section: str) -> dict[str, list[str]]:
    text = str(body or "").replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        return {}
    fc, fl, active, collected = "", 0, False, []
    for line in text.splitlines():
        fc, fl, boundary = _update_fence(line, fc, fl)
        if not boundary and not fc:
            if not active:
                active = bool(CHANGELOG_BODY_H2_RE.match(line.strip()))
                continue
            if ANY_H1_H2_RE.match(line.strip()):
                break
        if active:
            collected.append(line)
    block = "\n".join(collected)
    return _parse_md_notes(block, default_section=default_section) if active and _strip_html_comments(block).strip() else {}


def parse_json_notes_payload(payload: Any) -> tuple[dict[str, list[str]], str]:
    if not isinstance(payload, dict):
        raise ReleaseSyncError(f"JSON notes 顶层必须为对象，实际为 {type(payload).__name__}")
    summary_ov = ""
    if "summary" in payload and payload["summary"] is not None:
        if not isinstance(payload["summary"], str):
            raise ReleaseSyncError("JSON notes 的 `summary` 必须为字符串")
        summary_ov = payload["summary"].strip()
    if "sections" in payload:
        bad = [k for k in payload if k not in ("sections", "summary") and not str(k).startswith("_")]
        if bad or not isinstance(payload["sections"], dict):
            raise ReleaseSyncError(f"JSON notes 结构非法（未知字段 {bad} 或 sections 非对象）")
        raw_secs = payload["sections"]
    else:
        raw_secs = {k: v for k, v in payload.items() if k != "summary" and not str(k).startswith("_")}
    sections: dict[str, list[str]] = {}
    for k, items in raw_secs.items():
        canon = _canon_section(k)
        if not isinstance(items, list) or not all(isinstance(it, str) for it in items):
            raise ReleaseSyncError(f"JSON notes 分类 {k!r} 必须为字符串数组")
        vals = [_clean_bullet(it) for it in items]
        if vals:
            sections.setdefault(canon, []).extend(vals)
    return sections, summary_ov


def resolve_pr_notes(spec: PRSpec, *, default_section: str) -> tuple[dict[str, list[str]], str, str]:
    summary_ov = ""
    if spec.has_explicit_notes:
        raw = spec.notes_raw
        if isinstance(raw, dict):
            sections, summary_ov = parse_json_notes_payload(raw)
        elif isinstance(raw, str) and (st := raw.replace("\r\n", "\n").replace("\r", "\n").strip()):
            if spec.notes_is_json or st.startswith(("{", "[")):
                try:
                    sections, summary_ov = parse_json_notes_payload(json.loads(st))
                except ValueError as exc:
                    raise ReleaseSyncError(f"无法解析 JSON notes: {exc}") from exc
            else:
                sections = _parse_md_notes(st, default_section=default_section)
        else:
            sections = {}
        source = "notes-file"
    elif spec.body.strip():
        sections = extract_changelog_from_pr_body(spec.body, default_section=default_section)
        source = "pr-body"
    else:
        raise ReleaseSyncError(f"PR #{spec.pr} 缺少 `--notes-file` 与含 `## Changelog` 的 PR 正文")
    if not sections:
        raise ReleaseSyncError(f"PR #{spec.pr} 未提供有效 Changelog 条目 ({source})")
    ordered: dict[str, list[str]] = {}
    for key in CANONICAL_SECTION_ORDER:
        if items := sections.get(key):
            tagged = []
            for it in items:
                c = it.strip()
                m = BULLET_TRAILING_PR_RE.search(c)
                if m and int(m.group(1) or m.group(2)) == spec.pr:
                    c = c[: m.start()].rstrip()
                tagged.append(f"{c}（#{spec.pr}）")
            ordered[key] = tagged
    return ordered, summary_ov, source


def apply_readme_version_update(readme_text: str, new_version: str) -> tuple[str, int]:
    m, expected_line = _find_readme_badge(readme_text)
    new_text = readme_text[: m.start(1)] + new_version + readme_text[m.end(1) :]
    old_lines, new_lines = readme_text.splitlines(), new_text.splitlines()
    changed = [i for i, (a, b) in enumerate(zip(old_lines, new_lines), 1) if a != b]
    if len(old_lines) != len(new_lines) or changed != [expected_line]:
        raise ReleaseSyncError(f"README.md 仅允许第 {expected_line} 行变更，实际: {changed}")
    return new_text, expected_line


def build_release_plan(repo_root: Path, pr_specs: Sequence[PRSpec], *, default_date: str, allow_tag_gap: bool = False, skip_archived: bool = False, create_tags: bool = True) -> ReleasePlan:
    if not pr_specs:
        raise ReleaseSyncError("至少需要提供 1 个业务 PR 才能生成发版计划")
    def_date = validate_date_str(default_date)
    baseline = inspect_baseline(repo_root, allow_tag_gap=allow_tag_gap, create_tags=create_tags)
    seen: set[int] = set()
    skipped: list[dict[str, Any]] = []
    active: list[PRSpec] = []
    for spec in pr_specs:
        if spec.pr <= 0 or spec.pr in seen:
            raise ReleaseSyncError(f"PR 编号非法或重复: #{spec.pr}")
        seen.add(spec.pr)
        if prev_ver := baseline.changelog_info.archived_prs.get(spec.pr):
            if skip_archived:
                skipped.append({"pr": spec.pr, "reason": "already-archived", "existing_version": prev_ver})
                continue
            raise ReleaseSyncError(f"PR #{spec.pr} 已归档于 `## [{prev_ver}]`，拒绝重复归档")
        active.append(spec)
    if not active:
        return ReleasePlan(baseline, (), tuple(skipped), baseline.version, def_date, "")

    cur = baseline.version_tuple
    blocks: list[str] = []
    planned: list[PlannedRelease] = []
    prefix = baseline.changelog_text[: baseline.changelog_info.insert_offset].rstrip("\n")
    suffix = baseline.changelog_text[baseline.changelog_info.insert_offset :]
    for spec in active:
        entry_date = validate_date_str(spec.date) if spec.date else def_date
        pt = parse_pr_title(spec.title, override_type=spec.override_type, override_scope=spec.override_scope, override_summary=spec.override_summary, override_bump=spec.override_bump)
        def_sec = DEFAULT_SECTION_BY_TYPE.get(pt.cc_type, "Docs & Chore")
        secs, notes_sum, src_kind = resolve_pr_notes(spec, default_section=def_sec)
        summary = TRAILING_PR_SUFFIX_RE.sub("", re.sub(r"\s+", " ", spec.override_summary.strip() or notes_sum or pt.summary).strip()).strip()
        if not summary:
            raise ReleaseSyncError(f"PR #{spec.pr} 摘要不能为空")
        nxt = (cur[0], cur[1] + 1, 0) if pt.bump == "minor" else (cur[0], cur[1], cur[2] + 1)
        ver = f"{nxt[0]}.{nxt[1]}.{nxt[2]}"
        tag = f"v{ver}" if create_tags else ""
        if ver in baseline.changelog_info.existing_versions or (create_tags and tag in baseline.all_tags):
            raise ReleaseSyncError(f"目标版本或 Tag 已存在: {tag or ver}")
        if create_tags and baseline.latest_tag_tuple is not None and nxt <= baseline.latest_tag_tuple:
            raise ReleaseSyncError(f"新版本 {ver} 不大于现有最新 Tag {baseline.latest_tag}")
        snip_lines = [f"## [{ver}] - {entry_date}", "", f"> **PR #{spec.pr}**（`{pt.type_scope_label}`）：{summary}"]
        for k in CANONICAL_SECTION_ORDER:
            if items := secs.get(k):
                snip_lines.extend(["", CANONICAL_SECTION_HEADING[k], *(f"- {it}" for it in items)])
        snippet = "\n".join(snip_lines)
        blocks.insert(0, snippet)
        ver_b = f"{ver}\n".encode("utf-8")
        rm_text, _ = apply_readme_version_update(baseline.readme_text, ver)
        rm_b = rm_text.encode("utf-8")
        cl_out = f"{prefix}\n\n" + "\n\n".join(blocks) + f"\n\n{suffix}"
        cl_b = (cl_out if cl_out.endswith("\n") else cl_out + "\n").encode("utf-8")
        for b, lbl in ((ver_b, "VERSION"), (rm_b, "README.md"), (cl_b, "CHANGELOG.md")):
            assert_strict_lf_bytes(b, f"{lbl}(planned)")
        planned.append(PlannedRelease(spec.pr, spec.title.strip(), pt.cc_type, pt.cc_scope, pt.type_scope_label, summary, pt.bump, ver, tag, entry_date, src_kind, secs, snippet, ver_b, rm_b, cl_b))
        cur = nxt
    return ReleasePlan(baseline, tuple(planned), tuple(skipped), planned[-1].version, planned[-1].date, "\n\n".join(blocks))


def _assert_triplet_invariants(wt: Path, prev_readme_bytes: bytes, badge_line: int) -> None:
    paths, untracked = _status_paths(wt)
    if untracked or not paths.issubset(ALLOWED_RELEASE_FILES_SET):
        raise ReleaseSyncError(f"检测到 3 文件白名单外改动或未跟踪文件: {sorted(paths)}")
    for cached in (False, True):
        cmd = ["diff", "--name-only", "-z", *(["--cached"] if cached else [])]
        dpaths = {p.decode("utf-8", errors="replace").replace("\\", "/") for p in _git_bytes(cmd, cwd=wt).stdout.split(b"\x00") if p}
        if not dpaths.issubset(ALLOWED_RELEASE_FILES_SET):
            raise ReleaseSyncError(f"git diff 检测到白名单外文件: {sorted(dpaths)}")
    for rel in ALLOWED_RELEASE_FILES:
        raw, _ = _read_lf(wt, rel)
        if not raw.endswith(b"\n"):
            raise ReleaseSyncError(f"{rel} 必须以 LF 结尾")
    old_l = prev_readme_bytes.decode("utf-8").splitlines()
    new_l = (wt / "README.md").read_bytes().decode("utf-8").splitlines()
    changed = [i for i, (a, b) in enumerate(zip(old_l, new_l), 1) if a != b]
    if len(old_l) != len(new_l) or changed != [badge_line]:
        raise ReleaseSyncError(f"README.md 写盘后仅允许第 {badge_line} 行变更，实际: {changed}")


def _run_mandatory_checks(wt: Path, _step: PlannedRelease | None = None) -> list[str]:
    scripts = _resolve_mandatory_check_scripts(wt)
    for rel in scripts:
        sp = _ensure_repo_file(wt, rel)
        try:
            proc = subprocess.run([sys.executable, "-X", "utf8", "-B", str(sp)], cwd=str(wt), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300, check=False, **_WIN_NO_WINDOW)
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise ReleaseSyncError(f"强制校验执行异常 {rel}: {exc}") from exc
        if proc.returncode != 0:
            raise ReleaseSyncError(f"强制校验失败: {rel} (exit={proc.returncode})\n{(proc.stderr or proc.stdout).strip()[-1000:]}")
    return list(scripts)


def _create_annotated_tag(wt: Path, *, commit_sha: str, tag_name: str, message: str) -> str:
    env = os.environ
    name = (env.get("GIT_COMMITTER_NAME") or _git(["config", "--get", "user.name"], cwd=wt, check=False).stdout.strip() or DEFAULT_RELEASE_GIT_NAME).strip()
    email = (env.get("GIT_COMMITTER_EMAIL") or _git(["config", "--get", "user.email"], cwd=wt, check=False).stdout.strip() or DEFAULT_RELEASE_GIT_EMAIL).strip()
    ts = int(datetime.now(timezone.utc).timestamp())
    payload = f"object {commit_sha}\ntype commit\ntag {tag_name}\ntagger {name} <{email}> {ts} +0000\n\n{message.rstrip()}\n"
    return _validate_oid(_git(["hash-object", "-t", "tag", "-w", "--stdin"], cwd=wt, input_text=payload).stdout, f"tag {tag_name}")


def _ls_remote_refs(wt: Path, remote: str, branch: str) -> tuple[dict[str, str], dict[str, str]]:
    out = _git(["ls-remote", "--heads", "--tags", remote, f"refs/heads/{branch}", "refs/tags/v*"], cwd=wt).stdout
    heads: dict[str, str] = {}
    tags: dict[str, str] = {}
    for line in out.splitlines():
        parts = line.split("\t", 1)
        if len(parts) != 2 or parts[1].endswith("^{}"):
            continue
        oid, ref = parts[0].strip().lower(), parts[1].strip()
        if ref.startswith("refs/heads/"):
            heads[ref[len("refs/heads/") :]] = oid
        elif ref.startswith("refs/tags/"):
            tags[ref[len("refs/tags/") :]] = oid
    return heads, tags


def _resolve_repo_root(raw: Path) -> Path:
    if not raw.is_dir():
        raise ReleaseSyncError(f"仓库目录不存在: {raw}")
    top = Path(_git(["rev-parse", "--show-toplevel"], cwd=raw).stdout.strip()).resolve()
    if raw.resolve() != top:
        raise ReleaseSyncError(f"--repo-dir 必须指向 Git 仓库根目录（实际: {top}）")
    return top


def _execute_apply(
    *,
    repo_dir: Path,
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
    create_tags: bool | None = None,
    _check_runner: Callable[[Path, PlannedRelease], Sequence[str]] | None = None,
    _tag_creator: Callable[..., str] | None = None,
    _push_runner: Callable[[Path, Sequence[str]], subprocess.CompletedProcess[str]] | None = None,
    _ls_remote_runner: Callable[[Path, str, str], tuple[dict[str, str], dict[str, str]]] | None = None,
) -> dict[str, Any]:
    repo_root = _resolve_repo_root(repo_dir)
    if _git(["check-ref-format", f"refs/heads/{branch}"], cwd=repo_root, check=False).returncode != 0:
        raise ReleaseSyncError(f"非法分支名: {branch!r}")
    if push and (allow_detached or no_fetch):
        raise ReleaseSyncError("--push 模式下禁止使用 --allow-detached 或 --no-fetch")
    dirty, _ = _status_paths(repo_root)
    if dirty:
        raise ReleaseSyncError(f"工作区不干净，拒绝发版: {sorted(dirty)[:10]}")
    cur_branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root).stdout.strip()
    if cur_branch == "HEAD":
        if not allow_detached:
            raise ReleaseSyncError("当前处于 detached HEAD（非推送演练可显式传 --allow-detached）")
    elif cur_branch != branch:
        raise ReleaseSyncError(f"当前分支为 {cur_branch!r}，期望 {branch!r}")

    tx_prefix = f"{TX_REF_PREFIX}/{uuid.uuid4().hex[:16]}"
    tx_refs: list[tuple[str, str]] = []
    tmp_base = env_rt if (env_rt := str(os.environ.get("RUNNER_TEMP") or "").strip()) and Path(env_rt).is_dir() else None
    parent_tmp: Path | None = None
    wt_dir: Path | None = None
    check_fn = _check_runner or _run_mandatory_checks
    tag_fn = _tag_creator or _create_annotated_tag
    ls_fn = _ls_remote_runner or _ls_remote_refs
    push_fn = _push_runner or (lambda cwd, args: _git(args, cwd=cwd, check=False))
    pushed = False
    reconciled = False
    records: list[dict[str, Any]] = []
    try:
        local_head = _validate_oid(_git(["rev-parse", "HEAD"], cwd=repo_root).stdout, "HEAD")
        if push:
            _git(["remote", "get-url", "--", remote], cwd=repo_root)
            base_ref = f"{tx_prefix}/base"
            _git(["fetch", "--no-tags", remote, f"+refs/heads/{branch}:{base_ref}"], cwd=repo_root)
            base_oid = _validate_oid(_git(["rev-parse", base_ref], cwd=repo_root).stdout, base_ref)
            tx_refs.append((base_ref, base_oid))
            if _git(["merge-base", "--is-ancestor", local_head, base_oid], cwd=repo_root, check=False).returncode != 0:
                raise ReleaseSyncError(f"本地 {branch} ({local_head[:12]}) 领先或分叉于 {remote}/{branch} ({base_oid[:12]})")
        else:
            base_oid = local_head

        parent_tmp = Path(tempfile.mkdtemp(prefix="autopilot_release_wt_", dir=tmp_base))
        wt_dir = parent_tmp / "worktree"
        _git(["-c", "core.autocrlf=false", "-c", "core.eol=lf", "worktree", "add", "--detach", str(wt_dir), base_oid], cwd=repo_root)
        eff_create_tags = resolve_create_tags(wt_dir) if create_tags is None else bool(create_tags)
        plan = build_release_plan(wt_dir, pr_specs, default_date=default_date, allow_tag_gap=allow_tag_gap, skip_archived=skip_archived, create_tags=eff_create_tags)
        if not plan.releases:
            return {"schema": SCHEMA_VERSION, "command": "apply", "ok": True, "noop": True, "dry_run": dry_run, "create_tags": eff_create_tags, "base_version": plan.baseline.version, "version": plan.baseline.version, "tag": (plan.baseline.latest_tag or "") if eff_create_tags else "", "commit_sha": base_oid, "pushed": False, "skipped_prs": list(plan.skipped_prs), "releases": []}

        if push and eff_create_tags:
            _, remote_tags = ls_fn(wt_dir, remote, branch)
            conflicts = [r.tag for r in plan.releases if r.tag in remote_tags]
            if conflicts:
                raise ReleaseSyncError(f"远端已存在冲突 Tag: {conflicts}")
            if not allow_tag_gap and plan.baseline.latest_tag:
                parsed_r = [(vt, t) for t in remote_tags if (vt := _parse_release_tag(t)) is not None]
                if parsed_r and max(parsed_r)[0] > plan.baseline.version_tuple:
                    raise ReleaseSyncError(f"远端最新 Tag ({max(parsed_r)[1]}) 领先于基线 {plan.baseline.version}")

        if dry_run:
            return {"schema": SCHEMA_VERSION, "command": "apply", "ok": True, "noop": False, "dry_run": True, "create_tags": eff_create_tags, "base_version": plan.baseline.version, "version": plan.final_version, "tag": plan.releases[-1].tag, "pushed": False, "files": list(ALLOWED_RELEASE_FILES), "checks_run": [], "checks_skipped": True, "skipped_prs": list(plan.skipped_prs), "releases": [{"pr": r.pr, "version": r.version, "tag": r.tag, "date": r.date, "bump": r.bump, "notes_source": r.notes_source} for r in plan.releases], "changelog_fragment": plan.changelog_fragment}

        prev_readme = plan.baseline.readme_bytes
        id_args = _git_identity_args(wt_dir)
        lf_cfg = ["-c", "core.autocrlf=false", "-c", "core.eol=lf"]
        for step in plan.releases:
            label = step.tag or f"v{step.version}"
            for rel, data in (("VERSION", step.step_version_bytes), ("README.md", step.step_readme_bytes), ("CHANGELOG.md", step.step_changelog_bytes)):
                _atomic_write(wt_dir / rel, data)
            _assert_triplet_invariants(wt_dir, prev_readme, plan.baseline.readme_badge_line)
            _git([*lf_cfg, "add", "--", *ALLOWED_RELEASE_FILES], cwd=wt_dir)
            pre_tree = _validate_oid(_git(["write-tree"], cwd=wt_dir).stdout, f"pre-tree {label}")
            expected = _resolve_mandatory_check_scripts(wt_dir)
            ran = list(check_fn(wt_dir, step))
            if tuple(ran) != expected:
                raise ReleaseSyncError(f"版本 {label} 校验列表不匹配: {ran} != {list(expected)}")
            _assert_triplet_invariants(wt_dir, prev_readme, plan.baseline.readme_badge_line)
            _git([*lf_cfg, "add", "--", *ALLOWED_RELEASE_FILES], cwd=wt_dir)
            if _validate_oid(_git(["write-tree"], cwd=wt_dir).stdout, f"post-tree {label}") != pre_tree:
                raise ReleaseSyncError(f"版本 {label} 校验期间工作树发生漂移")
            _git([*id_args, *lf_cfg, "commit", "-m", f"chore(release): {label}"], cwd=wt_dir)
            c_sha = _validate_oid(_git(["rev-parse", "HEAD"], cwd=wt_dir).stdout, f"commit {label}")
            if _validate_oid(_git(["rev-parse", "HEAD^{tree}"], cwd=wt_dir).stdout, f"tree {label}") != pre_tree:
                raise ReleaseSyncError(f"版本 {label} 提交树与校验通过树不一致")
            diff_names = {p.strip() for p in _git(["diff-tree", "--no-commit-id", "--name-only", "-r", c_sha], cwd=wt_dir).stdout.splitlines() if p.strip()}
            if not diff_names or not diff_names.issubset(ALLOWED_RELEASE_FILES_SET):
                raise ReleaseSyncError(f"提交 {label} 变更超出白名单: {sorted(diff_names)}")
            if eff_create_tags:
                t_sha = _validate_oid(tag_fn(wt_dir, commit_sha=c_sha, tag_name=step.tag, message=f"Release {step.tag} (PR #{step.pr})"), f"tag {step.tag}")
                tx_tag = f"{tx_prefix}/tags/{step.tag}"
                _git(["update-ref", tx_tag, t_sha, "0" * len(t_sha)], cwd=wt_dir)
                tx_refs.append((tx_tag, t_sha))
            else:
                t_sha = ""
                tx_tag = ""
            prev_readme = step.step_readme_bytes
            records.append({"pr": step.pr, "version": step.version, "tag": step.tag, "date": step.date, "bump": step.bump, "commit_sha": c_sha, "tree_sha": pre_tree, "tag_sha": t_sha, "checks_run": ran, "checks_passed": True, "tx_tag_ref": tx_tag})

        final_sha = records[-1]["commit_sha"]
        tx_head = f"{tx_prefix}/head"
        _git(["update-ref", tx_head, final_sha, "0" * len(final_sha)], cwd=wt_dir)
        tx_refs.append((tx_head, final_sha))
        if push:
            refspecs = [f"{tx_head}:refs/heads/{branch}", *(f"{r['tx_tag_ref']}:refs/tags/{r['tag']}" for r in records if r.get("tx_tag_ref"))]
            if any(rs.startswith("+") for rs in refspecs):
                raise ReleaseSyncError("禁止强制 refspec 推送")
            p_args = ["push", "--atomic", remote, *refspecs]
            try:
                proc = push_fn(wt_dir, p_args)
                ok_push = proc.returncode == 0
                err_txt = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
            except (subprocess.TimeoutExpired, OSError, ReleaseSyncError) as exc:
                ok_push, err_txt = False, str(exc)
            if ok_push:
                pushed = True
            else:
                r_heads, r_tags = ls_fn(wt_dir, remote, branch)
                if r_heads.get(branch) == final_sha and (not eff_create_tags or all(r_tags.get(r["tag"]) == r["tag_sha"] for r in records)):
                    pushed = reconciled = True
                else:
                    raise ReleaseSyncError(f"原子快进推送失败（严禁 --force）: {err_txt}")
    finally:
        for ref, oid in reversed(tx_refs):
            _git(["update-ref", "-d", ref, oid], cwd=repo_root, check=False)
        if wt_dir is not None:
            _git(["worktree", "remove", "--force", str(wt_dir)], cwd=repo_root, check=False)
            _git(["worktree", "prune"], cwd=repo_root, check=False)
        if parent_tmp is not None:
            shutil.rmtree(parent_tmp, ignore_errors=True)

    if pushed:
        _git(["fetch", remote, "--tags"] if eff_create_tags else ["fetch", "--no-tags", remote], cwd=repo_root, check=False)
        _git(["merge", "--ff-only", records[-1]["commit_sha"]], cwd=repo_root, check=False)
    pub = [{k: v for k, v in r.items() if k != "tx_tag_ref"} for r in records]
    last = pub[-1]
    return {"schema": SCHEMA_VERSION, "command": "apply", "ok": True, "noop": False, "dry_run": False, "create_tags": eff_create_tags, "base_version": plan.baseline.version, "version": last["version"], "tag": last["tag"], "commit_sha": last["commit_sha"], "tree_sha": last["tree_sha"], "tag_sha": last["tag_sha"], "pushed": pushed, "push_reconciled": reconciled, "remote": remote, "branch": branch, "files": list(ALLOWED_RELEASE_FILES), "checks_run": list(last["checks_run"]), "checks_skipped": False, "skipped_prs": list(plan.skipped_prs), "releases": pub}


def _read_ext_text(path_str: str) -> str:
    p = Path(path_str)
    if not p.is_file():
        raise ReleaseSyncError(f"外部输入文件不存在: {path_str}")
    raw = p.read_bytes()
    if raw.startswith(DLP_ENCRYPTION_MAGIC):
        raise ReleaseSyncError(f"外部输入文件疑似处于 DLP 加密态: {path_str}")
    return raw.decode("utf-8-sig", errors="strict")


def _load_pr_specs(args: argparse.Namespace) -> list[PRSpec]:
    if args.prs_json:
        if args.pr is not None or args.title:
            raise ReleaseSyncError("--prs-json 与 --pr/--title 互斥")
        raw = json.loads(_read_ext_text(args.prs_json))
        items = raw.get("prs") if isinstance(raw, dict) else raw
        if not isinstance(items, list) or not items:
            raise ReleaseSyncError("--prs-json 必须包含非空 PR 数组")
        specs: list[PRSpec] = []
        for it in items:
            if not isinstance(it, dict):
                raise ReleaseSyncError("PR 条目必须为 JSON 对象")
            num = it.get("pr")
            if not isinstance(num, int) or isinstance(num, bool) or num <= 0:
                raise ReleaseSyncError(f"PR 编号必须为正整数: {num!r}")
            body = _read_ext_text(it["body_file"]) if it.get("body_file") else str(it.get("body") or "")
            has_n = False
            n_raw: Any = None
            n_json = False
            if it.get("notes_file"):
                nf = str(it["notes_file"])
                has_n, n_raw, n_json = True, _read_ext_text(nf), nf.lower().endswith(".json")
            elif "notes" in it and it["notes"] is not None:
                has_n, n_raw, n_json = True, it["notes"], isinstance(it["notes"], dict)
            specs.append(PRSpec(num, str(it.get("title") or "").strip(), str(it.get("type") or ""), str(it.get("scope") or ""), str(it.get("summary") or ""), str(it.get("bump") or ""), str(it.get("date") or ""), body, n_raw, n_json, has_n))
        return specs
    if args.pr is None or not str(args.title or "").strip():
        raise ReleaseSyncError("请提供 --prs-json <file>，或同时提供 --pr <N> 与 --title \"...\"")
    body = _read_ext_text(args.body_file) if args.body_file else ""
    has_n = bool(args.notes_file)
    n_raw = _read_ext_text(args.notes_file) if has_n else None
    return [PRSpec(int(args.pr), args.title.strip(), args.pr_type, args.scope, args.summary, args.bump, args.date, body, n_raw, has_n and args.notes_file.lower().endswith(".json"), has_n)]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="release_sync.py", description="确定性发版同步工具（3 文件白名单 + 原子快进推送）")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_txt in (("plan", "零写入校验基线并输出发版计划 JSON"), ("apply", "在隔离工作树校验、提交、打附注 Tag 并可选原子推送")):
        p = sub.add_parser(name, help=help_txt)
        p.add_argument("--repo-dir", default="", help="Git 仓库根目录路径（默认当前目录）")
        p.add_argument("--remote", default="origin", help="远端名称（默认 origin）")
        p.add_argument("--branch", default="main", help="主线目标分支（默认 main）")
        p.add_argument("--no-fetch", action="store_true", help="跳过远端拉取（仅非推送模式）")
        p.add_argument("--prs-json", default="", help="按合入顺序排列的 PR 列表 JSON 文件")
        p.add_argument("--pr", type=int, default=None, help="单 PR 编号")
        p.add_argument("--title", default="", help="单 PR Conventional Commits 标题")
        p.add_argument("--type", dest="pr_type", default="")
        p.add_argument("--scope", default="")
        p.add_argument("--summary", default="")
        p.add_argument("--bump", choices=("patch", "minor"), default="")
        p.add_argument("--body-file", default="")
        p.add_argument("--notes-file", default="")
        p.add_argument("--date", default="", help="YYYY-MM-DD（默认当天）")
        p.add_argument("--allow-tag-gap", action="store_true")
        p.add_argument("--no-tags", action="store_true", help="跳过 Git Tag 校验、创建与推送，仅更新版本文件与 CHANGELOG（默认读取策略 release.create_tags）")
        p.add_argument("--skip-archived", action="store_true")
        if name == "apply":
            p.add_argument("--dry-run", action="store_true")
            p.add_argument("--push", action="store_true")
            p.add_argument("--allow-detached", action="store_true")
    return parser


def _run_cli_internal(
    argv: Sequence[str] | None = None,
    *,
    _check_runner: Callable[[Path, PlannedRelease], Sequence[str]] | None = None,
    _tag_creator: Callable[..., str] | None = None,
    _push_runner: Callable[[Path, Sequence[str]], subprocess.CompletedProcess[str]] | None = None,
    _ls_remote_runner: Callable[[Path, str, str], tuple[dict[str, str], dict[str, str]]] | None = None,
) -> tuple[int, dict[str, Any]]:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    remote = str(args.remote or "").strip()
    if not remote or remote.startswith("-") or ".." in remote or not REMOTE_NAME_RE.fullmatch(remote):
        raise ReleaseSyncError(f"非法远端名称: {args.remote!r}")
    def_date = args.date.strip() if args.date else datetime.now().strftime("%Y-%m-%d")
    specs = _load_pr_specs(args)
    repo_dir = Path(args.repo_dir or ".")
    create_tags_arg: bool | None = False if args.no_tags else None
    if args.command == "plan":
        root = _resolve_repo_root(repo_dir)
        eff_create_tags = resolve_create_tags(root) if create_tags_arg is None else create_tags_arg
        plan = build_release_plan(root, specs, default_date=def_date, allow_tag_gap=bool(args.allow_tag_gap), skip_archived=bool(args.skip_archived), create_tags=eff_create_tags)
        return 0, {"schema": SCHEMA_VERSION, "command": "plan", "ok": True, "noop": not plan.releases, "create_tags": eff_create_tags, "base_version": plan.baseline.version, "latest_tag": plan.baseline.latest_tag, "tag_gap": plan.baseline.tag_gap, "final_version": plan.final_version, "date": plan.date, "files": list(ALLOWED_RELEASE_FILES) if plan.releases else [], "skipped_prs": list(plan.skipped_prs), "releases": [{"pr": r.pr, "title": r.title, "type": r.cc_type, "scope": r.cc_scope, "summary": r.summary, "bump": r.bump, "version": r.version, "tag": r.tag, "date": r.date, "notes_source": r.notes_source, "sections": r.sections, "changelog_snippet": r.changelog_snippet} for r in plan.releases], "changelog_fragment": plan.changelog_fragment}
    return 0, _execute_apply(repo_dir=repo_dir, pr_specs=specs, default_date=def_date, remote=remote, branch=args.branch, no_fetch=bool(args.no_fetch), allow_tag_gap=bool(args.allow_tag_gap), skip_archived=bool(args.skip_archived), dry_run=bool(args.dry_run), push=bool(args.push), allow_detached=bool(args.allow_detached), create_tags=create_tags_arg, _check_runner=_check_runner, _tag_creator=_tag_creator, _push_runner=_push_runner, _ls_remote_runner=_ls_remote_runner)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        rc, payload = _run_cli_internal(argv)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return rc
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"schema": SCHEMA_VERSION, "ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
