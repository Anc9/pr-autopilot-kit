#!/usr/bin/env python3
"""Idempotent PR automation loop status card & GitHub Actions Mermaid summary (pure stdlib).

Runs strictly from trusted `main` across:
- `.github/workflows/pr-check.yml` (`pr-gate` job)
- `.github/workflows/pr-autopilot.yml` (`autopilot` job: start + end)
- `.github/workflows/release-sync.yml` (`release-sync` & `local-sync-cleanup` jobs)

Design & safety invariants:
- Pure Python standard library only (zero third-party deps, 32-bit offline whitelist safe).
- Upserts a single PR conversation comment authored strictly by `github-actions[bot]`
  via `secrets.GITHUB_TOKEN` (never matches comments authored by untrusted accounts,
  never posts to fork PRs, never leaks workstation paths or tokens).
- Persists compact schema-validated base64url JSON state inside an HTML comment so
  stages merge monotonically across out-of-order workflows (e.g., manual merge racing
  an in-flight `PR Autopilot` `skipped` run).
- Sanitizes all Mermaid node text, Markdown table cells, and GitHub URLs.
- With `--non-blocking`, transient GitHub API errors emit `::warning::` and exit 0 so
  observability never blocks CI gates, auto-merge, or release sync.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable, Sequence
import urllib.error
import urllib.request

SHANGHAI_TZ = timezone(timedelta(hours=8))
GITHUB_API_ROOT = "https://api.github.com"
REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
GITHUB_URL_RE = re.compile(r"^https://github\.com/[A-Za-z0-9._/-]+$")
CARD_MARKER_PREFIX = "<!-- pr-loop-card:v1:pr="
STATE_COMMENT_RE = re.compile(r"<!--\s*pr-loop-state:([A-Za-z0-9_-]+=*)\s*-->")
TRUSTED_CARD_AUTHORS: frozenset[str] = frozenset({"github-actions[bot]", "github-actions"})
VALID_STAGE_STATES: frozenset[str] = frozenset({"ok", "run", "warn", "fail", "skip", "wait"})
STAGE_KEYS: tuple[str, ...] = (
    "pr_check",
    "ai_review",
    "autofix",
    "merge_gate",
    "release_sync",
    "local_sync",
)
CANCELLED_CONCLUSIONS: frozenset[str] = frozenset({"CANCELLED", "SKIPPED", "STALE"})
MAX_STATE_DECODED_BYTES = 16384
MAX_HISTORY_ITEMS = 12
MAX_BLOCKERS = 2
MAX_COMMENT_PAGES = 10
COMMENTS_PER_PAGE = 100
DEFAULT_MAX_AUTOFIX_ROUNDS = 2
DEFAULT_REVIEW_MODEL = "gemini-4-carbon-medium"
SCHEMA_VERSION = "pr-loop-card/1"

ApiRequester = Callable[[str, str, str, dict[str, Any] | None], tuple[int, Any, str]]


def _is_pos_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 1


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_utc(dt: datetime | None = None) -> str:
    cur = (dt or _utc_now()).astimezone(timezone.utc)
    return cur.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _fmt_cst(raw: Any, *, date_prefix: bool = True) -> str:
    dt = _parse_iso_utc(raw)
    if dt is None:
        return "—"
    cst = dt.astimezone(SHANGHAI_TZ)
    return cst.strftime("%Y-%m-%d %H:%M:%S CST" if date_prefix else "%H:%M:%S")


def _fmt_duration(seconds: int | float | None) -> str:
    if seconds is None or isinstance(seconds, bool):
        return ""
    sec = max(0, int(round(float(seconds))))
    if sec < 60:
        return f"{sec}s"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f"{mins}m{rem:02d}s"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}h{mins:02d}m"


def _elapsed_between(start_iso: Any, end_iso: Any) -> int | None:
    s = _parse_iso_utc(start_iso)
    e = _parse_iso_utc(end_iso)
    if s is None or e is None:
        return None
    diff = (e - s).total_seconds()
    if diff < 0 or diff > 86400:
        return None
    return int(round(diff))


def _clean_sha(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    return s if SHA_RE.fullmatch(s) else ""


def _short_sha(raw: Any) -> str:
    s = _clean_sha(raw)
    return s[:7] if s else ""


def _safe_github_url(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s or len(s) > 300:
        return ""
    return s if GITHUB_URL_RE.fullmatch(s) else ""


def _safe_mermaid_text(raw: Any, max_len: int = 24) -> str:
    text = str(raw or "")
    text = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", text)
    text = re.sub(r'["\'`\[\]\(\)\{\}<>;#|\\]', "", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def _scrub_local_paths(raw: Any) -> str:
    return re.sub(r"\b[A-Za-z]:[/\\][^\s,;\"')`]+", "[local-path]", str(raw or ""))


def _safe_md_cell(raw: Any, max_len: int = 180) -> str:
    text = _scrub_local_paths(raw)
    text = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = text.replace("|", "\\|").replace("<", "&lt;").replace(">", "&gt;").replace("`", "'")
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def _safe_code_token(raw: Any, max_len: int = 48) -> str:
    text = re.sub(r"[^A-Za-z0-9._/@:+-]", "", str(raw or "").strip())
    return text[:max_len]


def _run_link(run_url: str, run_id: str) -> str:
    safe_url = _safe_github_url(run_url)
    rid = re.sub(r"[^0-9]", "", str(run_id or "").strip())
    if not safe_url:
        return "—"
    label = f"Run #{rid}" if rid else "Run"
    return f"[{label}]({safe_url})"


def card_marker(pr_number: int) -> str:
    return f"{CARD_MARKER_PREFIX}{int(pr_number)} -->"


def _default_stage(
    state: str = "wait",
    badge: str = "待执行",
    detail: str = "等待上游阶段完成",
) -> dict[str, Any]:
    return {
        "state": state,
        "badge": badge,
        "detail": detail,
        "meta": "",
        "node_sub": badge,
        "run_id": "",
        "run_url": "",
        "started_at": "",
        "updated_at": "",
    }


def make_initial_state(
    pr_number: int,
    *,
    head_sha: str = "",
    max_autofix_rounds: int = DEFAULT_MAX_AUTOFIX_ROUNDS,
    review_model: str = DEFAULT_REVIEW_MODEL,
    now_iso: str = "",
) -> dict[str, Any]:
    ts = now_iso or _iso_utc()
    mr = max_autofix_rounds if _is_pos_int(max_autofix_rounds) else DEFAULT_MAX_AUTOFIX_ROUNDS
    return {
        "schema": SCHEMA_VERSION,
        "pr": int(pr_number),
        "head_sha": _clean_sha(head_sha),
        "merged": False,
        "merge_mode": "",
        "fast_track": False,
        "review_model": _safe_code_token(review_model, 48) or DEFAULT_REVIEW_MODEL,
        "autofix_round": 0,
        "autofix_max": mr,
        "headline_state": "wait",
        "headline": "等待流水线回报",
        "blockers": [],
        "updated_at": ts,
        "stages": {
            "pr_check": _default_stage("wait", "待执行", "等待 PR Check CI 完成"),
            "ai_review": _default_stage("wait", "待执行", f"等待 reviewer[bot] ({_safe_code_token(review_model, 48) or DEFAULT_REVIEW_MODEL})"),
            "autofix": {
                **_default_stage("wait", "未触发", f"有界修复上限 {mr} 轮 (ci-failed / p0-review)"),
                "meta": f"0/{mr}",
                "node_sub": f"0/{mr}",
            },
            "merge_gate": _default_stage("wait", "待评估", "等待门禁与安全护栏评估"),
            "release_sync": _default_stage("wait", "待合入", "合入 main 后自动归档发版"),
            "local_sync": _default_stage("wait", "待发版", "发版后安全快进本地 main 并清理分支"),
        },
        "history": [],
    }


def encode_state(state: dict[str, Any]) -> str:
    raw = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_STATE_DECODED_BYTES:
        trimmed = json.loads(raw.decode("utf-8"))
        trimmed["history"] = (trimmed.get("history") or [])[-4:]
        trimmed["blockers"] = [str(b)[:100] for b in (trimmed.get("blockers") or [])[:MAX_BLOCKERS]]
        raw = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_state(comment_body: str, expected_pr: int) -> dict[str, Any] | None:
    if not isinstance(comment_body, str) or card_marker(expected_pr) not in comment_body:
        return None
    m = STATE_COMMENT_RE.search(comment_body)
    if not m:
        return None
    token = m.group(1)
    if len(token) > (MAX_STATE_DECODED_BYTES * 2):
        return None
    try:
        pad = "=" * ((4 - (len(token) % 4)) % 4)
        decoded = base64.urlsafe_b64decode(token + pad)
        if len(decoded) > MAX_STATE_DECODED_BYTES:
            return None
        obj = json.loads(decoded.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(obj, dict) or obj.get("schema") != SCHEMA_VERSION:
        return None
    if obj.get("pr") != int(expected_pr):
        return None
    base = make_initial_state(
        expected_pr,
        head_sha=str(obj.get("head_sha") or ""),
        max_autofix_rounds=obj.get("autofix_max") if _is_pos_int(obj.get("autofix_max")) else DEFAULT_MAX_AUTOFIX_ROUNDS,
        review_model=str(obj.get("review_model") or DEFAULT_REVIEW_MODEL),
        now_iso=str(obj.get("updated_at") or _iso_utc()),
    )
    base["merged"] = bool(obj.get("merged", False))
    base["merge_mode"] = str(obj.get("merge_mode") or "")[:32]
    base["fast_track"] = bool(obj.get("fast_track", False))
    af_r = obj.get("autofix_round", 0)
    if isinstance(af_r, int) and not isinstance(af_r, bool) and 0 <= af_r <= 20:
        base["autofix_round"] = af_r
    hs = str(obj.get("headline_state") or "wait")
    base["headline_state"] = hs if hs in VALID_STAGE_STATES else "wait"
    base["headline"] = str(obj.get("headline") or base["headline"])[:180]
    raw_blockers = obj.get("blockers")
    if isinstance(raw_blockers, list):
        base["blockers"] = [str(b)[:200] for b in raw_blockers[:MAX_BLOCKERS] if str(b).strip()]
    raw_stages = obj.get("stages")
    if isinstance(raw_stages, dict):
        for k in STAGE_KEYS:
            item = raw_stages.get(k)
            if not isinstance(item, dict):
                continue
            st = str(item.get("state") or "wait")
            merged_stage = dict(base["stages"][k])
            merged_stage["state"] = st if st in VALID_STAGE_STATES else "wait"
            for fk, limit in (
                ("badge", 40),
                ("detail", 220),
                ("meta", 64),
                ("node_sub", 32),
                ("run_id", 24),
                ("started_at", 40),
                ("updated_at", 40),
            ):
                if fk in item and isinstance(item[fk], str):
                    merged_stage[fk] = item[fk][:limit]
            merged_stage["run_url"] = _safe_github_url(item.get("run_url"))
            base["stages"][k] = merged_stage
    raw_hist = obj.get("history")
    if isinstance(raw_hist, list):
        cleaned_hist: list[dict[str, str]] = []
        for entry in raw_hist[-MAX_HISTORY_ITEMS:]:
            if not isinstance(entry, dict):
                continue
            st = str(entry.get("state") or "wait")
            cleaned_hist.append({
                "ts": str(entry.get("ts") or "")[:40],
                "stage": str(entry.get("stage") or "")[:40],
                "state": st if st in VALID_STAGE_STATES else "wait",
                "note": str(entry.get("note") or "")[:160],
                "run_id": re.sub(r"[^0-9]", "", str(entry.get("run_id") or ""))[:24],
                "run_url": _safe_github_url(entry.get("run_url")),
            })
        base["history"] = cleaned_hist
    return base


def _append_history(
    state: dict[str, Any],
    *,
    ts: str,
    stage: str,
    status: str,
    note: str,
    run_id: str = "",
    run_url: str = "",
) -> None:
    st = status if status in VALID_STAGE_STATES else "wait"
    entry = {
        "ts": ts,
        "stage": stage[:40],
        "state": st,
        "note": _scrub_local_paths(note)[:160],
        "run_id": re.sub(r"[^0-9]", "", str(run_id or ""))[:24],
        "run_url": _safe_github_url(run_url),
    }
    hist = state.setdefault("history", [])
    # Deduplicate consecutive identical event (idempotent retries)
    if hist and hist[-1].get("stage") == entry["stage"] and hist[-1].get("state") == entry["state"] and hist[-1].get("note") == entry["note"] and hist[-1].get("run_id") == entry["run_id"]:
        hist[-1]["ts"] = ts
        return
    hist.append(entry)
    if len(hist) > MAX_HISTORY_ITEMS:
        del hist[:-MAX_HISTORY_ITEMS]


def _set_stage(
    state: dict[str, Any],
    key: str,
    *,
    status: str,
    badge: str,
    detail: str,
    node_sub: str | None = None,
    meta: str | None = None,
    run_id: str = "",
    run_url: str = "",
    started_at: str | None = None,
    updated_at: str = "",
) -> None:
    cur = state["stages"][key]
    cur["state"] = status if status in VALID_STAGE_STATES else "wait"
    cur["badge"] = _scrub_local_paths(badge)[:40]
    cur["detail"] = _scrub_local_paths(detail)[:220]
    cur["node_sub"] = _scrub_local_paths(badge if node_sub is None else node_sub)[:32]
    if meta is not None:
        cur["meta"] = _scrub_local_paths(meta)[:64]
    if run_id:
        cur["run_id"] = re.sub(r"[^0-9]", "", str(run_id))[:24]
    safe_u = _safe_github_url(run_url)
    if safe_u:
        cur["run_url"] = safe_u
    if started_at is not None:
        cur["started_at"] = started_at[:40]
    if updated_at:
        cur["updated_at"] = updated_at[:40]


def _recompute_headline(state: dict[str, Any]) -> None:
    st = state["stages"]
    ls = st["local_sync"]["state"]
    rs = st["release_sync"]["state"]
    mg = st["merge_gate"]["state"]
    af = st["autofix"]["state"]
    rv = st["ai_review"]["state"]
    pc = st["pr_check"]["state"]

    if ls == "ok" and rs in {"ok", "skip"}:
        tag_hint = f" ({st['release_sync']['node_sub']})" if st["release_sync"]["node_sub"].startswith("v") else ""
        state["headline_state"] = "ok"
        state["headline"] = f"全链路闭环完成{tag_hint}"
        return
    if ls == "warn":
        state["headline_state"] = "warn"
        state["headline"] = "已发版并同步，本地清理存在保留项/提醒"
        return
    if ls == "fail":
        state["headline_state"] = "fail"
        state["headline"] = "本地同步/清理失败（远端已合入）"
        return
    if rs == "fail":
        state["headline_state"] = "fail"
        state["headline"] = "已合入，但自动发版归档失败"
        return
    if rs == "ok":
        tag_hint = f" ({st['release_sync']['node_sub']})" if st["release_sync"]["node_sub"].startswith("v") else ""
        if ls == "skip":
            state["headline_state"] = "ok"
            state["headline"] = f"已自动发版{tag_hint}（未启用本地同步）"
        else:
            state["headline_state"] = "run"
            state["headline"] = f"已发版{tag_hint}，等待本地主仓同步"
        return
    if rs == "skip" and state.get("merged"):
        if ls == "skip":
            state["headline_state"] = "ok"
            state["headline"] = "已合入（跳过自动发版）"
        else:
            state["headline_state"] = "run"
            state["headline"] = "已合入（跳过发版），等待本地同步"
        return
    if state.get("merged") or mg == "ok":
        mode = state.get("merge_mode")
        label = "纯发版快道已自动合入" if mode == "fast-track" else ("已自动 Squash 合入" if mode == "auto" else "已合入 main")
        state["headline_state"] = "run"
        state["headline"] = f"{label}，等待自动发版归档"
        return
    if af == "run":
        state["headline_state"] = "run"
        state["headline"] = "Auto-Fix 正在评估/执行自动修复"
        return
    if rv == "run":
        state["headline_state"] = "run"
        state["headline"] = "AI 只读审阅执行中"
        return
    if mg == "warn":
        state["headline_state"] = "warn"
        state["headline"] = f"需人工介入：{st['merge_gate']['badge']}"
        return
    if mg == "fail":
        state["headline_state"] = "fail"
        state["headline"] = f"合入门禁异常：{st['merge_gate']['badge']}"
        return
    if af == "warn" and "已推送" in st["autofix"]["badge"]:
        state["headline_state"] = "run"
        state["headline"] = f"已推送第 {state['autofix_round']}/{state['autofix_max']} 轮自动修复，等待下一轮 CI"
        return
    if pc == "fail":
        state["headline_state"] = "warn"
        state["headline"] = "PR Check 未通过，等待 Autopilot 评估"
        return
    if pc == "ok":
        state["headline_state"] = "run"
        state["headline"] = "PR Check 已通过，等待 PR Autopilot 排队执行"
        return
    state["headline_state"] = "wait"
    state["headline"] = "等待流水线回报"


def apply_pr_check(
    state: dict[str, Any],
    *,
    head_sha: str,
    linux_result: str,
    win_result: str,
    duration_sec: int | None = None,
    job_notes: str = "",
    run_id: str = "",
    run_url: str = "",
    now_iso: str = "",
) -> bool:
    """Apply `PR Check` (`pr-gate`) outcome. Returns False if update should be ignored."""
    ts = now_iso or _iso_utc()
    clean_head = _clean_sha(head_sha)
    lres = (linux_result or "unknown").strip().lower()
    has_win = bool((win_result or "").strip())
    wres = win_result.strip().lower() if has_win else ""
    gate_ok = lres == "success" and (not has_win or wres == "success")
    statuses = {lres, wres} if has_win else {lres}
    cancelled = not gate_ok and statuses.issubset({"cancelled", "skipped", "success"})

    prev_head = state.get("head_sha") or ""
    sha_changed = bool(clean_head and prev_head and clean_head != prev_head)
    if clean_head and not state.get("merged"):
        state["head_sha"] = clean_head

    # Reset downstream review/merge stages when a newer commit finishes CI (before merge).
    if sha_changed and not state.get("merged"):
        state["fast_track"] = False
        state["blockers"] = []
        rm = state.get("review_model") or DEFAULT_REVIEW_MODEL
        _set_stage(
            state,
            "ai_review",
            status="wait",
            badge="待复审",
            detail=f"新提交 {_short_sha(clean_head)} 等待 reviewer[bot] ({rm})",
            node_sub="待复审",
            meta="",
            started_at="",
            updated_at=ts,
        )
        _set_stage(
            state,
            "merge_gate",
            status="wait",
            badge="待评估",
            detail="等待新提交审阅与门禁评估",
            node_sub="待评估",
            meta="",
            updated_at=ts,
        )

    dur_txt = _fmt_duration(duration_sec)
    parts = (
        [f"linux-verify: {lres}", f"windows-smoke: {wres}"]
        if has_win
        else [f"verify: {lres}"]
    )
    parts.append(f"pr-gate: {'success' if gate_ok else 'failure'}")
    if job_notes:
        parts.append(job_notes)
    detail = " · ".join(parts)

    if gate_ok:
        st, badge = "ok", "通过"
        node_sub = dur_txt or "通过"
        if not state.get("merged") and state["stages"]["ai_review"]["state"] == "wait":
            state["stages"]["ai_review"]["detail"] = "排队等待 self-hosted runner 执行 PR Autopilot"
    elif cancelled:
        st, badge = "skip", "已取消"
        node_sub = "已取消"
    else:
        st, badge = "fail", "未通过"
        node_sub = "失败"

    _set_stage(
        state,
        "pr_check",
        status=st,
        badge=badge,
        detail=detail,
        node_sub=node_sub,
        meta=dur_txt or "—",
        run_id=run_id,
        run_url=run_url,
        updated_at=ts,
    )
    sha_tag = f" ({_short_sha(clean_head)})" if clean_head else ""
    _append_history(
        state,
        ts=ts,
        stage="PR Check",
        status=st,
        note=(
            f"{badge}{sha_tag} · linux={lres}, win={wres}"
            if has_win
            else f"{badge}{sha_tag} · verify={lres}"
        ) + (f" ({dur_txt})" if dur_txt else ""),
        run_id=run_id,
        run_url=run_url,
    )
    state["updated_at"] = ts
    _recompute_headline(state)
    return True


def apply_autopilot_start(
    state: dict[str, Any],
    *,
    head_sha: str = "",
    pr_check_conclusion: str = "",
    review_model: str = "",
    run_id: str = "",
    run_url: str = "",
    now_iso: str = "",
) -> bool:
    """Mark `PR Autopilot` running right before invoking `pr_auto_review.py`."""
    if state.get("merged"):
        return False
    conc = (pr_check_conclusion or "").strip().upper()
    if conc in CANCELLED_CONCLUSIONS:
        return False

    ts = now_iso or _iso_utc()
    clean_head = _clean_sha(head_sha)
    if clean_head:
        state["head_sha"] = clean_head
    if review_model:
        state["review_model"] = _safe_code_token(review_model, 48) or state["review_model"]

    rm = state["review_model"]
    if conc and conc != "SUCCESS":
        _set_stage(
            state,
            "pr_check",
            status="fail",
            badge="未通过",
            detail=state["stages"]["pr_check"]["detail"] if state["stages"]["pr_check"]["state"] == "fail" else f"PR Check conclusion={conc.lower()}",
            node_sub="失败",
            updated_at=ts,
        )
        _set_stage(
            state,
            "autofix",
            status="run",
            badge="评估修复中",
            detail=f"CI 失败，正在检查有界自动修复 ({state['autofix_round']}/{state['autofix_max']})",
            node_sub=f"修复中 {state['autofix_round']}/{state['autofix_max']}",
            meta=f"{state['autofix_round']}/{state['autofix_max']}",
            run_id=run_id,
            run_url=run_url,
            started_at=ts,
            updated_at=ts,
        )
        _append_history(
            state,
            ts=ts,
            stage="PR Autopilot",
            status="run",
            note=f"开始处理 ci-failed ({_short_sha(clean_head) or 'head'})",
            run_id=run_id,
            run_url=run_url,
        )
    else:
        _set_stage(
            state,
            "ai_review",
            status="run",
            badge="审阅中",
            detail=f"reviewer[bot] 运行中 ({rm})",
            node_sub="审阅中",
            meta="进行中",
            run_id=run_id,
            run_url=run_url,
            started_at=ts,
            updated_at=ts,
        )
        _append_history(
            state,
            ts=ts,
            stage="PR Autopilot",
            status="run",
            note=f"开始只读审阅与门禁评估 ({_short_sha(clean_head) or 'head'})",
            run_id=run_id,
            run_url=run_url,
        )
    state["updated_at"] = ts
    _recompute_headline(state)
    return True


def _format_blockers(raw_blockers: Any) -> list[str]:
    if not isinstance(raw_blockers, list):
        return []
    out: list[str] = []
    for item in raw_blockers:
        s = re.sub(r"[\r\n]+", " ", _scrub_local_paths(item)).strip()
        if s:
            out.append(s[:200])
        if len(out) >= MAX_BLOCKERS:
            break
    return out


def apply_autopilot_end(
    state: dict[str, Any],
    result: dict[str, Any] | None,
    *,
    exit_code: int = 0,
    live_head_sha: str = "",
    run_id: str = "",
    run_url: str = "",
    now_iso: str = "",
) -> bool:
    """Apply `scripts/pr_auto_review.py autopilot --json` output monotonically."""
    ts = now_iso or _iso_utc()
    if not isinstance(result, dict):
        if state.get("merged"):
            return False
        for active_key in ("ai_review", "autofix"):
            if state["stages"][active_key]["state"] == "run":
                _set_stage(state, active_key, status="fail", badge="执行中断", detail=f"PR Autopilot 异常退出 (exit={exit_code})", node_sub="中断", run_id=run_id, run_url=run_url, updated_at=ts)
        _set_stage(
            state,
            "merge_gate",
            status="fail",
            badge="执行异常",
            detail=f"PR Autopilot 未输出有效 JSON (exit={exit_code})",
            node_sub="异常",
            run_id=run_id,
            run_url=run_url,
            updated_at=ts,
        )
        state["blockers"] = [f"autopilot exited with code {exit_code} without JSON receipt"]
        _append_history(state, ts=ts, stage="PR Autopilot", status="fail", note=f"无 JSON 回执 (exit={exit_code})", run_id=run_id, run_url=run_url)
        state["updated_at"] = ts
        _recompute_headline(state)
        return True

    status = str(result.get("status") or "").strip().lower()
    reason = str(result.get("reason") or "").strip()
    review_action = str(result.get("review_action") or "").strip().lower()
    res_head = _clean_sha(result.get("head_sha"))
    blockers = _format_blockers(result.get("blockers"))
    rm = state.get("review_model") or DEFAULT_REVIEW_MODEL

    if status == "skipped":
        low_reason = reason.lower()
        if "superseded" in low_reason or "head sha moved" in low_reason:
            return False
        if "state is merged" in low_reason:
            state["merged"] = True
            if state["stages"]["merge_gate"]["state"] != "ok":
                state["merge_mode"] = state["merge_mode"] or "manual"
                _set_stage(
                    state,
                    "merge_gate",
                    status="ok",
                    badge="已合入",
                    detail="PR 已提前合入 (人工/外部)，Autopilot 幂等跳过",
                    node_sub="已合入",
                    run_id=run_id,
                    run_url=run_url,
                    updated_at=ts,
                )
            if state["stages"]["ai_review"]["state"] == "run":
                _set_stage(state, "ai_review", status="skip", badge="已跳过", detail="PR 已合并，跳过审阅", node_sub="已跳过", updated_at=ts)
            if state["stages"]["autofix"]["state"] == "run":
                _set_stage(state, "autofix", status="wait", badge="未触发", detail="PR 已合并，停止评估", node_sub=f"{state['autofix_round']}/{state['autofix_max']}", updated_at=ts)
            state["blockers"] = []
            _append_history(state, ts=ts, stage="PR Autopilot", status="skip", note="skipped: PR state is MERGED", run_id=run_id, run_url=run_url)
            state["updated_at"] = ts
            _recompute_headline(state)
            return True
        if state.get("merged"):
            return False
        if "draft" in low_reason:
            _set_stage(state, "ai_review", status="skip", badge="Draft 跳过", detail="Draft PR 自动跳过审阅与合入", node_sub="Draft", run_id=run_id, run_url=run_url, updated_at=ts)
            _append_history(state, ts=ts, stage="PR Autopilot", status="skip", note="skipped: Draft PR", run_id=run_id, run_url=run_url)
            state["updated_at"] = ts
            _recompute_headline(state)
            return True
        if "blocked by label" in low_reason:
            _set_stage(state, "ai_review", status="skip", badge="标签暂停", detail=reason, node_sub="标签暂停", run_id=run_id, run_url=run_url, updated_at=ts)
            if state["stages"]["autofix"]["state"] == "run":
                _set_stage(state, "autofix", status="skip", badge="标签暂停", detail=reason, node_sub="暂停", run_id=run_id, run_url=run_url, updated_at=ts)
            _set_stage(state, "merge_gate", status="warn", badge="标签暂停", detail=reason, node_sub="暂停", run_id=run_id, run_url=run_url, updated_at=ts)
            _append_history(state, ts=ts, stage="PR Autopilot", status="skip", note=reason, run_id=run_id, run_url=run_url)
            state["updated_at"] = ts
            _recompute_headline(state)
            return True
        if "conclusion=" in low_reason:
            _set_stage(state, "ai_review", status="skip", badge="已跳过", detail=reason, node_sub="已跳过", run_id=run_id, run_url=run_url, updated_at=ts)
            _append_history(state, ts=ts, stage="PR Autopilot", status="skip", note=reason, run_id=run_id, run_url=run_url)
            state["updated_at"] = ts
            _recompute_headline(state)
            return True
        return False

    # Never regress a merged PR on late non-merge result.
    if state.get("merged") and status != "merged":
        return False

    # Ignore stale run for an older head SHA once a newer head SHA is active.
    cur_head = state.get("head_sha") or ""
    clean_live = _clean_sha(live_head_sha)
    fix_sha_full = _clean_sha(result.get("fix_sha"))
    if res_head and status != "merged":
        if clean_live:
            if res_head != clean_live and not (status == "autofix-pushed" and fix_sha_full == clean_live):
                return False
        elif cur_head and res_head != cur_head:
            if state["stages"]["pr_check"].get("updated_at") or state["stages"]["ai_review"].get("started_at"):
                return False
    if res_head and status != "autofix-pushed":
        state["head_sha"] = res_head
    elif res_head and not cur_head:
        state["head_sha"] = res_head

    rev_elapsed = _elapsed_between(state["stages"]["ai_review"].get("started_at"), ts)
    rev_dur = _fmt_duration(rev_elapsed)
    af_elapsed = _elapsed_between(state["stages"]["autofix"].get("started_at"), ts)
    af_dur = _fmt_duration(af_elapsed)

    # Refresh autofix round counters when present
    r_num = result.get("round")
    r_max = result.get("max_rounds")
    if _is_pos_int(r_max):
        state["autofix_max"] = int(r_max)
    if _is_pos_int(r_num) and int(r_num) > state["autofix_round"]:
        state["autofix_round"] = int(r_num)
    round_meta = f"{state['autofix_round']}/{state['autofix_max']}"

    if status == "merged":
        state["merged"] = True
        state["blockers"] = []
        if review_action == "release-fast-track":
            state["fast_track"] = True
            state["merge_mode"] = "fast-track"
            _set_stage(
                state,
                "ai_review",
                status="skip",
                badge="快道跳过",
                detail="纯发版 PR (VERSION/CHANGELOG.md/README.md) 跳过 AI 审阅",
                node_sub="快道跳过",
                meta="fast-track",
                run_id=run_id,
                run_url=run_url,
                updated_at=ts,
            )
            mg_detail = "纯发版快道 Squash 合入 (--match-head-commit)"
            mg_sub = "快道合入"
        else:
            state["fast_track"] = False
            state["merge_mode"] = "auto"
            if review_action in {"submitted", "reused"}:
                _set_stage(
                    state,
                    "ai_review",
                    status="ok",
                    badge="APPROVED",
                    detail=f"reviewer[bot] ({rm}) · {review_action} · 0 P0",
                    node_sub=rev_dur or "APPROVED",
                    meta=rev_dur or review_action,
                    run_id=run_id,
                    run_url=run_url,
                    updated_at=ts,
                )
            elif review_action == "skipped":
                _set_stage(
                    state,
                    "ai_review",
                    status="skip",
                    badge="手动跳过",
                    detail="workflow_dispatch --skip-review（复用既有 APPROVED）",
                    node_sub="跳过",
                    meta="skip-review",
                    run_id=run_id,
                    run_url=run_url,
                    updated_at=ts,
                )
            mg_detail = "全部门禁与护栏通过，自动 Squash 合入 (--match-head-commit)"
            mg_sub = "自动合入"
        _set_stage(
            state,
            "merge_gate",
            status="ok",
            badge="已自动合入",
            detail=mg_detail,
            node_sub=mg_sub,
            meta=_short_sha(res_head) or "—",
            run_id=run_id,
            run_url=run_url,
            updated_at=ts,
        )
        if state["autofix_round"] > 0:
            _set_stage(
                state,
                "autofix",
                status="ok",
                badge=f"已收敛 {round_meta}",
                detail=f"经 {state['autofix_round']} 轮有界自动修复后通过门禁并合入",
                node_sub=f"已收敛 {round_meta}",
                meta=round_meta,
                updated_at=ts,
            )
        _append_history(state, ts=ts, stage="PR Autopilot", status="ok", note=f"merged ({review_action or 'auto'}, {_short_sha(res_head)})", run_id=run_id, run_url=run_url)

    elif status == "autofix-pushed":
        trig = str(result.get("trigger") or "unknown").strip()
        fix_sha = _short_sha(result.get("fix_sha"))
        state["blockers"] = []
        if trig == "p0-review":
            _set_stage(
                state,
                "ai_review",
                status="fail",
                badge="P0 打回",
                detail=f"reviewer[bot] 提交 CHANGES_REQUESTED，已转自动修复",
                node_sub="P0 打回",
                meta=rev_dur or "—",
                run_id=run_id,
                run_url=run_url,
                updated_at=ts,
            )
        elif trig == "ci-failed":
            _set_stage(
                state,
                "pr_check",
                status="fail",
                badge="未通过",
                detail=state["stages"]["pr_check"]["detail"] if state["stages"]["pr_check"]["state"] == "fail" else "PR Check 失败，已转自动修复",
                node_sub="失败",
                updated_at=ts,
            )
        fix_hint = f" → {fix_sha}" if fix_sha else ""
        _set_stage(
            state,
            "autofix",
            status="warn",
            badge=f"已推送 {round_meta}",
            detail=f"触发源 {trig} · agy 沙盒修复并通过本地校验{fix_hint}，等待下一轮 CI",
            node_sub=f"已推 {round_meta}",
            meta=f"{round_meta}" + (f" ({af_dur})" if af_dur else ""),
            run_id=run_id,
            run_url=run_url,
            updated_at=ts,
        )
        _set_stage(
            state,
            "merge_gate",
            status="wait",
            badge="等待重跑",
            detail=f"等待修复提交 {fix_sha or ''} 重新触发 PR Check",
            node_sub="待重跑",
            updated_at=ts,
        )
        _append_history(state, ts=ts, stage="Auto-Fix", status="warn", note=f"推送第 {round_meta} 轮 ({trig}{fix_hint})", run_id=run_id, run_url=run_url)

    elif status == "dry-run-ready":
        state["blockers"] = []
        if review_action == "release-fast-track":
            state["fast_track"] = True
            _set_stage(state, "ai_review", status="skip", badge="快道跳过", detail="纯发版 PR (dry-run)", node_sub="快道跳过", run_id=run_id, run_url=run_url, updated_at=ts)
        elif review_action in {"submitted", "reused"}:
            _set_stage(state, "ai_review", status="ok", badge="APPROVED", detail=f"reviewer[bot] ({rm}) · {review_action}", node_sub=rev_dur or "APPROVED", meta=rev_dur or review_action, run_id=run_id, run_url=run_url, updated_at=ts)
        _set_stage(state, "merge_gate", status="warn", badge="dry-run 就绪", detail="满足全部门禁与护栏（dry-run 未执行合入）", node_sub="dry-run", run_id=run_id, run_url=run_url, updated_at=ts)
        _append_history(state, ts=ts, stage="PR Autopilot", status="warn", note=f"dry-run-ready ({review_action})", run_id=run_id, run_url=run_url)

    elif status == "dry-run-autofix":
        trig = str(result.get("trigger") or "unknown").strip()
        _set_stage(state, "autofix", status="warn", badge=f"dry-run {round_meta}", detail=f"模拟触发 {trig} 自动修复（未推送）", node_sub=f"dry {round_meta}", meta=round_meta, run_id=run_id, run_url=run_url, updated_at=ts)
        _append_history(state, ts=ts, stage="Auto-Fix", status="warn", note=f"dry-run-autofix {round_meta} ({trig})", run_id=run_id, run_url=run_url)

    elif status == "needs-human":
        state["blockers"] = blockers
        has_guardrails = isinstance(result.get("guardrails"), dict)
        has_review_action = bool(review_action)
        first_blocker = blockers[0] if blockers else reason or "needs-human"

        if reason == "guardrail-blocked":
            if has_guardrails:
                # Blocked at post-review merge gate
                if review_action == "release-fast-track":
                    state["fast_track"] = True
                    _set_stage(state, "ai_review", status="skip", badge="快道跳过", detail="纯发版 PR 跳过 AI 审阅", node_sub="快道跳过", run_id=run_id, run_url=run_url, updated_at=ts)
                elif review_action in {"submitted", "reused"}:
                    _set_stage(state, "ai_review", status="ok", badge="APPROVED", detail=f"reviewer[bot] ({rm}) · {review_action} · 0 P0", node_sub=rev_dur or "APPROVED", meta=rev_dur or review_action, run_id=run_id, run_url=run_url, updated_at=ts)
            elif has_review_action:
                # Blocked inside p0-review autofix
                _set_stage(state, "ai_review", status="fail", badge="P0 打回", detail="存在 P0 阻塞项，自动修复被护栏拦截", node_sub="P0 打回", meta=rev_dur or "—", run_id=run_id, run_url=run_url, updated_at=ts)
                _set_stage(state, "autofix", status="skip", badge="护栏跳过", detail="触及受保护路径/急停标签，禁止自动修改", node_sub="护栏跳过", meta=round_meta, run_id=run_id, run_url=run_url, updated_at=ts)
            else:
                # Blocked inside ci-failed autofix
                _set_stage(state, "pr_check", status="fail", badge="未通过", detail=state["stages"]["pr_check"]["detail"] if state["stages"]["pr_check"]["state"] == "fail" else "PR Check 未通过", node_sub="失败", updated_at=ts)
                _set_stage(state, "autofix", status="skip", badge="护栏跳过", detail="触及受保护路径/急停标签，禁止自动修改", node_sub="护栏跳过", meta=round_meta, run_id=run_id, run_url=run_url, updated_at=ts)
            mg_badge = "护栏拦截"
        elif reason == "merge-blocked":
            if review_action == "release-fast-track":
                state["fast_track"] = True
                _set_stage(state, "ai_review", status="skip", badge="快道跳过", detail="纯发版 PR 跳过 AI 审阅", node_sub="快道跳过", run_id=run_id, run_url=run_url, updated_at=ts)
            elif review_action in {"submitted", "reused"}:
                _set_stage(state, "ai_review", status="ok", badge="APPROVED", detail=f"reviewer[bot] ({rm}) · {review_action}", node_sub=rev_dur or "APPROVED", meta=rev_dur or review_action, run_id=run_id, run_url=run_url, updated_at=ts)
            elif review_action == "skipped":
                _set_stage(state, "ai_review", status="skip", badge="手动跳过", detail="workflow_dispatch --skip-review", node_sub="跳过", meta="skip-review", run_id=run_id, run_url=run_url, updated_at=ts)
            mg_badge = "门禁未过"
        elif reason == "ci-failed":
            _set_stage(state, "pr_check", status="fail", badge="未通过", detail=state["stages"]["pr_check"]["detail"] if state["stages"]["pr_check"]["state"] == "fail" else first_blocker, node_sub="失败", updated_at=ts)
            if state["stages"]["autofix"]["state"] == "run":
                _set_stage(state, "autofix", status="fail", badge="修复中止", detail=first_blocker, node_sub="中止", meta=round_meta, run_id=run_id, run_url=run_url, updated_at=ts)
            mg_badge = "CI 失败停车"
        elif reason == "autofix-exhausted":
            af_max = state["autofix_max"]
            if has_review_action:
                _set_stage(state, "ai_review", status="fail", badge="P0 打回", detail=f"{af_max} 轮修复后仍有 P0 阻塞项", node_sub="P0 打回", run_id=run_id, run_url=run_url, updated_at=ts)
            else:
                _set_stage(state, "pr_check", status="fail", badge="未通过", detail=f"{af_max} 轮修复后 CI 仍未通过", node_sub="失败", updated_at=ts)
            _set_stage(state, "autofix", status="fail", badge=f"额度耗尽 {round_meta}", detail="已达最大自动修复轮次，转人工处理", node_sub=f"耗尽 {round_meta}", meta=round_meta, run_id=run_id, run_url=run_url, updated_at=ts)
            mg_badge = "修复超限"
        elif reason in {"changes-requested", "self-review-blocked"}:
            _set_stage(state, "ai_review", status="fail", badge="打回/阻断", detail=first_blocker, node_sub="打回", meta=rev_dur or "—", run_id=run_id, run_url=run_url, updated_at=ts)
            mg_badge = "审阅打回"
        else:
            if has_review_action:
                _set_stage(state, "ai_review", status="fail", badge="P0 打回", detail="存在 P0 阻塞项", node_sub="P0 打回", meta=rev_dur or "—", run_id=run_id, run_url=run_url, updated_at=ts)
            if reason == "external-golden-drift":
                _set_stage(state, "autofix", status="skip", badge="基线漂移跳过", detail=first_blocker, node_sub="漂移跳过", meta=round_meta, run_id=run_id, run_url=run_url, updated_at=ts)
            elif reason.startswith("autofix") or state["stages"]["autofix"]["state"] == "run":
                _set_stage(state, "autofix", status="fail", badge=reason or "修复中止", detail=first_blocker, node_sub="修复失败", meta=round_meta, run_id=run_id, run_url=run_url, updated_at=ts)
            mg_badge = reason or "needs-human"

        _set_stage(
            state,
            "merge_gate",
            status="warn",
            badge=mg_badge,
            detail=f"needs-human ({reason or 'paused'}) · {first_blocker}",
            node_sub="待人工",
            meta=reason or "needs-human",
            run_id=run_id,
            run_url=run_url,
            updated_at=ts,
        )
        _append_history(state, ts=ts, stage="PR Autopilot", status="warn", note=f"needs-human: {reason or 'paused'}", run_id=run_id, run_url=run_url)

    elif status == "reviewer-error":
        state["blockers"] = blockers
        msg = blockers[0] if blockers else "审阅引擎异常"
        _set_stage(state, "ai_review", status="fail", badge="审阅异常", detail=msg, node_sub="异常", meta=rev_dur or "—", run_id=run_id, run_url=run_url, updated_at=ts)
        _set_stage(state, "merge_gate", status="warn", badge="待人工", detail=f"needs-human (reviewer-error) · {msg}", node_sub="待人工", meta="reviewer-error", run_id=run_id, run_url=run_url, updated_at=ts)
        _append_history(state, ts=ts, stage="PR Autopilot", status="fail", note=f"reviewer-error ({rev_dur or 'err'})", run_id=run_id, run_url=run_url)

    elif status in {"merge-error", "error"}:
        state["blockers"] = blockers or (_format_blockers([reason]) if reason else [])
        msg = blockers[0] if blockers else (reason or status)
        _set_stage(state, "merge_gate", status="fail", badge="执行失败", detail=msg, node_sub="失败", meta=status, run_id=run_id, run_url=run_url, updated_at=ts)
        _append_history(state, ts=ts, stage="PR Autopilot", status="fail", note=f"{status}: {msg[:80]}", run_id=run_id, run_url=run_url)

    else:
        return False

    state["updated_at"] = ts
    _recompute_headline(state)
    return True


def apply_release_sync(
    state: dict[str, Any],
    pr_number: int,
    result: dict[str, Any] | None,
    *,
    remote_cleanup: dict[str, Any] | None = None,
    has_local_sync: bool = True,
    exit_code: int = 0,
    run_id: str = "",
    run_url: str = "",
    now_iso: str = "",
) -> bool:
    """Apply `auto_release_changelog.py` (+ optional remote branch cleanup) to one PR card."""
    ts = now_iso or _iso_utc()
    state["merged"] = True
    state["blockers"] = []
    if state["stages"]["merge_gate"]["state"] != "ok":
        state["merge_mode"] = state["merge_mode"] or "manual"
        _set_stage(
            state,
            "merge_gate",
            status="ok",
            badge="已合入",
            detail="已合入 main（人工或外部合入）",
            node_sub="已合入",
            updated_at=ts,
        )
    if state["stages"]["ai_review"]["state"] == "run":
        _set_stage(state, "ai_review", status="skip", badge="已跳过", detail="PR 已合入", node_sub="已跳过", updated_at=ts)

    rc_note = ""
    if isinstance(remote_cleanup, dict):
        rc_st = str(remote_cleanup.get("status") or "").strip()
        if rc_st:
            rc_note = f" · 远端分支 {rc_st}"

    if not isinstance(result, dict):
        _set_stage(
            state,
            "release_sync",
            status="fail",
            badge="发版异常",
            detail=f"auto_release_changelog 未输出有效 JSON (exit={exit_code}){rc_note}",
            node_sub="异常",
            run_id=run_id,
            run_url=run_url,
            updated_at=ts,
        )
        _append_history(state, ts=ts, stage="Release Sync", status="fail", note=f"无 JSON 回执 (exit={exit_code})", run_id=run_id, run_url=run_url)
        state["updated_at"] = ts
        _recompute_headline(state)
        return True

    rel_entry = next(
        (r for r in (result.get("releases") or []) if isinstance(r, dict) and r.get("pr") == int(pr_number)),
        None,
    )
    rej_entry = next(
        (r for r in (result.get("rejected_prs") or []) if isinstance(r, dict) and r.get("pr") == int(pr_number)),
        None,
    )
    status = str(result.get("status") or "").strip().lower()
    reason = str(result.get("reason") or "").strip()

    if rel_entry is not None:
        tag = _safe_code_token(rel_entry.get("tag") or rel_entry.get("version") or "released", 32)
        if status == "dry-run":
            _set_stage(state, "release_sync", status="warn", badge="dry-run", detail=f"计划归档 {tag}（未推送）", node_sub=f"dry {tag}", meta=tag, run_id=run_id, run_url=run_url, updated_at=ts)
            _append_history(state, ts=ts, stage="Release Sync", status="warn", note=f"dry-run {tag}", run_id=run_id, run_url=run_url)
        else:
            date_s = _safe_code_token(rel_entry.get("date") or "", 16)
            _set_stage(state, "release_sync", status="ok", badge="已发版", detail=f"{tag}" + (f" ({date_s})" if date_s else "") + rc_note, node_sub=tag, meta=tag, run_id=run_id, run_url=run_url, updated_at=ts)
            _append_history(state, ts=ts, stage="Release Sync", status="ok", note=f"released {tag}", run_id=run_id, run_url=run_url)
    elif rej_entry is not None:
        rej_msg = str(rej_entry.get("reason") or "changelog/title validation failed").strip()
        state["blockers"] = _format_blockers([f"release-sync rejected PR #{pr_number}: {rej_msg}"])
        _set_stage(state, "release_sync", status="fail", badge="校验失败", detail=f"{rej_msg}{rc_note}", node_sub="校验失败", run_id=run_id, run_url=run_url, updated_at=ts)
        _append_history(state, ts=ts, stage="Release Sync", status="fail", note=f"rejected: {rej_msg[:80]}", run_id=run_id, run_url=run_url)
    elif status == "skipped":
        _set_stage(state, "release_sync", status="skip", badge="已跳过", detail=f"{reason or 'skipped'}{rc_note}", node_sub="已跳过", meta=reason[:24], run_id=run_id, run_url=run_url, updated_at=ts)
        _append_history(state, ts=ts, stage="Release Sync", status="skip", note=reason or "skipped", run_id=run_id, run_url=run_url)
    elif status == "noop":
        _set_stage(state, "release_sync", status="ok", badge="已归档", detail=f"无需重复发版 (noop){rc_note}", node_sub="已归档", run_id=run_id, run_url=run_url, updated_at=ts)
        _append_history(state, ts=ts, stage="Release Sync", status="ok", note="noop (already archived)", run_id=run_id, run_url=run_url)
    elif status == "dry-run":
        _set_stage(state, "release_sync", status="warn", badge="dry-run", detail=f"{reason or 'dry-run completed'}", node_sub="dry-run", run_id=run_id, run_url=run_url, updated_at=ts)
        _append_history(state, ts=ts, stage="Release Sync", status="warn", note="dry-run", run_id=run_id, run_url=run_url)
    else:
        msg = reason or f"release-sync failed (exit={exit_code})"
        state["blockers"] = _format_blockers([msg])
        _set_stage(state, "release_sync", status="fail", badge="发版失败", detail=f"{msg}{rc_note}", node_sub="失败", run_id=run_id, run_url=run_url, updated_at=ts)
        _append_history(state, ts=ts, stage="Release Sync", status="fail", note=msg[:80], run_id=run_id, run_url=run_url)

    if state["stages"]["local_sync"]["state"] == "wait":
        if not has_local_sync:
            _set_stage(state, "local_sync", status="skip", badge="未启用", detail="未配置仓库变量 AUTOPILOT_LOCAL_REPO_ROOT", node_sub="未启用", updated_at=ts)
        elif state["stages"]["release_sync"]["state"] == "fail":
            _set_stage(state, "local_sync", status="skip", badge="已跳过", detail="上游 release-sync 失败", node_sub="已跳过", updated_at=ts)
        else:
            state["stages"]["local_sync"]["detail"] = "排队等待 self-hosted runner 快进本地 main"

    state["updated_at"] = ts
    _recompute_headline(state)
    return True


def apply_local_sync(
    state: dict[str, Any],
    result: dict[str, Any] | None,
    *,
    head_branch: str = "",
    exit_code: int = 0,
    run_id: str = "",
    run_url: str = "",
    now_iso: str = "",
) -> bool:
    """Apply `cleanup_merged_branches.py --local-repo ... --sync-local` JSON output."""
    ts = now_iso or _iso_utc()
    state["merged"] = True

    if not isinstance(result, dict):
        _set_stage(
            state,
            "local_sync",
            status="fail",
            badge="同步异常",
            detail=f"cleanup_merged_branches 未输出有效 JSON (exit={exit_code})",
            node_sub="异常",
            run_id=run_id,
            run_url=run_url,
            updated_at=ts,
        )
        _append_history(state, ts=ts, stage="Local Sync", status="fail", note=f"无 JSON 回执 (exit={exit_code})", run_id=run_id, run_url=run_url)
        state["updated_at"] = ts
        _recompute_headline(state)
        return True

    status = str(result.get("status") or "").strip().lower()
    if exit_code != 0 or status == "error" or result.get("ok") is False:
        reason = str(result.get("reason") or f"exit={exit_code}").strip()
        state["blockers"] = _format_blockers([f"local-sync error: {reason}"])
        _set_stage(state, "local_sync", status="fail", badge="同步失败", detail=reason, node_sub="失败", run_id=run_id, run_url=run_url, updated_at=ts)
        _append_history(state, ts=ts, stage="Local Sync", status="fail", note=reason[:80], run_id=run_id, run_url=run_url)
        state["updated_at"] = ts
        _recompute_headline(state)
        return True

    if status == "skipped":
        reason = str(result.get("reason") or "skipped").strip()
        _set_stage(state, "local_sync", status="skip", badge="已跳过", detail=reason, node_sub="已跳过", run_id=run_id, run_url=run_url, updated_at=ts)
        _append_history(state, ts=ts, stage="Local Sync", status="skip", note=reason[:80], run_id=run_id, run_url=run_url)
        state["updated_at"] = ts
        _recompute_headline(state)
        return True

    sync_info = result.get("sync_local") if isinstance(result.get("sync_local"), dict) else {}
    local_head = _short_sha(sync_info.get("local_head"))
    local_ver = _safe_code_token(sync_info.get("local_version") or "", 24)
    sync_mode = str(sync_info.get("sync_mode") or "").strip()
    sync_skipped = bool(sync_info.get("skipped", False))

    removed = [r for r in (result.get("removed") or []) if isinstance(r, dict)]
    skipped = [s for s in (result.get("skipped") or []) if isinstance(s, dict)]
    warnings = [str(w).strip() for w in (result.get("warnings") or []) if str(w).strip()]

    own_skipped = None
    br_clean = head_branch.strip()
    if br_clean:
        own_skipped = next((s for s in skipped if str(s.get("branch") or "").strip() == br_clean), None)

    parts: list[str] = []
    if local_head:
        ver_s = f" ({local_ver})" if local_ver else ""
        parts.append(f"main @ {local_head}{ver_s}")
    elif sync_mode:
        parts.append(sync_mode)
    if sync_skipped:
        parts.append(f"主仓同步跳过: {sync_info.get('message') or sync_mode or 'dirty/diverged'}")
    parts.append(f"清理 {len(removed)} / 保留 {len(skipped)}")
    if own_skipped is not None:
        own_reason = str(own_skipped.get("reason") or "retained").strip()
        parts.append(f"本PR分支保留: {own_reason}")
    elif warnings:
        parts.append(f"警告: {warnings[0]}")

    detail = " · ".join(parts)
    meta = f"删{len(removed)}/留{len(skipped)}"

    if status == "dry-run":
        st, badge, node_sub = "warn", "dry-run", "dry-run"
    elif sync_skipped or warnings or own_skipped is not None:
        st, badge = "warn", "已同步(有保留)" if not sync_skipped else "主仓跳过"
        node_sub = "有保留" if own_skipped is not None else ("主仓跳过" if sync_skipped else "有警告")
    else:
        st, badge, node_sub = "ok", "已同步", (local_head or "已快进")

    _set_stage(
        state,
        "local_sync",
        status=st,
        badge=badge,
        detail=detail,
        node_sub=node_sub,
        meta=meta,
        run_id=run_id,
        run_url=run_url,
        updated_at=ts,
    )
    _append_history(state, ts=ts, stage="Local Sync", status=st, note=f"{status}" + (f" (main@{local_head})" if local_head else "") + f" · {meta}", run_id=run_id, run_url=run_url)
    state["updated_at"] = ts
    _recompute_headline(state)
    return True


def _icon(status: str) -> str:
    return {
        "ok": "✅",
        "run": "🔄",
        "warn": "⚠️",
        "fail": "❌",
        "skip": "⏭️",
        "wait": "⏳",
    }.get(status, "⏳")


def render_mermaid(state: dict[str, Any]) -> str:
    st = state["stages"]

    def _lbl(title: str, key: str) -> str:
        s = st[key]
        sub = _safe_mermaid_text(s.get("node_sub") or s.get("badge") or "", 20)
        return f"{title}<br/>{_icon(s['state'])} {sub}"

    s1_lbl = "1. 提 PR<br/>✅ 已创建"
    s2_lbl = _lbl("2. PR Check", "pr_check")
    s3_lbl = _lbl("3. AI 审阅", "ai_review")
    s4_lbl = _lbl("4. 合入门禁", "merge_gate")
    s5_lbl = _lbl("5. 自动发版", "release_sync")
    s6_lbl = _lbl("6. 本地同步", "local_sync")
    af_lbl = _lbl("Auto-Fix", "autofix")

    lines = [
        "```mermaid",
        "flowchart LR",
        f'  S1["{s1_lbl}"] --> S2["{s2_lbl}"]',
    ]
    if state.get("fast_track"):
        lines.append(f'  S2 -. 快道 .-> S4["{s4_lbl}"]')
        lines.append(f'  S2 -. 跳过 .-> S3["{s3_lbl}"]')
    else:
        lines.append(f'  S2 --> S3["{s3_lbl}"]')
        lines.append(f'  S3 --> S4["{s4_lbl}"]')
    lines.extend([
        f'  S4 --> S5["{s5_lbl}"]',
        f'  S5 --> S6["{s6_lbl}"]',
        f'  S2 -. ci-fail .-> AF["{af_lbl}"]',
        f'  S3 -. P0 .-> AF',
        f'  AF -. push .-> S2',
        "  classDef ok fill:#1a7f37,stroke:#2da44e,color:#ffffff;",
        "  classDef run fill:#0969da,stroke:#218bff,color:#ffffff;",
        "  classDef warn fill:#9a6700,stroke:#d29922,color:#ffffff;",
        "  classDef fail fill:#cf222e,stroke:#f85149,color:#ffffff;",
        "  classDef skip fill:#57606a,stroke:#8b949e,color:#ffffff;",
        "  classDef wait fill:#24292f,stroke:#6e7781,color:#d0d7de;",
    ])
    buckets: dict[str, list[str]] = {"ok": ["S1"], "run": [], "warn": [], "fail": [], "skip": [], "wait": []}
    node_map = (
        ("S2", "pr_check"),
        ("S3", "ai_review"),
        ("S4", "merge_gate"),
        ("S5", "release_sync"),
        ("S6", "local_sync"),
        ("AF", "autofix"),
    )
    for nid, key in node_map:
        cls = st[key]["state"]
        buckets.setdefault(cls if cls in VALID_STAGE_STATES else "wait", []).append(nid)
    for cls in ("ok", "run", "warn", "fail", "skip", "wait"):
        if buckets[cls]:
            lines.append(f"  class {','.join(buckets[cls])} {cls};")
    lines.append("```")
    return "\n".join(lines)


def render_card_markdown(state: dict[str, Any], *, include_state_markers: bool = True) -> str:
    pr_num = int(state["pr"])
    sha_short = _short_sha(state.get("head_sha"))
    sha_badge = f" (`{sha_short}`)" if sha_short else ""
    hl_icon = _icon(state.get("headline_state", "wait"))
    hl_text = _safe_md_cell(state.get("headline", "等待流水线回报"), 160)
    af_txt = f"{state.get('autofix_round', 0)}/{state.get('autofix_max', DEFAULT_MAX_AUTOFIX_ROUNDS)}"
    upd_txt = _fmt_cst(state.get("updated_at"), date_prefix=True)

    lines: list[str] = []
    if include_state_markers:
        lines.append(card_marker(pr_num))
        lines.append(f"<!-- pr-loop-state:{encode_state(state)} -->")
    title_pr = f"PR #{pr_num}" if pr_num > 0 else "Manual Dispatch"
    lines.extend([
        f"### 🔁 PR Autopilot 自动化闭环状态 · {title_pr}{sha_badge}",
        "",
        f"> **当前结论**：{hl_icon} {hl_text} · **Auto-Fix**：`{af_txt}` · **更新时间**：`{upd_txt}`",
    ])
    blockers = state.get("blockers") or []
    if blockers:
        lines.append(">")
        lines.append("> **阻断摘要**：" + "；".join(_safe_md_cell(b, 140) for b in blockers[:MAX_BLOCKERS]))
    lines.extend([
        "",
        render_mermaid(state),
        "",
        "| 阶段 | 状态 | 详情 | 耗时 / 指标 | 日志 |",
        "| --- | --- | --- | --- | --- |",
        f"| 1. 提 PR | ✅ 已创建 | {title_pr}{sha_badge} | — | — |",
    ])

    rows = (
        ("2. PR Check", "pr_check"),
        ("3. AI 审阅", "ai_review"),
        ("4. Auto-Fix", "autofix"),
        ("5. 合入门禁", "merge_gate"),
        ("6. 自动发版", "release_sync"),
        ("7. 本地同步", "local_sync"),
    )
    for label, key in rows:
        s = state["stages"][key]
        st_cell = f"{_icon(s['state'])} {_safe_md_cell(s['badge'], 36)}"
        det_cell = _safe_md_cell(s.get("detail") or "—", 160)
        meta_raw = (s.get("meta") or "").strip()
        meta_cell = f"<code>{_safe_md_cell(meta_raw, 40)}</code>" if meta_raw and meta_raw != "—" else "—"
        link_cell = _run_link(s.get("run_url", ""), s.get("run_id", ""))
        lines.append(f"| {label} | {st_cell} | {det_cell} | {meta_cell} | {link_cell} |")

    hist = state.get("history") or []
    if hist:
        lines.extend([
            "",
            "<details>",
            f"<summary>📜 闭环事件流水（最近 {len(hist)} 条）</summary>",
            "",
        ])
        for ev in hist:
            t_str = _fmt_cst(ev.get("ts"), date_prefix=False)
            lnk = _run_link(ev.get("run_url", ""), ev.get("run_id", ""))
            lnk_part = f" · {lnk}" if lnk != "—" else ""
            lines.append(
                f"- `{t_str}` · **{_safe_md_cell(ev.get('stage', ''), 32)}** · "
                f"{_icon(ev.get('state', 'wait'))} {_safe_md_cell(ev.get('note', ''), 120)}{lnk_part}"
            )
        lines.extend(["", "</details>"])

    lines.extend([
        "",
        "<sub>由受信任 <code>main</code> 基线 <code>scripts/ci/pr_status_card.py</code> 自动原地刷新"
        "（仅 <code>github-actions[bot]</code> 写入，失败不阻塞门禁）。</sub>",
        "",
    ])
    return "\n".join(lines)


def default_api_request(
    method: str,
    url: str,
    token: str,
    payload: dict[str, Any] | None = None,
) -> tuple[int, Any, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "pr-autopilot-status-card/1",
    }
    data_bytes: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
        data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else None), ""
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:300]
        except OSError:
            pass
        return exc.code, None, f"HTTP {exc.code}: {body}"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return 0, None, str(exc)


def find_trusted_card_comment(
    repo: str,
    pr_number: int,
    token: str,
    *,
    requester: ApiRequester = default_api_request,
) -> tuple[int | None, str, str]:
    """Return `(comment_id, body, err)` for the earliest `github-actions[bot]` card comment."""
    marker = card_marker(pr_number)
    for page in range(1, MAX_COMMENT_PAGES + 1):
        url = f"{GITHUB_API_ROOT}/repos/{repo}/issues/{int(pr_number)}/comments?per_page={COMMENTS_PER_PAGE}&page={page}"
        code, data, err = requester("GET", url, token, None)
        if code != 200 or not isinstance(data, list):
            return None, "", err or f"unexpected comments response (HTTP {code})"
        for item in data:
            if not isinstance(item, dict):
                continue
            login = str((item.get("user") or {}).get("login") or "").strip().lower()
            if login not in TRUSTED_CARD_AUTHORS:
                continue
            body = str(item.get("body") or "")
            if marker in body and _is_pos_int(item.get("id")):
                return int(item["id"]), body, ""
        if len(data) < COMMENTS_PER_PAGE:
            break
    return None, "", ""


def upsert_card_comment(
    repo: str,
    pr_number: int,
    token: str,
    existing_id: int | None,
    markdown_body: str,
    *,
    requester: ApiRequester = default_api_request,
) -> tuple[bool, int | None, str]:
    if existing_id is not None:
        url = f"{GITHUB_API_ROOT}/repos/{repo}/issues/comments/{int(existing_id)}"
        code, data, err = requester("PATCH", url, token, {"body": markdown_body})
        if code == 200:
            cid = int(data["id"]) if isinstance(data, dict) and _is_pos_int(data.get("id")) else existing_id
            return True, cid, ""
        if code != 404:
            return False, existing_id, err or f"PATCH failed (HTTP {code})"
    url = f"{GITHUB_API_ROOT}/repos/{repo}/issues/{int(pr_number)}/comments"
    code, data, err = requester("POST", url, token, {"body": markdown_body})
    if code in (200, 201):
        cid = int(data["id"]) if isinstance(data, dict) and _is_pos_int(data.get("id")) else None
        return True, cid, ""
    return False, None, err or f"POST failed (HTTP {code})"


def fetch_pr_meta(
    repo: str,
    pr_number: int,
    token: str,
    *,
    requester: ApiRequester = default_api_request,
) -> dict[str, Any] | None:
    url = f"{GITHUB_API_ROOT}/repos/{repo}/pulls/{int(pr_number)}"
    code, data, _ = requester("GET", url, token, None)
    return data if code == 200 and isinstance(data, dict) else None


def fetch_pr_check_timing(
    repo: str,
    run_id: str,
    token: str,
    *,
    requester: ApiRequester = default_api_request,
) -> tuple[int | None, str]:
    """Best-effort job duration readout for `PR Check` via Actions REST API."""
    rid = re.sub(r"[^0-9]", "", str(run_id or "").strip())
    if not rid or not token:
        return None, ""
    url = f"{GITHUB_API_ROOT}/repos/{repo}/actions/runs/{rid}/jobs?per_page=30"
    code, data, _ = requester("GET", url, token, None)
    if code != 200 or not isinstance(data, dict):
        return None, ""
    jobs = data.get("jobs")
    if not isinstance(jobs, list):
        return None, ""
    starts: list[datetime] = []
    ends: list[datetime] = []
    notes: list[str] = []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        name = str(job.get("name") or "")
        s = _parse_iso_utc(job.get("started_at"))
        e = _parse_iso_utc(job.get("completed_at"))
        if s is not None:
            starts.append(s)
        if e is not None:
            ends.append(e)
        if s is not None and e is not None and e >= s:
            dur = _fmt_duration((e - s).total_seconds())
            low = name.lower()
            if "linux" in low:
                notes.append(f"linux {dur}")
            elif "windows" in low:
                notes.append(f"win {dur}")
    wall = None
    if starts and ends:
        span = (max(ends) - min(starts)).total_seconds()
        if 0 <= span <= 86400:
            wall = int(round(span))
    return wall, ", ".join(notes[:2])


def _is_same_repo_pr(pr_obj: dict[str, Any] | None, repo: str) -> bool:
    if not isinstance(pr_obj, dict):
        return False
    head_repo = ((pr_obj.get("head") or {}).get("repo") or {}).get("full_name")
    return isinstance(head_repo, str) and head_repo.strip().lower() == repo.strip().lower()


def _load_json_file(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace").strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        pass
    # Fallback: parse trailing JSON object if stdout had prefix lines
    idx = raw.rfind("\n{")
    if idx != -1:
        try:
            obj = json.loads(raw[idx + 1 :])
            return obj if isinstance(obj, dict) else None
        except ValueError:
            return None
    return None


def _load_policy_defaults(policy_path: Path | None) -> tuple[str, str, int, str]:
    repo = ""
    default_branch = "main"
    max_rounds = DEFAULT_MAX_AUTOFIX_ROUNDS
    review_model = DEFAULT_REVIEW_MODEL
    data = _load_json_file(policy_path)
    if not data:
        return repo, default_branch, max_rounds, review_model
    raw_repo = str(data.get("repository") or "").strip()
    if REPO_SLUG_RE.fullmatch(raw_repo):
        repo = raw_repo
    db = str(data.get("default_branch") or "").strip()
    if db:
        default_branch = db
    rev = data.get("review") if isinstance(data.get("review"), dict) else {}
    if _is_pos_int(rev.get("max_auto_fix_rounds")):
        max_rounds = int(rev["max_auto_fix_rounds"])
    rm = _safe_code_token(rev.get("model") or "", 48)
    if rm:
        review_model = rm
    return repo, default_branch, max_rounds, review_model


def _parse_pr_list(raw: str) -> list[int]:
    out: list[int] = []
    seen: set[int] = set()
    for tok in re.split(r"[\s,]+", (raw or "").strip()):
        if re.fullmatch(r"[1-9][0-9]*", tok):
            num = int(tok)
            if num not in seen:
                seen.add(num)
                out.append(num)
    return out


def _resolve_workflow_run_pr(event_data: dict[str, Any] | None, default_branch: str) -> tuple[int | None, str, str]:
    if not isinstance(event_data, dict):
        return None, "", ""
    wr = event_data.get("workflow_run")
    if not isinstance(wr, dict):
        return None, "", ""
    head_sha = _clean_sha(wr.get("head_sha"))
    conc = str(wr.get("conclusion") or "").strip()
    prs = wr.get("pull_requests")
    if isinstance(prs, list):
        for item in prs:
            if not isinstance(item, dict):
                continue
            num = item.get("number")
            base_ref = str(((item.get("base") or {}).get("ref")) or "").strip()
            if _is_pos_int(num) and (not base_ref or base_ref == default_branch):
                return int(num), head_sha, conc
    return None, head_sha, conc


def _append_step_summary(markdown: str, summary_path: str | None = None) -> None:
    target = (summary_path if summary_path is not None else os.environ.get("GITHUB_STEP_SUMMARY", "")).strip()
    if not target:
        return
    try:
        with open(target, "a", encoding="utf-8", newline="\n") as fh:
            fh.write("\n---\n\n" + markdown)
    except OSError:
        pass


def _update_single_pr_card(
    *,
    repo: str,
    pr_number: int,
    token: str,
    max_rounds: int,
    review_model: str,
    initial_head_sha: str,
    mutator: Callable[[dict[str, Any]], bool],
    write_comment: bool,
    requester: ApiRequester = default_api_request,
    now_iso: str = "",
) -> tuple[dict[str, Any], bool, str]:
    existing_id: int | None = None
    state: dict[str, Any] | None = None
    warn = ""
    if write_comment and token and pr_number > 0:
        cid, body, err = find_trusted_card_comment(repo, pr_number, token, requester=requester)
        if err:
            warn = f"read comments failed for PR #{pr_number}: {err}"
        elif cid is not None:
            existing_id = cid
            state = decode_state(body, pr_number)
    if state is None:
        state = make_initial_state(
            pr_number,
            head_sha=initial_head_sha,
            max_autofix_rounds=max_rounds,
            review_model=review_model,
            now_iso=now_iso,
        )
    else:
        state["autofix_max"] = max_rounds
        state["review_model"] = _safe_code_token(review_model, 48) or state["review_model"]

    changed = mutator(state)
    if not changed:
        return state, False, warn

    if write_comment and token and pr_number > 0 and not warn:
        md = render_card_markdown(state, include_state_markers=True)
        ok, _cid, err = upsert_card_comment(repo, pr_number, token, existing_id, md, requester=requester)
        if not ok:
            warn = f"upsert card failed for PR #{pr_number}: {err}"
            return state, False, warn
        return state, True, ""
    return state, False, warn


def execute_update(
    *,
    stage: str,
    repo: str,
    default_branch: str,
    max_rounds: int,
    review_model: str,
    token: str,
    pr_number: int | None = None,
    prs_raw: str = "",
    head_sha: str = "",
    head_branch: str = "",
    linux_result: str = "",
    win_result: str = "",
    has_local_sync: bool = True,
    exit_code: int = 0,
    run_id: str = "",
    run_url: str = "",
    event_data: dict[str, Any] | None = None,
    result_data: dict[str, Any] | None = None,
    remote_cleanup_data: dict[str, Any] | None = None,
    write_summary: bool = True,
    summary_path: str | None = None,
    requester: ApiRequester = default_api_request,
    now_iso: str = "",
) -> tuple[int, dict[str, Any]]:
    if not REPO_SLUG_RE.fullmatch(repo):
        return 1, {"ok": False, "stage": stage, "reason": f"invalid repo slug: {repo!r}"}

    ts = now_iso or _iso_utc()
    warnings: list[str] = []
    updated_prs: list[int] = []
    summary_states: list[dict[str, Any]] = []

    if stage == "pr-check":
        pr_obj = (event_data or {}).get("pull_request") if isinstance(event_data, dict) else None
        ev_pr = pr_obj.get("number") if isinstance(pr_obj, dict) and _is_pos_int(pr_obj.get("number")) else None
        target_pr = pr_number or ev_pr
        sha = _clean_sha(head_sha) or _clean_sha(((pr_obj or {}).get("head") or {}).get("sha") if isinstance(pr_obj, dict) else "")
        can_comment = bool(target_pr and token and (pr_obj is None or _is_same_repo_pr(pr_obj, repo)))
        if target_pr and token and pr_obj is None:
            meta = fetch_pr_meta(repo, target_pr, token, requester=requester)
            can_comment = _is_same_repo_pr(meta, repo)
        dur_sec, job_notes = fetch_pr_check_timing(repo, run_id, token, requester=requester)

        state, commented, warn = _update_single_pr_card(
            repo=repo,
            pr_number=target_pr or 0,
            token=token,
            max_rounds=max_rounds,
            review_model=review_model,
            initial_head_sha=sha,
            mutator=lambda s: apply_pr_check(
                s,
                head_sha=sha,
                linux_result=linux_result,
                win_result=win_result,
                duration_sec=dur_sec,
                job_notes=job_notes,
                run_id=run_id,
                run_url=run_url,
                now_iso=ts,
            ),
            write_comment=can_comment,
            requester=requester,
            now_iso=ts,
        )
        if warn:
            warnings.append(warn)
        if commented and target_pr:
            updated_prs.append(target_pr)
        summary_states.append(state)

    elif stage == "autopilot-start":
        wr_pr, wr_sha, wr_conc = _resolve_workflow_run_pr(event_data, default_branch)
        target_pr = pr_number or wr_pr
        sha = _clean_sha(head_sha) or wr_sha
        if not target_pr or not token:
            return 0, {"ok": True, "stage": stage, "updated_prs": [], "skipped": "no target PR or token"}
        if wr_conc.upper() in CANCELLED_CONCLUSIONS:
            return 0, {"ok": True, "stage": stage, "updated_prs": [], "skipped": f"conclusion={wr_conc}"}
        meta = fetch_pr_meta(repo, target_pr, token, requester=requester)
        if not meta or not _is_same_repo_pr(meta, repo):
            return 0, {"ok": True, "stage": stage, "updated_prs": [], "skipped": "fork or unavailable PR"}
        if str(meta.get("state") or "").lower() != "open" or bool(meta.get("draft")):
            return 0, {"ok": True, "stage": stage, "updated_prs": [], "skipped": "closed or draft PR"}
        base_ref = str(((meta.get("base") or {}).get("ref")) or "").strip()
        if base_ref and base_ref != default_branch:
            return 0, {"ok": True, "stage": stage, "updated_prs": [], "skipped": f"base={base_ref}"}
        live_head = _clean_sha((meta.get("head") or {}).get("sha"))
        if sha and live_head and sha != live_head:
            return 0, {"ok": True, "stage": stage, "updated_prs": [], "skipped": "superseded head SHA"}
        use_sha = live_head or sha
        _state, commented, warn = _update_single_pr_card(
            repo=repo,
            pr_number=target_pr,
            token=token,
            max_rounds=max_rounds,
            review_model=review_model,
            initial_head_sha=use_sha,
            mutator=lambda s: apply_autopilot_start(
                s,
                head_sha=use_sha,
                pr_check_conclusion=wr_conc,
                review_model=review_model,
                run_id=run_id,
                run_url=run_url,
                now_iso=ts,
            ),
            write_comment=True,
            requester=requester,
            now_iso=ts,
        )
        if warn:
            warnings.append(warn)
        if commented:
            updated_prs.append(target_pr)
        # Never append a stale "running" card to GITHUB_STEP_SUMMARY (autopilot-end writes the final card)
        write_summary = False

    elif stage == "autopilot-end":
        wr_pr, wr_sha, _wr_conc = _resolve_workflow_run_pr(event_data, default_branch)
        res_pr = result_data.get("pr") if isinstance(result_data, dict) and _is_pos_int(result_data.get("pr")) else None
        target_pr = res_pr or pr_number or wr_pr
        sha = _clean_sha((result_data or {}).get("head_sha") if isinstance(result_data, dict) else "") or _clean_sha(head_sha) or wr_sha
        is_fork = isinstance(result_data, dict) and result_data.get("reason") == "fork-pr"
        can_comment = bool(target_pr and token and not is_fork)
        live_head = ""
        if can_comment and target_pr:
            meta = fetch_pr_meta(repo, target_pr, token, requester=requester)
            if meta is None:
                wr = (event_data or {}).get("workflow_run") if isinstance(event_data, dict) else None
                hr = ((wr.get("head_repository") or {}).get("full_name")) if isinstance(wr, dict) else ""
                can_comment = isinstance(hr, str) and hr.strip().lower() == repo.strip().lower()
            else:
                can_comment = _is_same_repo_pr(meta, repo)
                live_head = _clean_sha((meta.get("head") or {}).get("sha"))
                res_st = str((result_data or {}).get("status") or "").strip().lower() if isinstance(result_data, dict) else ""
                fix_sha = _clean_sha((result_data or {}).get("fix_sha")) if isinstance(result_data, dict) else ""
                if (
                    can_comment
                    and live_head
                    and sha
                    and sha != live_head
                    and not (res_st == "autofix-pushed" and fix_sha == live_head)
                    and res_st not in {"merged", "skipped"}
                ):
                    can_comment = False
        if not target_pr:
            return 0, {"ok": True, "stage": stage, "updated_prs": [], "skipped": "no target PR"}

        state, commented, warn = _update_single_pr_card(
            repo=repo,
            pr_number=target_pr,
            token=token,
            max_rounds=max_rounds,
            review_model=review_model,
            initial_head_sha=sha,
            mutator=lambda s: apply_autopilot_end(
                s,
                result_data,
                exit_code=exit_code,
                live_head_sha=live_head,
                run_id=run_id,
                run_url=run_url,
                now_iso=ts,
            ),
            write_comment=can_comment,
            requester=requester,
            now_iso=ts,
        )
        if warn:
            warnings.append(warn)
        if commented:
            updated_prs.append(target_pr)
        summary_states.append(state)

    elif stage == "release-sync":
        pr_obj = (event_data or {}).get("pull_request") if isinstance(event_data, dict) else None
        ev_pr = pr_obj.get("number") if isinstance(pr_obj, dict) and _is_pos_int(pr_obj.get("number")) else None
        ev_is_same = _is_same_repo_pr(pr_obj, repo) if isinstance(pr_obj, dict) else True
        targets: list[int] = []
        if ev_pr and ev_is_same:
            targets.append(int(ev_pr))
        if pr_number and pr_number not in targets:
            targets.append(int(pr_number))
        if isinstance(result_data, dict):
            for key in ("releases", "rejected_prs"):
                for entry in (result_data.get(key) or []):
                    if isinstance(entry, dict) and _is_pos_int(entry.get("pr")):
                        num = int(entry["pr"])
                        if num not in targets:
                            targets.append(num)
            if _is_pos_int(result_data.get("pr")) and int(result_data["pr"]) not in targets:
                targets.append(int(result_data["pr"]))
        for num in _parse_pr_list(prs_raw):
            if num not in targets:
                targets.append(num)

        for num in targets[:20]:
            rc_for_pr = remote_cleanup_data if (ev_pr and num == int(ev_pr)) else None
            can_comment = bool(token)
            if can_comment and not (ev_pr and num == int(ev_pr) and isinstance(pr_obj, dict) and ev_is_same):
                meta = fetch_pr_meta(repo, num, token, requester=requester)
                can_comment = _is_same_repo_pr(meta, repo) if meta is not None else False
            ev_sha = _clean_sha(((pr_obj or {}).get("head") or {}).get("sha")) if (ev_pr and num == int(ev_pr) and isinstance(pr_obj, dict)) else ""
            state, commented, warn = _update_single_pr_card(
                repo=repo,
                pr_number=num,
                token=token,
                max_rounds=max_rounds,
                review_model=review_model,
                initial_head_sha=ev_sha,
                mutator=lambda s, _n=num, _rc=rc_for_pr: apply_release_sync(
                    s,
                    _n,
                    result_data,
                    remote_cleanup=_rc,
                    has_local_sync=has_local_sync,
                    exit_code=exit_code,
                    run_id=run_id,
                    run_url=run_url,
                    now_iso=ts,
                ),
                write_comment=can_comment,
                requester=requester,
                now_iso=ts,
            )
            if warn:
                warnings.append(warn)
            if commented:
                updated_prs.append(num)
            if len(summary_states) < 3:
                summary_states.append(state)

    elif stage == "local-sync":
        pr_obj = (event_data or {}).get("pull_request") if isinstance(event_data, dict) else None
        ev_pr = pr_obj.get("number") if isinstance(pr_obj, dict) and _is_pos_int(pr_obj.get("number")) else None
        ev_branch = str(((pr_obj or {}).get("head") or {}).get("ref") or "").strip() if isinstance(pr_obj, dict) else ""
        ev_is_same = _is_same_repo_pr(pr_obj, repo) if isinstance(pr_obj, dict) else True
        targets = []
        if ev_pr and ev_is_same:
            targets.append(int(ev_pr))
        if pr_number and pr_number not in targets:
            targets.append(int(pr_number))
        for num in _parse_pr_list(prs_raw):
            if num not in targets:
                targets.append(num)

        for num in targets[:20]:
            br = head_branch or (ev_branch if ev_pr and num == int(ev_pr) else "")
            can_comment = bool(token)
            if can_comment and not (ev_pr and num == int(ev_pr) and isinstance(pr_obj, dict) and ev_is_same):
                meta = fetch_pr_meta(repo, num, token, requester=requester)
                if meta is not None:
                    can_comment = _is_same_repo_pr(meta, repo)
                    if not br:
                        br = str((meta.get("head") or {}).get("ref") or "").strip()
                else:
                    can_comment = False
            state, commented, warn = _update_single_pr_card(
                repo=repo,
                pr_number=num,
                token=token,
                max_rounds=max_rounds,
                review_model=review_model,
                initial_head_sha="",
                mutator=lambda s, _br=br: apply_local_sync(
                    s,
                    result_data,
                    head_branch=_br,
                    exit_code=exit_code,
                    run_id=run_id,
                    run_url=run_url,
                    now_iso=ts,
                ),
                write_comment=can_comment,
                requester=requester,
                now_iso=ts,
            )
            if warn:
                warnings.append(warn)
            if commented:
                updated_prs.append(num)
            if len(summary_states) < 3:
                summary_states.append(state)

    else:
        return 1, {"ok": False, "stage": stage, "reason": f"unsupported stage: {stage!r}"}

    if write_summary and summary_states:
        for st_obj in summary_states:
            _append_step_summary(render_card_markdown(st_obj, include_state_markers=False), summary_path=summary_path)

    return (0 if not warnings else 1), {
        "ok": not warnings,
        "stage": stage,
        "updated_prs": updated_prs,
        "warnings": warnings,
    }


def _build_default_run_url(repo: str, run_id: str) -> str:
    rid = re.sub(r"[^0-9]", "", str(run_id or "").strip())
    if repo and rid and REPO_SLUG_RE.fullmatch(repo):
        return f"https://github.com/{repo}/actions/runs/{rid}"
    return ""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Update idempotent PR automation loop Mermaid status card")
    sub = p.add_subparsers(dest="command", required=True)

    u = sub.add_parser("update", help="Update a PR status card comment and GITHUB_STEP_SUMMARY")
    u.add_argument(
        "--stage",
        required=True,
        choices=("pr-check", "autopilot-start", "autopilot-end", "release-sync", "local-sync"),
    )
    u.add_argument("--policy", type=Path, default=Path(".autopilot/policy.json"))
    u.add_argument("--repo", default="")
    u.add_argument("--pr", type=int, default=None)
    u.add_argument("--prs", default="", help="Optional comma-separated PR numbers (workflow_dispatch)")
    u.add_argument("--head-sha", default="")
    u.add_argument("--head-branch", default="")
    u.add_argument("--event-path", type=Path, default=None)
    u.add_argument("--result-file", type=Path, default=None)
    u.add_argument("--remote-cleanup-file", type=Path, default=None)
    u.add_argument("--linux-result", default="")
    u.add_argument("--win-result", default="")
    u.add_argument("--has-local-sync", default="true", help="true/false whether AUTOPILOT_LOCAL_REPO_ROOT is enabled")
    u.add_argument("--exit-code", type=int, default=0)
    u.add_argument("--run-id", default="")
    u.add_argument("--run-url", default="")
    u.add_argument("--no-summary", action="store_true")
    u.add_argument("--non-blocking", action="store_true", help="Exit 0 with ::warning:: on API failures")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    pol_repo, default_branch, max_rounds, review_model = _load_policy_defaults(args.policy)
    repo = (args.repo or os.environ.get("GITHUB_REPOSITORY", "") or pol_repo).strip()
    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    run_id = (args.run_id or os.environ.get("GITHUB_RUN_ID", "")).strip()
    run_url = (args.run_url or _build_default_run_url(repo, run_id)).strip()
    has_local = str(args.has_local_sync or "").strip().lower() not in {"0", "false", "no", ""}

    event_path = args.event_path
    if event_path is None:
        env_ep = os.environ.get("GITHUB_EVENT_PATH", "").strip()
        if env_ep:
            event_path = Path(env_ep)

    rc, info = execute_update(
        stage=args.stage,
        repo=repo,
        default_branch=default_branch,
        max_rounds=max_rounds,
        review_model=review_model,
        token=token,
        pr_number=args.pr,
        prs_raw=args.prs,
        head_sha=args.head_sha,
        head_branch=args.head_branch,
        linux_result=args.linux_result,
        win_result=args.win_result,
        has_local_sync=has_local,
        exit_code=int(args.exit_code),
        run_id=run_id,
        run_url=run_url,
        event_data=_load_json_file(event_path),
        result_data=_load_json_file(args.result_file),
        remote_cleanup_data=_load_json_file(args.remote_cleanup_file),
        write_summary=not bool(args.no_summary),
    )
    for w in info.get("warnings") or []:
        clean_w = re.sub(r"[\r\n]+", " ", str(w)).strip()
        print(f"::warning::[pr_status_card] {clean_w}", file=sys.stderr, flush=True)
    print(json.dumps(info, ensure_ascii=False), flush=True)
    return 0 if args.non_blocking else rc


if __name__ == "__main__":
    raise SystemExit(main())
