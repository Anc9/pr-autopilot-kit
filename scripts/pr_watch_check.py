#!/usr/bin/env python3
"""Lightweight read-only PR watcher probe for per-session recurring PR watches.

Passive by default so Runner `PR Autopilot` exclusively owns bounded auto-fix without
conversation-side race conditions: returns a compact JSON object indicating whether to
stay quiet (`noop`, including while `PR Check` fails and Runner auto-fix is still
pending/running) or alert and cancel the recurring schedule (`notify_needs_human`,
`notify_ready`, `done_merged`, `done_closed`). Pass `--notify-check-failures` to opt in
to legacy one-time-per-SHA `notify_pr_check_failed` alerts.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any

_WIN_NO_WINDOW: dict[str, object] = (
    {"startupinfo": subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=subprocess.SW_HIDE)}
    if hasattr(subprocess, "STARTF_USESHOWWINDOW")
    else {}
)
PR_FIELDS = "number,title,url,state,isDraft,headRefName,headRefOid,labels,statusCheckRollup,comments"
STATE_COMMENT_RE = re.compile(r"<!--\s*pr-loop-state:([A-Za-z0-9_-]+=*)\s*-->")
PAUSE_MARKER_RE = re.compile(r"<!--\s*pr-autopilot:pr=(\d+):sha=([0-9a-fA-F]{7,40}):status=([a-zA-Z0-9._-]+)\s*-->")
JOB_URL_RE = re.compile(r"/actions/runs/(\d+)/job/(\d+)")
RUN_URL_RE = re.compile(r"https://github\.com/[A-Za-z0-9._/-]+/actions/runs/\d+(?:/job/\d+)?")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
TS_PREFIX_RE = re.compile(r"^.*?\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s*")
CARD_AUTHORS = frozenset({"github-actions", "github-actions[bot]"})
FAIL_CONCLUSIONS = frozenset({"FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED"})
NON_PAUSE_MARKER_STATUSES = frozenset({
    "ready-to-merge",
    "dry-run-ready",
    "release-fast-track",
    "version-sync-fast-track",
    "doc-fast-track",
})
MAX_LOG_CHARS = 600
MAX_LOG_LINES = 12


def _run_cmd(cmd: list[str], *, timeout: int = 25) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        **_WIN_NO_WINDOW,
    )


def _parse_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    try:
        dt = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s)
    except ValueError:
        return None
    return (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).astimezone(timezone.utc)


def _default_state_path(repo: str, pr_number: int) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", repo.strip())
    return Path(tempfile.gettempdir()) / "pr-autopilot-watch" / f"{safe}-{int(pr_number)}.json"


def _load_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.stem + "-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _sha_matches(candidate: str, head_sha: str) -> bool:
    c, h = (candidate or "").strip().lower(), (head_sha or "").strip().lower()
    if not c or not h:
        return False
    return h.startswith(c) or c.startswith(h)


def _author_login(comment: dict[str, Any]) -> str:
    return str(((comment.get("author") or {}).get("login")) or "").strip().lower()


def _decode_status_card(comments: list[dict[str, Any]], pr_number: int) -> dict[str, Any] | None:
    marker = f"<!-- pr-loop-card:v1:pr={int(pr_number)} -->"
    for cm in reversed(comments):
        if _author_login(cm) not in CARD_AUTHORS:
            continue
        body = str(cm.get("body") or "")
        if marker not in body:
            continue
        m = STATE_COMMENT_RE.search(body)
        if not m or len(m.group(1)) > 32768:
            continue
        tok = m.group(1)
        try:
            raw = base64.urlsafe_b64decode(tok + "=" * ((4 - len(tok) % 4) % 4))
            obj = json.loads(raw.decode("utf-8"))
            if isinstance(obj, dict) and obj.get("pr") == int(pr_number):
                return obj
        except (ValueError, UnicodeDecodeError):
            continue
    return None


def _compact_comment(body: str, limit: int = 360) -> str:
    lines = []
    for raw in body.splitlines():
        s = raw.strip()
        if not s or s.startswith("<!--"):
            continue
        lines.append(s)
    text = " | ".join(lines)
    return (text[: limit - 1] + "…") if len(text) > limit else text


def _fetch_failed_log_tail(repo: str, details_url: str, *, runner=_run_cmd) -> str:
    m = JOB_URL_RE.search(details_url or "")
    if not m:
        return ""
    run_id, job_id = m.group(1), m.group(2)
    try:
        proc = runner(["gh", "run", "view", run_id, "-R", repo, "--job", job_id, "--log-failed"], timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    raw = (proc.stdout or "").strip()
    if proc.returncode != 0 or not raw:
        return ""
    cleaned: list[str] = []
    for ln in raw.splitlines():
        s = TS_PREFIX_RE.sub("", ANSI_RE.sub("", ln)).strip()
        if s and not s.startswith("##["):
            cleaned.append(s)
    tail = "\n".join(cleaned[-MAX_LOG_LINES:])
    return ("…" + tail[-(MAX_LOG_CHARS - 1) :]) if len(tail) > MAX_LOG_CHARS else tail


def _collect_checks(rollup: list[dict[str, Any]]) -> tuple[list[dict[str, str]], list[str], datetime | None]:
    failed: list[dict[str, str]] = []
    pending: list[str] = []
    latest_dt: datetime | None = None
    for item in rollup:
        if not isinstance(item, dict):
            continue
        for key in ("completedAt", "startedAt"):
            dt = _parse_iso(item.get(key))
            if dt and (latest_dt is None or dt > latest_dt):
                latest_dt = dt
        typename = item.get("__typename")
        if typename == "StatusContext":
            st = str(item.get("state") or "").upper()
            name = str(item.get("context") or "status")
            if st in {"FAILURE", "ERROR"}:
                failed.append({"name": name, "workflow": "", "conclusion": st, "url": str(item.get("targetUrl") or "")})
            elif st in {"PENDING", "EXPECTED"}:
                pending.append(name)
            continue
        name = str(item.get("name") or "check")
        status = str(item.get("status") or "").upper()
        conc = str(item.get("conclusion") or "").upper()
        if status != "COMPLETED":
            pending.append(name)
        elif conc in FAIL_CONCLUSIONS:
            failed.append({
                "name": name,
                "workflow": str(item.get("workflowName") or ""),
                "conclusion": conc,
                "url": str(item.get("detailsUrl") or ""),
            })
    return failed, pending, latest_dt


def _latest_autopilot_markers(comments: list[dict[str, Any]], pr_number: int) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    for cm in comments:
        body = str(cm.get("body") or "")
        m = PAUSE_MARKER_RE.search(body)
        if not m or int(m.group(1)) != int(pr_number):
            continue
        url_m = RUN_URL_RE.search(body)
        found.append({
            "sha": m.group(2).lower(),
            "status": m.group(3),
            "summary": _compact_comment(body),
            "run_url": url_m.group(0) if url_m else "",
            "created_at": str(cm.get("createdAt") or ""),
        })
    return found


def evaluate_pr(
    repo: str,
    pr_data: dict[str, Any],
    state: dict[str, Any],
    *,
    fetch_log_fn=None,
    notify_check_failures: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    pr_number = int(pr_data["number"])
    head_sha = str(pr_data.get("headRefOid") or "").strip().lower()
    pr_state = str(pr_data.get("state") or "").strip().upper()
    labels = [str(l.get("name") or "").strip() for l in (pr_data.get("labels") or []) if isinstance(l, dict) and l.get("name")]
    label_set = {lbl.lower() for lbl in labels}
    comments = [c for c in (pr_data.get("comments") or []) if isinstance(c, dict)]
    failed_checks, pending_checks, latest_check_dt = _collect_checks(pr_data.get("statusCheckRollup") or [])
    card = _decode_status_card(comments, pr_number)
    card_current = card is not None and _sha_matches(str(card.get("head_sha") or ""), head_sha)
    af_round = int(card.get("autofix_round") or 0) if card else 0
    af_max = int(card.get("autofix_max") or 2) if card else 2
    base: dict[str, Any] = {
        "repo": repo,
        "pr": pr_number,
        "title": str(pr_data.get("title") or ""),
        "url": str(pr_data.get("url") or ""),
        "branch": str(pr_data.get("headRefName") or ""),
        "head_sha": head_sha[:12],
        "pr_state": pr_state,
        "labels": labels,
        "autofix": f"{af_round}/{af_max}",
    }
    new_state = dict(state)

    if pr_state == "MERGED":
        return {**base, "action": "done_merged", "cancel_schedule": True}, new_state
    if pr_state == "CLOSED":
        return {**base, "action": "done_closed", "cancel_schedule": True}, new_state

    markers = _latest_autopilot_markers(comments, pr_number)
    cur_markers = [m for m in markers if _sha_matches(m["sha"], head_sha)]
    cur_pause = [m for m in cur_markers if m["status"] not in NON_PAUSE_MARKER_STATUSES]
    all_pause = [m for m in markers if m["status"] not in NON_PAUSE_MARKER_STATUSES]
    cur_ready = [m for m in cur_markers if m["status"] == "ready-to-merge"]

    # 1. Current-head bootstrap fetch failure comment posted after checks began/ended.
    for cm in reversed(comments):
        if _author_login(cm) not in CARD_AUTHORS:
            continue
        body = str(cm.get("body") or "")
        if "PR Autopilot 前置拉取失败" not in body:
            continue
        cm_dt = _parse_iso(cm.get("createdAt"))
        if latest_check_dt is None or (cm_dt is not None and cm_dt >= latest_check_dt):
            url_m = RUN_URL_RE.search(body)
            return {
                **base,
                "action": "notify_needs_human",
                "cancel_schedule": True,
                "reason": "fetch-autopilot-kit-failed",
                "blockers": ["PR Autopilot 前置拉取 pr-autopilot-kit 失败"],
                "pause_comment": _compact_comment(body),
                "run_url": url_m.group(0) if url_m else "",
            }, new_state
        break

    # 2. Terminal pause / 2-round autofix exhaustion on current head SHA (ignore stale label after new push).
    card_hl_state = str((card or {}).get("headline_state") or "")
    card_mg = ((card or {}).get("stages") or {}).get("merge_gate") or {}
    card_af = ((card or {}).get("stages") or {}).get("autofix") or {}
    card_blockers = [str(b) for b in ((card or {}).get("blockers") or []) if str(b).strip()]
    card_mg_meta = str(card_mg.get("meta") or "").strip()
    card_paused_now = card_current and (
        card_hl_state == "fail"
        or (card_hl_state == "warn" and str(card_mg.get("state") or "") in {"warn", "fail"})
        or (
            card_hl_state not in {"run", "ok", "ready"}
            and str(card_mg.get("state") or "") != "wait"
            and af_max > 0
            and af_round >= af_max
            and str(card_af.get("state") or "") == "fail"
        )
    )
    label_needs_human_now = "needs-human" in label_set and (
        bool(cur_pause) or card_paused_now or (not all_pause and not card_current)
    )
    if cur_pause or card_paused_now or label_needs_human_now:
        latest = cur_pause[-1] if cur_pause else {}
        reason = latest.get("status") or card_mg_meta or "needs-human"
        run_url = latest.get("run_url") or str(card_mg.get("run_url") or "")
        return {
            **base,
            "action": "notify_needs_human",
            "cancel_schedule": True,
            "reason": reason,
            "headline": str((card or {}).get("headline") or ""),
            "blockers": card_blockers,
            "pause_comment": latest.get("summary", ""),
            "run_url": run_url,
            "failed_checks": failed_checks,
        }, new_state

    # 3. Ready for one-click manual merge on current head SHA.
    card_ready_now = card_current and card_hl_state == "ready"
    label_ready_now = "ready-to-merge" in label_set and not failed_checks and not pending_checks and (
        bool(cur_ready) or card_ready_now or (not markers and not card_current)
    )
    if cur_ready or card_ready_now or label_ready_now:
        latest_r = cur_ready[-1] if cur_ready else {}
        return {
            **base,
            "action": "notify_ready",
            "cancel_schedule": True,
            "headline": str((card or {}).get("headline") or "审阅与门禁已通过，等待点击合入"),
            "notes": card_blockers,
            "run_url": latest_r.get("run_url") or str(card_mg.get("run_url") or ""),
        }, new_state

    # 4. PR Check failure on current head SHA: passive by default (wait for Runner PR Autopilot
    # bounded auto-fix); opt-in `--notify-check-failures` preserves one-time-per-SHA alert.
    if failed_checks and notify_check_failures:
        seen_shas = [str(s).lower() for s in (state.get("notified_check_shas") or []) if str(s).strip()]
        if head_sha not in seen_shas:
            new_state["notified_check_shas"] = [*seen_shas[-9:], head_sha]
            primary = next((c for c in failed_checks if "pr-gate" not in c["name"].lower()), failed_checks[0])
            log_tail = fetch_log_fn(repo, primary.get("url", "")) if fetch_log_fn else ""
            return {
                **base,
                "action": "notify_pr_check_failed",
                "cancel_schedule": False,
                "failed_checks": failed_checks,
                "pending_checks": pending_checks,
                "log_source": primary.get("name", ""),
                "log_tail": log_tail,
            }, new_state

    waiting_for_autofix = bool(failed_checks)
    default_headline = "PR Check 未通过，等待 Runner PR Autopilot 自动修复" if waiting_for_autofix else ""
    out_noop: dict[str, Any] = {
        **base,
        "action": "noop",
        "cancel_schedule": False,
        "headline": str((card or {}).get("headline") or default_headline),
        "pending_checks": pending_checks,
        "failed_checks_count": len(failed_checks),
        "waiting_for_autofix": waiting_for_autofix,
    }
    if waiting_for_autofix:
        out_noop["failed_check_names"] = [c["name"] for c in failed_checks]
    return out_noop, new_state


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only single-PR watcher probe for recurring PR schedule.")
    ap.add_argument("--repo", required=True, help="GitHub repository slug (owner/repo)")
    ap.add_argument("--pr", required=True, type=int, help="Pull request number")
    ap.add_argument("--state-file", type=Path, default=None, help="Optional dedup state JSON path")
    ap.add_argument("--no-log", action="store_true", help="Skip fetching failed job log tail")
    ap.add_argument("--notify-check-failures", action="store_true", help="Opt in to legacy one-time notify_pr_check_failed alerts before PR Autopilot finishes")
    ap.add_argument("--dry-run", action="store_true", help="Do not write dedup state file")
    ap.add_argument("--reset", action="store_true", help="Clear stored dedup state before checking")
    args = ap.parse_args(argv)

    state_path = args.state_file or _default_state_path(args.repo, args.pr)
    if args.reset and state_path.exists():
        state_path.unlink(missing_ok=True)
    state = _load_state(state_path)

    try:
        proc = _run_cmd(["gh", "pr", "view", str(args.pr), "-R", args.repo, "--json", PR_FIELDS], timeout=25)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"action": "error", "cancel_schedule": False, "repo": args.repo, "pr": args.pr, "error": str(exc)}, ensure_ascii=False))
        return 0
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()[-240:]
        print(json.dumps({"action": "error", "cancel_schedule": False, "repo": args.repo, "pr": args.pr, "error": err}, ensure_ascii=False))
        return 0
    pr_data = json.loads(proc.stdout)
    log_fn = None if args.no_log else _fetch_failed_log_tail
    result, new_state = evaluate_pr(
        args.repo,
        pr_data,
        state,
        fetch_log_fn=log_fn,
        notify_check_failures=bool(args.notify_check_failures),
    )
    if not args.dry_run and new_state != state:
        _save_state(state_path, new_state)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
