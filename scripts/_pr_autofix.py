#!/usr/bin/env python3
"""Bounded, fail-closed PR auto-fix loop helpers for `scripts/pr_auto_review.py`.

Runs strictly from trusted `main` (via `.github/workflows/pr-autopilot.yml`):
- Counts prior auto-fix rounds from persistent HTML marker comments authored only
  by trusted accounts (repo owner / app bots / github-actions[bot]).
- Never modifies fork PRs, Draft PRs, held PRs, non-default base branches, or
  PRs touching `merge_gate.auto_merge.protected_paths`.
- Executes `agy` in `--mode accept-edits --sandbox` inside a token-free isolated
  temporary git clone, inspects every changed path (no protected paths, no
  symlinks, no submodule gitlinks, no BOM/CRLF on code/docs/config), runs local
  configured `auto_fix.verify_command`, posts the persistent round-claim comment
  BEFORE pushing, and pushes via `scripts/gh_bot.py --as <coder_role>` (no `--force`).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Callable, Sequence
import urllib.parse

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import merge_gate  # noqa: E402

DEFAULT_AUTOFIX_TIMEOUT_SEC = 480
DEFAULT_VERIFY_TIMEOUT_SEC = 180
DEFAULT_REVIEWER_BOT = "pr-reviewer[bot]"
DEFAULT_CODER_BOT = "pr-coder[bot]"
DEFAULT_GIT_FETCH_TIMEOUT_SEC = 120
DEFAULT_GIT_CLONE_TIMEOUT_SEC = 240
DEFAULT_GIT_CHECKOUT_TIMEOUT_SEC = 180
DEFAULT_GIT_PUSH_TIMEOUT_SEC = 120
DEFAULT_MAX_LOG_BYTES = 24000
VALID_AUTOFIX_TRIGGERS: frozenset[str] = frozenset({"p0-review", "ci-failed"})
_AGY_EFFORT_SUFFIXES: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
_LF_STRICT_EXTS: frozenset[str] = frozenset({".py", ".md", ".json", ".yml", ".yaml"})
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_AUTOFIX_MARKER_RE = re.compile(
    r"<!--\s*pr-autopilot-autofix:pr=(\d+):round=(\d+):base_sha=([0-9a-fA-F]{40}):trigger=([a-zA-Z0-9._-]+)\s*-->"
)
_L1_STEP_FAIL_RE = re.compile(r"\|\s*`([A-Za-z0-9_.-]+)`\s*\|\s*\*\*FAIL\*\*\s*\|")
_NON_DRIFT_ERROR_RE = re.compile(
    r"\[FAIL\]\s+suite=|Traceback \(most recent call last\):|dev_check\s*\([^)]*\):\s*FAIL|FAILED\s*\(",
    re.IGNORECASE,
)


def resolve_verify_command(af_cfg: dict[str, Any]) -> list[str]:
    """从 policy `review.auto_fix.verify_command` 解析本地校验命令数组（禁用 shell 拼接）。"""
    raw = af_cfg.get("verify_command")
    if isinstance(raw, list) and raw and all(isinstance(tok, str) and tok.strip() for tok in raw):
        return [sys.executable if tok.strip() == "{python}" else tok for tok in raw]
    return [sys.executable, "-X", "utf8", "-B", "tests/run_tests.py"]


def _resolve_temp_dir() -> str | None:
    """优先使用 GitHub Actions RUNNER_TEMP（与 runner 工作区同盘，避免跨盘 git clone 拷贝超时）。"""
    raw = str(os.environ.get("RUNNER_TEMP") or "").strip()
    if raw:
        cand = Path(raw)
        if cand.is_dir():
            return str(cand)
    return None


def _run_cmd_safe(
    runner: Callable[..., subprocess.CompletedProcess[str]],
    cmd: Sequence[str],
    *,
    label: str,
    timeout: int,
    cwd: Path | None = None,
) -> tuple[subprocess.CompletedProcess[str] | None, str]:
    kwargs: dict[str, Any] = {"timeout": timeout}
    if cwd is not None:
        kwargs["cwd"] = cwd
    try:
        return runner(list(cmd), **kwargs), ""
    except subprocess.TimeoutExpired:
        return None, f"{label} timed out after {timeout}s"
    except OSError as exc:
        return None, f"{label} failed to launch: {exc}"


def _is_external_golden_drift_only(failure_context: str) -> bool:
    """判断 CI 失败日志是否仅为仓外 L1 黄金指标漂移（golden_drift_compare），避免自动修复误回滚。"""
    cleaned = _ANSI_RE.sub("", str(failure_context or "")).strip()
    if not cleaned or cleaned.startswith("... (truncated to last "):
        return False
    if _NON_DRIFT_ERROR_RE.search(cleaned):
        return False
    failed_steps = _L1_STEP_FAIL_RE.findall(cleaned)
    return bool(failed_steps) and all(step == "golden_drift_compare" for step in failed_steps)


def autofix_marker(pr_number: int, round_num: int, base_sha: str, trigger: str) -> str:
    safe_trigger = re.sub(r"[^a-zA-Z0-9._-]", "_", trigger.strip() or "unknown")
    return (
        f"<!-- pr-autopilot-autofix:pr={int(pr_number)}:round={int(round_num)}:"
        f"base_sha={base_sha.lower()}:trigger={safe_trigger} -->"
    )


def trusted_marker_authors(
    repo: str,
    *,
    bot_login: str = DEFAULT_REVIEWER_BOT,
    coder_login: str = DEFAULT_CODER_BOT,
) -> frozenset[str]:
    names: set[str] = {"github-actions", "github-actions[bot]"}
    owner = repo.split("/", 1)[0].strip().lower() if "/" in repo else ""
    if owner:
        names.add(owner)
    for raw in (bot_login, coder_login):
        low = str(raw or "").strip().lower()
        if not low:
            continue
        names.add(low)
        if low.endswith("[bot]"):
            names.add(low[:-5])
        else:
            names.add(f"{low}[bot]")
    return frozenset(names)


def parse_autofix_markers_from_comments(
    comments: Sequence[dict[str, Any]],
    pr_number: int,
    *,
    trusted_authors: frozenset[str],
) -> tuple[int, set[str]]:
    """Return `(rounds_used, seen_base_shas)` from trusted PR issue comments."""
    seen_shas: set[str] = set()
    max_round = 0
    for item in comments:
        if not isinstance(item, dict):
            continue
        user = item.get("user") or item.get("author") or {}
        login = str(user.get("login") or "").strip().lower()
        if login not in trusted_authors:
            continue
        body = str(item.get("body") or "")
        for m in _AUTOFIX_MARKER_RE.finditer(body):
            if int(m.group(1)) != int(pr_number):
                continue
            rnum = int(m.group(2))
            sha_low = m.group(3).lower()
            seen_shas.add(sha_low)
            if rnum > max_round:
                max_round = rnum
    return max(len(seen_shas), max_round), seen_shas


def count_autofix_rounds(
    repo: str,
    pr_number: int,
    *,
    trusted_authors: frozenset[str],
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[int | None, set[str], str]:
    """Fetch PR comments and count trusted auto-fix rounds (fail-closed on API error)."""
    proc = runner(
        ["gh", "api", "--paginate", f"repos/{repo}/issues/{pr_number}/comments?per_page=100"],
        timeout=30,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-300:]
        return None, set(), f"failed to query PR comments for auto-fix round count: {detail}"
    items, err = merge_gate._parse_paginated_json_arrays(proc.stdout)
    if err or items is None:
        return None, set(), f"invalid PR comments JSON for auto-fix round count: {err}"
    used, seen_shas = parse_autofix_markers_from_comments(
        items, pr_number, trusted_authors=trusted_authors
    )
    return used, seen_shas, ""


def fetch_failed_run_log(
    repo: str,
    run_id: int | str,
    *,
    max_bytes: int = DEFAULT_MAX_LOG_BYTES,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[str, str]:
    """Fetch ANSI-stripped tail of failed GitHub Actions workflow run log."""
    rid = str(run_id or "").strip()
    if not rid.isdigit():
        return "", "missing numeric workflow_run id for failed log retrieval"
    proc, run_err = _run_cmd_safe(
        runner,
        ["gh", "run", "view", rid, "-R", repo, "--log-failed"],
        label="gh run view --log-failed",
        timeout=45,
    )
    if run_err or proc is None:
        return "", run_err or "gh run view --log-failed failed"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-300:]
        return "", f"gh run view --log-failed failed (rc={proc.returncode}): {detail}"
    cleaned = _ANSI_RE.sub("", proc.stdout or "")
    raw = cleaned.encode("utf-8", errors="replace")
    limit = max(2048, int(max_bytes))
    if len(raw) > limit:
        tail = raw[-limit:].decode("utf-8", errors="ignore")
        nl = tail.find("\n")
        if nl != -1 and nl < 512:
            tail = tail[nl + 1 :]
        cleaned = f"... (truncated to last {limit} bytes) ...\n{tail}"
    return cleaned.strip(), ""


def parse_porcelain_z_paths(raw: str) -> list[str]:
    """Parse `git status --porcelain=v1 -z -uall` capturing both rename/copy endpoints."""
    tokens = raw.split("\x00")
    paths: list[str] = []
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry:
            continue
        if len(entry) < 4:
            continue
        xy = entry[:2]
        path1 = entry[3:]
        if path1:
            paths.append(path1)
        if xy[0] in {"R", "C"} or xy[1] in {"R", "C"}:
            if idx < len(tokens) and tokens[idx]:
                paths.append(tokens[idx])
            idx += 1
    return paths


def _has_symlink_component(root: Path, rel_posix: str) -> bool:
    cur = root
    for part in rel_posix.split("/"):
        if not part or part == ".":
            continue
        cur = cur / part
        try:
            if cur.is_symlink():
                return True
        except OSError:
            return True
    return False


def inspect_fix_workspace(
    fix_dir: Path,
    protected_paths: Sequence[str],
    *,
    allow_protected_paths: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[list[str], list[str]]:
    """Validate candidate auto-fix changes inside `fix_dir` (fail-closed)."""
    proc = runner(
        ["git", "-c", "core.quotepath=false", "-C", str(fix_dir), "status", "--porcelain=v1", "-z", "-uall"],
        timeout=30,
    )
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
        if _has_symlink_component(fix_dir, norm):
            errors.append(f"symlink path forbidden in auto-fix: {norm}")
            continue
        if not allow_protected_paths:
            hit = merge_gate.matches_protected_path(norm, protected_paths)
            if hit is not None:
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
        errors.append("git diff --raw failed in fix workspace")
    else:
        for line in (raw_diff.stdout or "").splitlines():
            if line.startswith(":") and "160000" in line.split("\t", 1)[0]:
                errors.append(f"submodule gitlink change forbidden in auto-fix: {line[:100]}")

    return sorted(touched), errors


def build_autofix_prompt(
    *,
    pr_number: int,
    title: str,
    head_sha: str,
    round_num: int,
    max_rounds: int,
    trigger: str,
    changed_files: Sequence[str],
    protected_paths: Sequence[str],
    failure_context: str,
    reviewer_login: str = DEFAULT_REVIEWER_BOT,
    coder_login: str = DEFAULT_CODER_BOT,
    verify_cmd_display: str = "configured local verification command",
) -> str:
    file_block = "\n".join(f"- `{f}`" for f in changed_files[:80]) or "(none)"
    prot_block = "\n".join(f"- `{p}`" for p in protected_paths) or "(none)"
    trigger_desc = (
        f"blocking `P0` review finding(s) from `{reviewer_login}`"
        if trigger == "p0-review"
        else "failing `PR Check` CI step(s)"
    )
    return (
        f"You are `{coder_login}`, performing bounded automated fix **round {round_num}/{max_rounds}** "
        f"for PR #{pr_number} (`{title}`, head `{head_sha[:12]}`).\n\n"
        f"## Failure Trigger\nFix ONLY the verified root cause behind the {trigger_desc} below.\n\n"
        "## Hard Rules (Fail-Closed)\n"
        "1. Make the **minimal, surgical KISS edit** directly addressing the root cause. Do NOT refactor unrelated code.\n"
        "2. **NEVER modify, create, or delete any protected path**:\n"
        f"{prot_block}\n"
        "3. Keep `.py`, `.md`, `.json`, `.yml`, `.yaml` files strictly **UTF-8 without BOM** and **LF (`\\n`)** line endings.\n"
        "4. Respect the repository's existing dependency policy and runtime constraints.\n"
        "5. Do NOT weaken assertions, delete tests, or suppress real lint checks to hide a bug.\n"
        "6. Shell execution is restricted by `--sandbox`; edit files directly. The harness will run "
        f"`{verify_cmd_display}`, verify the diff, commit, and push automatically after you exit.\n"
        "7. If a real fix requires editing a protected path or human product decision, exit WITHOUT editing files and explain why.\n\n"
        f"## PR Changed Files ({len(changed_files)})\n{file_block}\n\n"
        f"## Failure Evidence\n```text\n{failure_context.strip()}\n```\n"
    )


def run_agy_fix(
    agy_bin: str,
    prompt: str,
    *,
    work_dir: Path,
    model: str,
    effort: str,
    timeout_sec: int = DEFAULT_AUTOFIX_TIMEOUT_SEC,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[bool, str]:
    """Execute `agy --print --mode accept-edits --sandbox` inside isolated `work_dir`."""
    with tempfile.TemporaryDirectory(prefix="autopilot-agy-fix-") as td:
        tmp = Path(td)
        prompt_path = tmp / "autofix-prompt.md"
        prompt_path.write_text(prompt, encoding="utf-8", newline="\n")

        tsec = max(60, int(timeout_sec))
        cmd = [
            agy_bin,
            "--model",
            model,
            "--mode",
            "accept-edits",
            "--sandbox",
            "--add-dir",
            str(tmp),
            "--output-format",
            "json",
            "--print-timeout",
            f"{tsec}s",
        ]
        eff_low = effort.strip().lower()
        model_low = model.strip().lower()
        if eff_low in _AGY_EFFORT_SUFFIXES and not any(
            model_low.endswith(f"-{s}") for s in _AGY_EFFORT_SUFFIXES
        ):
            cmd.extend(["--effort", eff_low])
        budget_sec = max(60, tsec - 60)
        cmd.append(
            f"--print=Read and apply the minimal auto-fix instructions in {prompt_path}. "
            "Edit only files inside the workspace; do not run sandbox-blocked shell commands or git commit/push. "
            f"Finish within {budget_sec}s (at most ~20 targeted reads/edits) and summarize what you changed."
        )
        try:
            proc = runner(cmd, cwd=work_dir, input_text="", timeout=tsec + 30)
        except subprocess.TimeoutExpired:
            return False, f"agy auto-fix timed out after {tsec}s"
        except (FileNotFoundError, OSError) as exc:
            return False, f"failed to launch agy auto-fix: {exc}"

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[-400:]
            return False, f"agy auto-fix exited rc={proc.returncode}: {detail}"

        raw_out = (proc.stdout or "").strip()
        if raw_out:
            try:
                env = json.loads(raw_out)
                if isinstance(env, dict):
                    st = str(env.get("status") or "").strip().upper()
                    if st and st != "SUCCESS":
                        return False, f"agy auto-fix status={st}: {str(env.get('response') or '')[:240]}"
            except json.JSONDecodeError:
                pass
        return True, ""


def _fetch_remote_branch_sha(
    repo: str,
    head_branch: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[str | None, str]:
    encoded_branch = urllib.parse.quote(head_branch, safe="/")
    proc = runner(["gh", "api", f"repos/{repo}/git/ref/heads/{encoded_branch}"], timeout=20)
    if proc.returncode != 0:
        return None, (proc.stderr or proc.stdout or "").strip()[-200:]
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return None, str(exc)
    if not isinstance(data, dict):
        return None, "non-object ref payload"
    oid = str(((data.get("object") or {}).get("sha")) or "").strip()
    return oid or None, "" if oid else "missing object.sha"


def _post_comment_body(
    repo: str,
    pr_number: int,
    body: str,
    *,
    bot_role: str = "",
    gh_bot_path: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[bool, str]:
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="\n",
        prefix="autopilot-autofix-note-",
        suffix=".md",
        delete=False,
    ) as cf:
        cf.write(body)
        cpath = Path(cf.name)
    try:
        role_clean = bot_role.strip()
        if role_clean and gh_bot_path is not None:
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
                return True, ""
        proc = runner(
            ["gh", "pr", "comment", str(pr_number), "-R", repo, "--body-file", str(cpath)],
            timeout=30,
        )
        if proc.returncode != 0:
            return False, (proc.stderr or proc.stdout or "").strip()[-240:]
        return True, ""
    finally:
        try:
            cpath.unlink(missing_ok=True)
        except OSError:
            pass


def attempt_bounded_autofix(
    *,
    repo: str,
    pr_number: int,
    pr_meta: dict[str, Any],
    pr_files: Sequence[dict[str, Any]] | None,
    head_sha: str,
    trigger: str,
    failure_context: str,
    policy: dict[str, Any],
    repo_root: Path,
    agy_bin: str,
    gh_bot_path: Path,
    dry_run: bool = False,
    run_url: str = "",
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[str, dict[str, Any]]:
    """Attempt one bounded auto-fix round.

    Returns `(outcome, info)` where `outcome` is one of:
    - `"pushed"`: fix passed checks and was pushed via the configured coder bot.
    - `"superseded"`: PR head moved before fix could be pushed.
    - `"dry-run"`: eligible to fix, skipped due to dry-run.
    - `"escalate"`: ineligible, budget exhausted, or failed (details in `info["blockers"]`).
    """
    rev_cfg = policy.get("review") or {}
    raw_max_rounds = rev_cfg.get("max_auto_fix_rounds", 0)
    if not merge_gate._is_non_negative_int(raw_max_rounds) or raw_max_rounds == 0:
        return "escalate", {"reason": trigger, "blockers": ["auto-fix disabled (max_auto_fix_rounds=0)"]}
    max_rounds = int(raw_max_rounds)

    af_cfg = rev_cfg.get("auto_fix") or {}
    if not isinstance(af_cfg, dict) or af_cfg.get("enabled") is not True:
        return "escalate", {"reason": trigger, "blockers": ["review.auto_fix.enabled is not true"]}

    af_engine = str(af_cfg.get("engine") or "agy").strip().lower()
    if af_engine != "agy":
        return "escalate", {"reason": "autofix-error", "blockers": [f"unsupported auto_fix.engine {af_engine!r} (expected 'agy')"]}

    triggers = {str(t).strip().lower() for t in (af_cfg.get("triggers") or []) if str(t).strip()}
    if trigger not in VALID_AUTOFIX_TRIGGERS or trigger not in triggers:
        return "escalate", {"reason": trigger, "blockers": [f"auto-fix trigger {trigger!r} is disabled in policy"]}

    if pr_meta.get("isCrossRepository") is not False:
        return "escalate", {"reason": "fork-pr", "blockers": ["cross-repository/unknown fork PR excluded from auto-fix"]}

    default_branch = str(policy.get("default_branch") or "main").strip() or "main"
    head_branch = str(pr_meta.get("headRefName") or "").strip()
    if not head_branch or head_branch == default_branch:
        return "escalate", {"reason": trigger, "blockers": [f"unsafe/missing PR headRefName: {head_branch!r}"]}

    am_cfg = ((policy.get("merge_gate") or {}).get("auto_merge")) or {}
    block_label_set = {str(x).strip().lower() for x in (am_cfg.get("block_labels") or []) if str(x).strip()}
    existing_labels = merge_gate._extract_label_names(pr_meta.get("labels"))
    hit_labels = [lbl for lbl in existing_labels if lbl.lower() in block_label_set]
    if hit_labels:
        return "escalate", {
            "reason": "guardrail-blocked",
            "blockers": [f"auto-fix blocked by label(s): {', '.join(sorted(set(hit_labels)))}"],
        }

    protected_paths = list(am_cfg.get("protected_paths") or [])
    allow_protected = bool(af_cfg.get("allow_protected_paths", False))
    if not protected_paths and not allow_protected:
        return "escalate", {"reason": trigger, "blockers": ["missing auto_merge.protected_paths (fail-closed)"]}

    changed_paths: list[str] = []
    if not isinstance(pr_files, (list, tuple)) or len(pr_files) == 0:
        return "escalate", {"reason": trigger, "blockers": ["PR changed file list missing/empty (fail-closed)"]}
    reported_count = pr_meta.get("changedFiles")
    if reported_count is not None and (
        not merge_gate._is_non_negative_int(reported_count) or reported_count > len(pr_files)
    ):
        return "escalate", {"reason": trigger, "blockers": ["truncated PR file list (fail-closed)"]}
    for entry in pr_files:
        if not isinstance(entry, dict):
            return "escalate", {"reason": trigger, "blockers": ["invalid PR file entry (fail-closed)"]}
        for key in ("filename", "previous_filename"):
            raw_ep = entry.get(key)
            if not raw_ep and key == "filename":
                raw_ep = entry.get("path")
            if not raw_ep:
                continue
            norm, err = merge_gate._normalize_repo_rel_path(raw_ep)
            if err:
                return "escalate", {"reason": trigger, "blockers": [f"unsafe PR path: {err}"]}
            changed_paths.append(norm)
            if not allow_protected:
                hit = merge_gate.matches_protected_path(norm, protected_paths)
                if hit is not None:
                    return "escalate", {
                        "reason": "guardrail-blocked",
                        "blockers": [f"PR touches protected meta-path `{norm}` (rule: `{hit}`); auto-fix skipped for human review."],
                    }

    bot_login = str(rev_cfg.get("bot_login") or DEFAULT_REVIEWER_BOT).strip()
    coder_role = str(af_cfg.get("coder_role") or "coder").strip()
    coder_login = str(af_cfg.get("coder_login") or DEFAULT_CODER_BOT).strip()
    trusted = trusted_marker_authors(repo, bot_login=bot_login, coder_login=coder_login)
    rounds_used, seen_shas, cnt_err = count_autofix_rounds(
        repo, pr_number, trusted_authors=trusted, runner=runner
    )
    if rounds_used is None:
        return "escalate", {"reason": "autofix-error", "blockers": [cnt_err]}
    if head_sha.lower() in seen_shas:
        return "escalate", {
            "reason": "autofix-exhausted",
            "rounds_used": rounds_used,
            "max_rounds": max_rounds,
            "blockers": [f"auto-fix was already attempted on commit `{head_sha[:12]}` ({rounds_used}/{max_rounds} rounds used)."],
        }
    if rounds_used >= max_rounds:
        return "escalate", {
            "reason": "autofix-exhausted",
            "rounds_used": rounds_used,
            "max_rounds": max_rounds,
            "blockers": [f"auto-fix round budget exhausted ({rounds_used}/{max_rounds} rounds used); manual fix required."],
        }

    next_round = rounds_used + 1
    if dry_run:
        return "dry-run", {
            "round": next_round,
            "max_rounds": max_rounds,
            "trigger": trigger,
            "head_branch": head_branch,
        }

    if not agy_bin:
        return "escalate", {"reason": "autofix-error", "blockers": ["`agy` executable not found for auto-fix."]}
    if not failure_context.strip():
        return "escalate", {"reason": "autofix-error", "blockers": [f"empty failure context for trigger {trigger!r}."]}
    if trigger == "ci-failed" and _is_external_golden_drift_only(failure_context):
        return "escalate", {
            "reason": "external-golden-drift",
            "blockers": [
                "CI 仅在仓外 L1 黄金基线漂移检查（`golden_drift_compare`）失败；"
                "预期文件位于仓外回归目录（`golden/expected.json`），自动修复无法改动仓外基线，"
                "已按保守策略跳过自动修复以避免误回滚，请人工核对漂移后按需执行 `--update-golden` 并重跑 `PR Check`。"
            ],
        }

    # Fetch exact PR head ref into trusted runner repo first, then clone locally so fix_dir stays token-free.
    fetch_proc, fetch_err = _run_cmd_safe(
        runner,
        ["git", "-C", str(repo_root), "fetch", "--no-tags", "origin", f"+refs/heads/{head_branch}:refs/remotes/origin/{head_branch}"],
        label=f"git fetch `{head_branch}`",
        timeout=DEFAULT_GIT_FETCH_TIMEOUT_SEC,
    )
    if fetch_err or fetch_proc is None:
        return "escalate", {"reason": "autofix-error", "blockers": [f"failed to fetch PR branch `{head_branch}`: {fetch_err}"]}
    if fetch_proc.returncode != 0:
        return "escalate", {
            "reason": "autofix-error",
            "blockers": [f"failed to fetch PR branch `{head_branch}`: {(fetch_proc.stderr or fetch_proc.stdout).strip()[-240:]}"],
        }
    oid_proc, oid_err = _run_cmd_safe(
        runner,
        ["git", "-C", str(repo_root), "rev-parse", f"refs/remotes/origin/{head_branch}"],
        label="git rev-parse PR branch",
        timeout=15,
    )
    if oid_err or oid_proc is None:
        return "escalate", {"reason": "autofix-error", "blockers": [f"failed to verify fetched PR branch tip: {oid_err}"]}
    fetched_oid = (oid_proc.stdout or "").strip()
    if oid_proc.returncode != 0 or fetched_oid.lower() != head_sha.lower():
        return "superseded", {"reason": f"PR branch moved during fetch: expected {head_sha[:12]}, got {fetched_oid[:12]}"}

    model = str(af_cfg.get("model") or "gemini-4-neon-medium").strip()
    effort = str(af_cfg.get("effort") or "medium").strip()
    timeout_sec = int(af_cfg.get("timeout_sec") or DEFAULT_AUTOFIX_TIMEOUT_SEC)
    run_verify = bool(af_cfg.get("run_verify", af_cfg.get("run_dev_check", True)))
    verify_cmd = resolve_verify_command(af_cfg)
    verify_timeout_sec = int(af_cfg.get("verify_timeout_sec") or DEFAULT_VERIFY_TIMEOUT_SEC)
    verify_disp = " ".join(
        "python" if tok == sys.executable else tok for tok in verify_cmd
    )

    with tempfile.TemporaryDirectory(prefix="pr-autopilot-fix-", dir=_resolve_temp_dir()) as td:
        td_path = Path(td)
        empty_hooks = td_path / "empty-hooks"
        empty_hooks.mkdir()
        fix_dir = td_path / "repo"

        cl, cl_err = _run_cmd_safe(
            runner,
            ["git", "-c", f"core.hooksPath={empty_hooks}", "clone", "--no-checkout", str(repo_root), str(fix_dir)],
            label="git clone isolated fix repo",
            timeout=DEFAULT_GIT_CLONE_TIMEOUT_SEC,
        )
        if cl_err or cl is None:
            return "escalate", {
                "reason": "autofix-error",
                "blockers": [f"failed to create isolated fix clone: {cl_err}"],
            }
        if cl.returncode != 0:
            return "escalate", {
                "reason": "autofix-error",
                "blockers": [f"failed to create isolated fix clone: {(cl.stderr or cl.stdout).strip()[-240:]}"],
            }
        cfg_proc, cfg_err = _run_cmd_safe(
            runner,
            ["git", "-C", str(fix_dir), "config", "--local", "core.hooksPath", str(empty_hooks)],
            label="git config core.hooksPath",
            timeout=15,
        )
        if cfg_err or cfg_proc is None or cfg_proc.returncode != 0:
            detail = cfg_err or (cfg_proc.stderr or cfg_proc.stdout).strip()[-240:]
            return "escalate", {"reason": "autofix-error", "blockers": [f"failed to isolate hooksPath in fix clone: {detail}"]}
        co, co_err = _run_cmd_safe(
            runner,
            ["git", "-C", str(fix_dir), "checkout", "-B", head_branch, head_sha],
            label=f"git checkout {head_sha[:12]}",
            timeout=DEFAULT_GIT_CHECKOUT_TIMEOUT_SEC,
        )
        if co_err or co is None:
            return "escalate", {
                "reason": "autofix-error",
                "blockers": [f"failed to checkout {head_sha[:12]} in fix clone: {co_err}"],
            }
        if co.returncode != 0:
            return "escalate", {
                "reason": "autofix-error",
                "blockers": [f"failed to checkout {head_sha[:12]} in fix clone: {(co.stderr or co.stdout).strip()[-240:]}"],
            }

        prompt = build_autofix_prompt(
            pr_number=pr_number,
            title=str(pr_meta.get("title") or "").strip(),
            head_sha=head_sha,
            round_num=next_round,
            max_rounds=max_rounds,
            trigger=trigger,
            changed_files=sorted(set(changed_paths)),
            protected_paths=protected_paths,
            failure_context=failure_context,
            reviewer_login=bot_login,
            coder_login=coder_login,
            verify_cmd_display=verify_disp,
        )
        ok_fix, fix_err = run_agy_fix(
            agy_bin,
            prompt,
            work_dir=fix_dir,
            model=model,
            effort=effort,
            timeout_sec=timeout_sec,
            runner=runner,
        )
        if not ok_fix:
            return "escalate", {
                "reason": "autofix-failed",
                "round": next_round,
                "max_rounds": max_rounds,
                "blockers": [f"auto-fix round {next_round}/{max_rounds} failed: {fix_err}"],
            }

        touched, diff_errs = inspect_fix_workspace(
            fix_dir, protected_paths, allow_protected_paths=allow_protected, runner=runner
        )
        if diff_errs:
            return "escalate", {
                "reason": "autofix-rejected",
                "round": next_round,
                "max_rounds": max_rounds,
                "blockers": [f"auto-fix round {next_round}/{max_rounds} rejected: {e}" for e in diff_errs],
            }

        if run_verify:
            prev_pyc = os.environ.get("PYTHONDONTWRITEBYTECODE")
            os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
            try:
                dc, dc_err = _run_cmd_safe(
                    runner,
                    verify_cmd,
                    label=verify_disp,
                    cwd=fix_dir,
                    timeout=verify_timeout_sec,
                )
            finally:
                if prev_pyc is None:
                    os.environ.pop("PYTHONDONTWRITEBYTECODE", None)
                else:
                    os.environ["PYTHONDONTWRITEBYTECODE"] = prev_pyc
            if dc_err or dc is None:
                return "escalate", {
                    "reason": "autofix-check-failed",
                    "round": next_round,
                    "max_rounds": max_rounds,
                    "blockers": [f"auto-fix round {next_round}/{max_rounds} aborted: {dc_err}; commit discarded."],
                }
            if dc.returncode != 0:
                tail = ((dc.stdout or "") + "\n" + (dc.stderr or "")).strip()[-500:]
                return "escalate", {
                    "reason": "autofix-check-failed",
                    "round": next_round,
                    "max_rounds": max_rounds,
                    "blockers": [
                        f"auto-fix round {next_round}/{max_rounds} failed local `{verify_disp}` (rc={dc.returncode}); commit discarded.",
                        f"tail: {tail}",
                    ],
                }
            # Remove stray __pycache__ directories without descending into VCS/dependency trees
            prune_dirs = frozenset({".git", ".venv", "venv", "node_modules"})
            for dirpath, dirnames, _filenames in os.walk(fix_dir):
                if "__pycache__" in dirnames:
                    shutil.rmtree(Path(dirpath) / "__pycache__", ignore_errors=True)
                    dirnames.remove("__pycache__")
                dirnames[:] = [d for d in dirnames if d not in prune_dirs]

        # Ensure PR head SHA has not moved before claiming the round and pushing
        live_oid, ref_err = _fetch_remote_branch_sha(repo, head_branch, runner=runner)
        if live_oid is None:
            return "escalate", {
                "reason": "autofix-error",
                "blockers": [f"failed to confirm remote branch tip before push: {ref_err}"],
            }
        if live_oid.lower() != head_sha.lower():
            return "superseded", {"reason": f"PR head moved before push: reviewed {head_sha[:12]}, remote {live_oid[:12]}"}

        # Stage only verified touched paths inside isolated clone BEFORE posting claim marker
        add_proc, add_err = _run_cmd_safe(
            runner, ["git", "-C", str(fix_dir), "add", "-A", "--", *touched], label="git add", timeout=30
        )
        if add_err or add_proc is None or add_proc.returncode != 0:
            detail = add_err or (add_proc.stderr or add_proc.stdout).strip()[-240:]
            return "escalate", {"reason": "autofix-error", "blockers": [f"git add failed: {detail}"]}
        commit_msg = f"fix(autopilot): 自动修复 PR #{pr_number} 的 {trigger}（第 {next_round}/{max_rounds} 轮）"
        cm_proc, cm_err = _run_cmd_safe(
            runner,
            [
                sys.executable,
                "-X",
                "utf8",
                "-B",
                str(gh_bot_path),
                "commit",
                "--as",
                coder_role,
                "--repo",
                str(fix_dir),
                "-m",
                commit_msg,
            ],
            label="gh_bot commit",
            timeout=60,
        )
        if cm_err or cm_proc is None or cm_proc.returncode != 0:
            detail = cm_err or (cm_proc.stderr or cm_proc.stdout).strip()[-240:]
            return "escalate", {"reason": "autofix-error", "blockers": [f"gh_bot commit failed: {detail}"]}
        new_sha_proc, _new_sha_err = _run_cmd_safe(
            runner, ["git", "-C", str(fix_dir), "rev-parse", "HEAD"], label="git rev-parse HEAD", timeout=15
        )
        new_sha = (new_sha_proc.stdout or "").strip() if new_sha_proc is not None else ""

        # Post persistent round-claim marker BEFORE push (fail-closed so push is always counted)
        marker = autofix_marker(pr_number, next_round, head_sha, trigger)
        files_md = ", ".join(f"`{p}`" for p in touched[:15])
        if len(touched) > 15:
            files_md += f"（另含 {len(touched) - 15} 个文件）"
        note_lines = [
            marker,
            f"### PR Autopilot 自动修复：第 `{next_round}/{max_rounds}` 轮（`{trigger}`）",
            "",
            f"- **模型**：`{model}`（`--mode accept-edits --sandbox`） | **提交者**：`{coder_login}`",
            f"- **基准 SHA**：`{head_sha[:12]}` → **修复 SHA**：`{new_sha[:12] or '待生成'}`",
            f"- **改动文件（{len(touched)}）**：{files_md}",
            f"- **本地门禁**：`{verify_disp}` **通过**" if run_verify else "- **本地门禁**：策略配置跳过",
        ]
        if run_url:
            note_lines.append(f"- **触发运行**：{run_url}")
        note_lines.extend(["", "正在推送修复提交，以触发下一轮 `PR Check` + `PR Autopilot` 闭环检查。"])
        ok_note, note_err = _post_comment_body(
            repo,
            pr_number,
            "\n".join(note_lines) + "\n",
            bot_role=coder_role,
            gh_bot_path=gh_bot_path,
            runner=runner,
        )
        if not ok_note:
            return "escalate", {
                "reason": "autofix-error",
                "blockers": [f"failed to record persistent auto-fix round marker before push (fail-closed): {note_err}"],
            }

        push_proc, push_err = _run_cmd_safe(
            runner,
            [
                sys.executable,
                "-X",
                "utf8",
                "-B",
                str(gh_bot_path),
                "push",
                "--as",
                coder_role,
                "--repo",
                str(fix_dir),
                "--branch",
                head_branch,
            ],
            label="gh_bot push",
            timeout=DEFAULT_GIT_PUSH_TIMEOUT_SEC,
        )
        if push_err or push_proc is None or push_proc.returncode != 0:
            detail = push_err or (push_proc.stderr or push_proc.stdout).strip()[-240:]
            return "escalate", {
                "reason": "autofix-error",
                "round": next_round,
                "max_rounds": max_rounds,
                "blockers": [f"gh_bot push failed after round {next_round}/{max_rounds} claim: {detail}"],
            }

        return "pushed", {
            "round": next_round,
            "max_rounds": max_rounds,
            "trigger": trigger,
            "base_sha": head_sha,
            "fix_sha": new_sha,
            "head_branch": head_branch,
            "changed_files": touched,
        }
