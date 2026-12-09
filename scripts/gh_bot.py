#!/usr/bin/env python3
"""Multi-bot GitHub App PR & review helper (PR Autopilot Kit).

Enables distinct GitHub App bot identities (e.g. coder `myorg-coder[bot]` and
reviewer `myorg-reviewer[bot]`) to push feature branches, open PRs, and submit real
GitHub reviews (`REQUEST_CHANGES` / `APPROVE` / `COMMENT`), while keeping GitHub
App permissions least-privileged (no merge subcommand).

Secrets boundary:
- Bot configuration and `.pem` private keys MUST live outside the git repository
  (default: `~/.config/pr-autopilot/gh-apps/config.json`, override via
  `PR_AUTOPILOT_GH_APPS_CONFIG` or `--config`).
- Installation tokens are minted ephemerally in memory (1-hour lifetime, scoped
  to a single repository) and are never written to git config or stdout.
- Merge operations are intentionally unsupported by this GitHub App tool to keep
  App permissions least-privileged; once SHA-pinned approval, green `PR Check`
  CI, and `MERGEABLE` gates all pass, squash merging is executed via owner
  `gh pr merge --squash --match-head-commit` by the repository owner or their
  explicitly authorized GitHub Actions PR Autopilot workflow.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
_WIN_NO_WINDOW: dict[str, object] = {"startupinfo": subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=subprocess.SW_HIDE)} if hasattr(subprocess, "STARTF_USESHOWWINDOW") else {}
import sys
import tempfile
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = Path.home() / ".config" / "pr-autopilot" / "gh-apps" / "config.json"
PROTECTED_BRANCHES = frozenset({"main", "master"})
GITHUB_API_ROOT = "https://api.github.com"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def assert_outside_repo(path: Path, *, repo_root: Path = REPO_ROOT, label: str = "secret file") -> None:
    """Block reading private keys or bot secret config from inside the repository."""
    if _is_within(path, repo_root):
        raise ValueError(
            f"Refusing to load {label} from inside the git repository: {path}. "
            f"Store GitHub App keys under {DEFAULT_CONFIG_PATH.parent}."
        )


def resolve_config_path(explicit: str = "") -> Path:
    raw = (
        explicit
        or os.environ.get("PR_AUTOPILOT_GH_APPS_CONFIG")
        or os.environ.get("GH_BOT_CONFIG")
        or ""
    ).strip()
    return Path(raw).expanduser() if raw else DEFAULT_CONFIG_PATH


def load_bot_config(config_path: Path, *, repo_root: Path = REPO_ROOT) -> dict[str, Any]:
    assert_outside_repo(config_path, repo_root=repo_root, label="GitHub App config")
    if not config_path.is_file():
        raise FileNotFoundError(
            f"GitHub App bot config not found at {config_path}. "
            "Create it outside the repo (see docs/gh-bot-workflow.md)."
        )
    data = json.loads(config_path.read_text(encoding="utf-8"))
    owner = (data.get("owner") or "").strip()
    repo = (data.get("repo") or "").strip()
    bots = data.get("bots")
    if not owner or not repo or not isinstance(bots, dict) or not bots:
        raise ValueError(f"Invalid GitHub App config schema in {config_path}")

    resolved_bots: dict[str, dict[str, Any]] = {}
    for role_key, raw_bot in bots.items():
        if not isinstance(raw_bot, dict):
            raise ValueError(f"Invalid bot entry for {role_key!r}")
        slug = str(raw_bot.get("slug") or "").strip()
        login = str(raw_bot.get("login") or (f"{slug}[bot]" if slug else "")).strip()
        app_id = int(raw_bot["app_id"])
        inst_id = int(raw_bot["installation_id"])
        bot_uid = int(raw_bot.get("bot_user_id") or 0)
        pem_raw = str(raw_bot.get("private_key") or "").strip()
        if not slug or not pem_raw:
            raise ValueError(f"Bot {role_key!r} missing required slug or private_key")
        pem_path = Path(pem_raw).expanduser()
        if not pem_path.is_absolute():
            pem_path = config_path.parent / pem_path
        assert_outside_repo(pem_path, repo_root=repo_root, label=f"private key for {role_key}")
        resolved_bots[role_key] = {
            "key": role_key,
            "slug": slug,
            "login": login,
            "role": str(raw_bot.get("role") or role_key),
            "app_id": app_id,
            "installation_id": inst_id,
            "bot_user_id": bot_uid,
            "private_key_path": pem_path,
            "allow_push": bool(raw_bot.get("allow_push", False)),
            "allow_pr_create": bool(raw_bot.get("allow_pr_create", False)),
            "allow_review": bool(raw_bot.get("allow_review", True)),
        }

    return {
        "config_path": config_path,
        "owner": owner,
        "repo": repo,
        "bots": resolved_bots,
    }


def bot_git_identity(bot: dict[str, Any]) -> tuple[str, str]:
    """Return canonical (name, noreply_email) so GitHub attributes commits to the bot avatar."""
    login = bot["login"]
    uid = int(bot.get("bot_user_id") or 0)
    if uid > 0:
        email = f"{uid}+{login}@users.noreply.github.com"
    else:
        email = f"{login}@users.noreply.github.com"
    return login, email


def _find_openssl_executable() -> str:
    found = shutil.which("openssl")
    if found:
        return found
    if os.name == "nt":
        for cand in (
            Path(r"C:\Program Files\Git\usr\bin\openssl.exe"),
            Path(r"C:\Program Files (x86)\Git\usr\bin\openssl.exe"),
        ):
            if cand.is_file():
                return str(cand)
    return ""


def sign_rs256(signing_input: bytes, pem_path: Path) -> bytes:
    """Sign JWT input bytes with RSASSA-PKCS1-v1_5 SHA-256 using cryptography or openssl CLI."""
    if not pem_path.is_file():
        raise FileNotFoundError(f"Private key file not found: {pem_path}")
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        key = serialization.load_pem_private_key(pem_path.read_bytes(), password=None)
        return key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    except ImportError:
        openssl_bin = _find_openssl_executable()
        if not openssl_bin:
            raise RuntimeError(
                "Neither Python 'cryptography' nor 'openssl' CLI is available to sign GitHub App JWT."
            )
        proc = subprocess.run(
            [openssl_bin, "dgst", "-sha256", "-sign", str(pem_path)],
            input=signing_input,
            capture_output=True,
            timeout=30,
            check=False,
            **_WIN_NO_WINDOW
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"openssl RS256 signing failed (rc={proc.returncode}): {err}")
        return proc.stdout


def build_app_jwt(app_id: int, pem_path: Path, *, now: int | None = None, ttl_sec: int = 540) -> str:
    """Create a GitHub App RS256 JWT valid for <=10 minutes (with 60s clock-drift backdate)."""
    ts = int(time.time()) if now is None else int(now)
    header = {"alg": "RS256", "typ": "JWT"}
    payload = {"iat": ts - 60, "exp": ts + min(ttl_sec, 540), "iss": str(app_id)}
    h_b64 = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    sig = sign_rs256(signing_input, pem_path)
    return f"{h_b64}.{p_b64}.{_b64url(sig)}"


def github_api_request(
    method: str,
    path: str,
    token: str,
    *,
    body: dict[str, Any] | None = None,
    timeout: int = 30,
) -> dict[str, Any] | list[Any]:
    url = path if path.startswith("https://") else GITHUB_API_ROOT + path
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "pr-autopilot-gh-bot/1",
    }
    raw_body: bytes | None = None
    if body is not None:
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(url, data=raw_body, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", errors="replace").strip()
            return json.loads(text) if text else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"GitHub API {method.upper()} {path} failed ({exc.code}): {detail}") from None


def mint_installation_token(cfg: dict[str, Any], bot: dict[str, Any]) -> dict[str, Any]:
    """Mint a short-lived installation access token scoped strictly to the configured repo."""
    jwt_token = build_app_jwt(bot["app_id"], bot["private_key_path"])
    resp = github_api_request(
        "POST",
        f"/app/installations/{bot['installation_id']}/access_tokens",
        jwt_token,
        body={"repositories": [cfg["repo"]]},
    )
    if not isinstance(resp, dict) or not resp.get("token"):
        raise RuntimeError(f"Unexpected installation token response for {bot['login']}")
    return {
        "token": str(resp["token"]),
        "expires_at": str(resp.get("expires_at") or ""),
        "permissions": dict(resp.get("permissions") or {}),
        "repository_selection": str(resp.get("repository_selection") or ""),
    }


def _git_current_branch(repo_dir: Path) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
        **_WIN_NO_WINDOW
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git rev-parse failed in {repo_dir}: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout.strip()


def assert_non_protected_branch(branch: str) -> str:
    cleaned = (branch or "").strip()
    if not cleaned or cleaned == "HEAD":
        raise ValueError("Refusing operation on detached HEAD or empty branch name.")
    short = cleaned[len("refs/heads/") :] if cleaned.startswith("refs/heads/") else cleaned
    if short in PROTECTED_BRANCHES:
        raise ValueError(f"Refusing bot write operation on protected branch {short!r}.")
    return short


def _make_askpass_script(tmp_dir: Path) -> Path:
    if os.name == "nt":
        script = tmp_dir / "git_askpass.cmd"
        script.write_text(
            "@echo off\r\n"
            "setlocal\r\n"
            "set PROMPT=%~1\r\n"
            "echo %PROMPT% | findstr /I \"Username\" >nul\r\n"
            "if %errorlevel%==0 (\r\n"
            "  echo x-access-token\r\n"
            ") else (\r\n"
            "  echo %PR_AUTOPILOT_GH_BOT_TOKEN%\r\n"
            ")\r\n",
            encoding="ascii",
        )
        return script
    script = tmp_dir / "git_askpass.sh"
    script.write_text(
        "#!/bin/sh\n"
        "case \"$1\" in\n"
        "  *Username*) printf '%s\\n' 'x-access-token' ;;\n"
        "  *) printf '%s\\n' \"$PR_AUTOPILOT_GH_BOT_TOKEN\" ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    os.chmod(script, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return script


def _read_text_or_file(text: str, file_path: str) -> str:
    if file_path:
        return Path(file_path).read_text(encoding="utf-8").strip()
    return (text or "").strip()


def cmd_check(cfg: dict[str, Any], role_selector: str) -> dict[str, Any]:
    targets = list(cfg["bots"].keys()) if role_selector == "all" else [role_selector]
    results: dict[str, Any] = {}
    for key in targets:
        if key not in cfg["bots"]:
            raise ValueError(f"Unknown bot role {key!r}; configured: {sorted(cfg['bots'].keys())}")
        bot = cfg["bots"][key]
        minted = mint_installation_token(cfg, bot)
        name, email = bot_git_identity(bot)
        results[key] = {
            "ok": True,
            "slug": bot["slug"],
            "login": bot["login"],
            "role": bot["role"],
            "app_id": bot["app_id"],
            "installation_id": bot["installation_id"],
            "git_author": f"{name} <{email}>",
            "allow_push": bot["allow_push"],
            "allow_pr_create": bot["allow_pr_create"],
            "allow_review": bot["allow_review"],
            "expires_at": minted["expires_at"],
            "granted_permissions": minted["permissions"],
        }
    return {
        "ok": True,
        "owner": cfg["owner"],
        "repo": cfg["repo"],
        "bots": results,
    }


def cmd_git_author(cfg: dict[str, Any], role: str) -> dict[str, Any]:
    bot = _get_bot(cfg, role)
    name, email = bot_git_identity(bot)
    return {
        "ok": True,
        "role": role,
        "login": bot["login"],
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": email,
    }


def _get_bot(cfg: dict[str, Any], role: str) -> dict[str, Any]:
    if role not in cfg["bots"]:
        raise ValueError(f"Unknown bot role {role!r}; configured: {sorted(cfg['bots'].keys())}")
    return cfg["bots"][role]


def cmd_commit(cfg: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    bot = _get_bot(cfg, args.role)
    if not bot["allow_push"]:
        raise PermissionError(f"Bot {bot['login']} ({args.role}) is read-only and cannot create commits.")
    repo_dir = Path(args.repo).resolve()
    branch = assert_non_protected_branch(_git_current_branch(repo_dir))
    name, email = bot_git_identity(bot)

    env = os.environ.copy()
    env["GIT_AUTHOR_NAME"] = name
    env["GIT_AUTHOR_EMAIL"] = email
    env["GIT_COMMITTER_NAME"] = name
    env["GIT_COMMITTER_EMAIL"] = email

    git_cmd = ["git", "-C", str(repo_dir), "commit"]
    if args.all:
        git_cmd.append("-a")
    if args.amend_author:
        git_cmd.extend(["--amend", "--reset-author", "--no-edit"])
    else:
        msg = _read_text_or_file(args.message, args.message_file)
        if not msg:
            raise ValueError("Commit message (-m or --message-file) is required unless --amend-author is set.")
        git_cmd.extend(["-m", msg])

    proc = subprocess.run(
        git_cmd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
        **_WIN_NO_WINDOW
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git commit failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()}")

    rev = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=True,
        **_WIN_NO_WINDOW
    ).stdout.strip()
    return {
        "ok": True,
        "role": args.role,
        "login": bot["login"],
        "branch": branch,
        "commit": rev,
        "author": f"{name} <{email}>",
    }


def _extraheader_reset_args(remote_url: str) -> list[str]:
    """Reset inherited git `http*.extraheader` entries (e.g. actions/checkout read-only token)."""
    args = ["-c", "http.extraheader="]
    parsed = urllib.parse.urlsplit(remote_url)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        origin = f"{parsed.scheme}://{parsed.netloc}"
        args.extend(["-c", f"http.{origin}/.extraheader=", "-c", f"http.{origin}.extraheader="])
    return args


def cmd_push(
    cfg: dict[str, Any],
    args: argparse.Namespace,
    *,
    _remote_url_override: str = "",
) -> dict[str, Any]:
    bot = _get_bot(cfg, args.role)
    if not bot["allow_push"]:
        raise PermissionError(f"Bot {bot['login']} ({args.role}) is not permitted to push branches.")
    repo_dir = Path(args.repo).resolve()
    branch = assert_non_protected_branch(args.branch or _git_current_branch(repo_dir))
    minted = mint_installation_token(cfg, bot)
    if minted["permissions"].get("contents") != "write":
        raise PermissionError(
            f"GitHub App {bot['login']} lacks contents:write permission (got {minted['permissions']})."
        )

    remote_url = _remote_url_override or f"https://github.com/{cfg['owner']}/{cfg['repo']}.git"
    with tempfile.TemporaryDirectory(prefix="pr_autopilot_askpass_") as td:
        tmp_root = Path(td)
        askpass = _make_askpass_script(tmp_root)
        # Isolate Git hooks completely while the child process carries an installation token
        # so worktree pre-push hooks cannot run or inherit PR_AUTOPILOT_GH_BOT_TOKEN.
        empty_hooks = tmp_root / "empty_hooks"
        empty_hooks.mkdir()

        env = os.environ.copy()
        env["PR_AUTOPILOT_GH_BOT_TOKEN"] = minted["token"]
        env["GIT_ASKPASS"] = str(askpass)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GCM_INTERACTIVE"] = "never"

        push_cmd = [
            "git",
            "-C",
            str(repo_dir),
            "-c",
            "credential.helper=",
            *_extraheader_reset_args(remote_url),
            "-c",
            f"core.askPass={askpass}",
            "-c",
            f"core.hooksPath={empty_hooks}",
            "push",
            "--no-verify",
        ]
        if args.force_with_lease:
            push_cmd.append("--force-with-lease")
        push_cmd.extend(["-u", remote_url, f"HEAD:refs/heads/{branch}"])

        proc = subprocess.run(
            push_cmd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
            **_WIN_NO_WINDOW
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).replace(minted["token"], "***")
            raise RuntimeError(f"git push failed (rc={proc.returncode}): {err.strip()}")

    return {
        "ok": True,
        "role": args.role,
        "login": bot["login"],
        "branch": branch,
        "remote": f"{cfg['owner']}/{cfg['repo']}",
    }


def cmd_pr_create(cfg: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    bot = _get_bot(cfg, args.role)
    if not bot["allow_pr_create"]:
        raise PermissionError(f"Bot {bot['login']} ({args.role}) is not permitted to open PRs.")
    repo_dir = Path(args.repo).resolve()
    head = assert_non_protected_branch(args.head or _git_current_branch(repo_dir))
    base = (args.base or "main").strip()
    body_text = _read_text_or_file(args.body, args.body_file)
    if not args.title.strip():
        raise ValueError("--title must be non-empty")

    minted = mint_installation_token(cfg, bot)
    if minted["permissions"].get("pull_requests") != "write":
        raise PermissionError(
            f"GitHub App {bot['login']} lacks pull_requests:write permission (got {minted['permissions']})."
        )

    payload = {
        "title": args.title.strip(),
        "head": head,
        "base": base,
        "body": body_text,
        "draft": bool(args.draft),
    }
    resp = github_api_request(
        "POST",
        f"/repos/{cfg['owner']}/{cfg['repo']}/pulls",
        minted["token"],
        body=payload,
    )
    assert isinstance(resp, dict)
    return {
        "ok": True,
        "role": args.role,
        "author": (resp.get("user") or {}).get("login", bot["login"]),
        "number": resp.get("number"),
        "url": resp.get("html_url"),
        "head": head,
        "base": base,
        "draft": resp.get("draft", False),
    }


def cmd_pr_review(cfg: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    bot = _get_bot(cfg, args.role)
    if not bot["allow_review"]:
        raise PermissionError(f"Bot {bot['login']} ({args.role}) is not permitted to review PRs.")

    event = args.event
    body_text = _read_text_or_file(args.body, args.body_file)
    if event in ("REQUEST_CHANGES", "COMMENT") and not body_text:
        raise ValueError(f"--body or --body-file is required for {event} reviews.")

    reviewed_sha = (getattr(args, "commit_id", "") or "").strip()
    if event in ("APPROVE", "REQUEST_CHANGES") and not reviewed_sha:
        raise ValueError(
            f"--commit-id (--head-sha) is required for {event} reviews to prevent reviewing a stale PR head."
        )
    if reviewed_sha and not re.fullmatch(r"[0-9a-fA-F]{7,40}", reviewed_sha):
        raise ValueError(f"Invalid --commit-id {reviewed_sha!r}; expected 7-40 hexadecimal characters.")

    comments: list[dict[str, Any]] = []
    if args.comments_json:
        raw_c = json.loads(Path(args.comments_json).read_text(encoding="utf-8"))
        if not isinstance(raw_c, list):
            raise ValueError("--comments-json must contain a JSON array of review comment objects")
        comments = raw_c

    minted = mint_installation_token(cfg, bot)
    if minted["permissions"].get("pull_requests") != "write":
        raise PermissionError(
            f"GitHub App {bot['login']} lacks pull_requests:write permission (got {minted['permissions']})."
        )

    pr_info = github_api_request(
        "GET",
        f"/repos/{cfg['owner']}/{cfg['repo']}/pulls/{args.pr}",
        minted["token"],
    )
    assert isinstance(pr_info, dict)
    pr_author = ((pr_info.get("user") or {}).get("login") or "").strip()
    if pr_author.lower() == bot["login"].lower() and event in ("APPROVE", "REQUEST_CHANGES"):
        raise PermissionError(
            f"Refusing self-review: PR #{args.pr} was opened by {pr_author}, "
            f"so {bot['login']} cannot submit {event}."
        )

    pr_head_sha = ((pr_info.get("head") or {}).get("sha") or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{40}", pr_head_sha):
        raise RuntimeError(f"PR #{args.pr} metadata missing valid 40-char head.sha (got {pr_head_sha!r}).")
    if reviewed_sha and not pr_head_sha.lower().startswith(reviewed_sha.lower()):
        raise RuntimeError(
            f"PR #{args.pr} head SHA mismatch: reviewed {reviewed_sha}, current head is {pr_head_sha}. "
            f"Re-review latest commits before submitting {event}."
        )

    payload: dict[str, Any] = {
        "event": event,
        "body": body_text,
        "commit_id": pr_head_sha,
    }
    if comments:
        payload["comments"] = comments
    resp = github_api_request(
        "POST",
        f"/repos/{cfg['owner']}/{cfg['repo']}/pulls/{args.pr}/reviews",
        minted["token"],
        body=payload,
    )
    assert isinstance(resp, dict)
    return {
        "ok": True,
        "role": args.role,
        "reviewer": (resp.get("user") or {}).get("login", bot["login"]),
        "pr": args.pr,
        "pr_author": pr_author,
        "commit_id": pr_head_sha,
        "state": resp.get("state"),
        "review_id": resp.get("id"),
        "url": resp.get("html_url"),
    }


def cmd_pr_comment(cfg: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    bot = _get_bot(cfg, args.role)
    body_text = _read_text_or_file(args.body, args.body_file)
    if not body_text:
        raise ValueError("--body or --body-file is required for pr-comment.")
    minted = mint_installation_token(cfg, bot)
    resp = github_api_request(
        "POST",
        f"/repos/{cfg['owner']}/{cfg['repo']}/issues/{args.pr}/comments",
        minted["token"],
        body={"body": body_text},
    )
    assert isinstance(resp, dict)
    return {
        "ok": True,
        "role": args.role,
        "author": (resp.get("user") or {}).get("login", bot["login"]),
        "pr": args.pr,
        "comment_id": resp.get("id"),
        "url": resp.get("html_url"),
    }


def cmd_pr_view(cfg: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    role = args.role or next(iter(cfg["bots"].keys()))
    bot = _get_bot(cfg, role)
    minted = mint_installation_token(cfg, bot)
    pr_info = github_api_request(
        "GET",
        f"/repos/{cfg['owner']}/{cfg['repo']}/pulls/{args.pr}",
        minted["token"],
    )
    reviews = github_api_request(
        "GET",
        f"/repos/{cfg['owner']}/{cfg['repo']}/pulls/{args.pr}/reviews",
        minted["token"],
    )
    assert isinstance(pr_info, dict) and isinstance(reviews, list)
    return {
        "ok": True,
        "number": pr_info.get("number"),
        "title": pr_info.get("title"),
        "state": pr_info.get("state"),
        "draft": pr_info.get("draft"),
        "author": (pr_info.get("user") or {}).get("login"),
        "head": (pr_info.get("head") or {}).get("ref"),
        "head_sha": (pr_info.get("head") or {}).get("sha"),
        "base": (pr_info.get("base") or {}).get("ref"),
        "url": pr_info.get("html_url"),
        "reviews": [
            {
                "id": r.get("id"),
                "reviewer": (r.get("user") or {}).get("login"),
                "state": r.get("state"),
                "submitted_at": r.get("submitted_at"),
                "body": r.get("body"),
            }
            for r in reviews
        ],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Multi-bot GitHub App PR/review helper "
            "(no merge subcommand; gated squash merges run via owner "
            "`gh pr merge --match-head-commit` by the repository owner or "
            "explicitly authorized GitHub Actions PR Autopilot workflow)"
        )
    )
    parser.add_argument(
        "--config",
        default="",
        help=f"Path to out-of-repo bot config JSON (default: {DEFAULT_CONFIG_PATH})",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="Verify GitHub App key signing & installation permissions")
    p_check.add_argument("--as", dest="role", default="all", help="Bot role key or 'all' (default: all)")

    p_auth = sub.add_parser("git-author", help="Print canonical bot GIT_AUTHOR_* / GIT_COMMITTER_* metadata")
    p_auth.add_argument("--as", dest="role", required=True, help="Bot role key (e.g. coder)")

    p_commit = sub.add_parser("commit", help="Create a git commit attributed to a coder bot on a feature branch")
    p_commit.add_argument("--as", dest="role", required=True, help="Bot role key (e.g. coder)")
    p_commit.add_argument("--repo", default=".", help="Git worktree path (default: cwd)")
    p_commit.add_argument("-m", "--message", default="", help="Commit message")
    p_commit.add_argument("--message-file", default="", help="Read commit message from UTF-8 file")
    p_commit.add_argument("-a", "--all", action="store_true", help="Stage all modified tracked files (git commit -a)")
    p_commit.add_argument("--amend-author", action="store_true", help="Amend HEAD author/committer to the bot identity")

    p_push = sub.add_parser("push", help="Push a non-main feature branch using a coder bot installation token")
    p_push.add_argument("--as", dest="role", required=True, help="Bot role key (e.g. coder)")
    p_push.add_argument("--repo", default=".", help="Git worktree path (default: cwd)")
    p_push.add_argument("--branch", default="", help="Target branch name (default: current worktree branch)")
    p_push.add_argument("--force-with-lease", action="store_true", help="Pass --force-with-lease to git push")

    p_pr = sub.add_parser("pr-create", help="Open a GitHub PR authored by a coder bot")
    p_pr.add_argument("--as", dest="role", required=True, help="Bot role key (e.g. coder)")
    p_pr.add_argument("--repo", default=".", help="Git worktree path (default: cwd)")
    p_pr.add_argument("--head", default="", help="Head feature branch (default: current worktree branch)")
    p_pr.add_argument("--base", default="main", help="Base branch (default: main)")
    p_pr.add_argument("--title", required=True, help="PR title")
    p_pr.add_argument("--body", default="", help="PR description body")
    p_pr.add_argument("--body-file", default="", help="Read PR body from UTF-8 file")
    p_pr.add_argument("--draft", action="store_true", help="Open as draft PR")

    p_rev = sub.add_parser("pr-review", help="Submit APPROVE / REQUEST_CHANGES / COMMENT review as a reviewer bot")
    p_rev.add_argument("--as", dest="role", required=True, help="Bot role key (e.g. reviewer)")
    p_rev.add_argument("--pr", type=int, required=True, help="Pull request number")
    ev_group = p_rev.add_mutually_exclusive_group(required=True)
    ev_group.add_argument("--approve", dest="event", action="store_const", const="APPROVE", help="Approve PR")
    ev_group.add_argument(
        "--request-changes",
        dest="event",
        action="store_const",
        const="REQUEST_CHANGES",
        help="Request changes (block/reject PR until fixed)",
    )
    ev_group.add_argument("--comment", dest="event", action="store_const", const="COMMENT", help="Post comment review")
    p_rev.add_argument(
        "--commit-id",
        "--head-sha",
        dest="commit_id",
        default="",
        help="Reviewed PR head commit SHA (7-40 hex; required for --approve/--request-changes; pinned in review POST commit_id)",
    )
    p_rev.add_argument("--body", default="", help="Review summary body")
    p_rev.add_argument("--body-file", default="", help="Read review body from UTF-8 file")
    p_rev.add_argument("--comments-json", default="", help="Optional JSON file of inline review comments")

    p_cmt = sub.add_parser("pr-comment", help="Post a PR conversation comment as a bot")
    p_cmt.add_argument("--as", dest="role", required=True, help="Bot role key (e.g. coder or reviewer)")
    p_cmt.add_argument("--pr", type=int, required=True, help="Pull request number")
    p_cmt.add_argument("--body", default="", help="Comment body")
    p_cmt.add_argument("--body-file", default="", help="Read comment body from UTF-8 file")

    p_view = sub.add_parser("pr-view", help="Inspect PR status and review history")
    p_view.add_argument("--as", dest="role", default="", help="Bot role key (default: first configured bot)")
    p_view.add_argument("--pr", type=int, required=True, help="Pull request number")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cfg_path = resolve_config_path(args.config)
        cfg = load_bot_config(cfg_path)
        extra_repo = getattr(args, "repo", "") or ""
        if extra_repo:
            extra_root = Path(extra_repo).resolve()
            assert_outside_repo(cfg_path, repo_root=extra_root, label="GitHub App config")
            for role_key, bot in cfg["bots"].items():
                assert_outside_repo(bot["private_key_path"], repo_root=extra_root, label=f"private key for {role_key}")
        if args.command == "check":
            res = cmd_check(cfg, args.role)
        elif args.command == "git-author":
            res = cmd_git_author(cfg, args.role)
        elif args.command == "commit":
            res = cmd_commit(cfg, args)
        elif args.command == "push":
            res = cmd_push(cfg, args)
        elif args.command == "pr-create":
            res = cmd_pr_create(cfg, args)
        elif args.command == "pr-review":
            res = cmd_pr_review(cfg, args)
        elif args.command == "pr-comment":
            res = cmd_pr_comment(cfg, args)
        elif args.command == "pr-view":
            res = cmd_pr_view(cfg, args)
        else:
            raise ValueError(f"Unsupported command: {args.command}")
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
