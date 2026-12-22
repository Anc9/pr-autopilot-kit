#!/usr/bin/env python3
"""Idempotent PR automation loop Mermaid status card & Step Summary (pure stdlib).

Upserts one comment authored strictly by `github-actions[bot]` via `GITHUB_TOKEN`,
storing schema-validated base64url JSON state inside an HTML comment so updates across
`pr-check`, `autopilot-start`, `autopilot-end`, `release-sync`, and `local-sync` merge
monotonically without leaking local drive paths or non-GitHub URLs.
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
import urllib.parse
import urllib.request

SHANGHAI_TZ = timezone(timedelta(hours=8))
GITHUB_API_ROOT = "https://api.github.com"
REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
GITHUB_URL_RE = re.compile(r"^https://github\.com/[A-Za-z0-9._/-]+$")
CARD_MARKER_PREFIX = "<!-- pr-loop-card:v1:pr="
STATE_COMMENT_RE = re.compile(r"<!--\s*pr-loop-state:([A-Za-z0-9_-]+=*)\s*-->")
LOCAL_PATH_RE = re.compile(r"\b[A-Za-z]:[/\\][^\s,;\"')`]+")
TRUSTED_AUTHORS: frozenset[str] = frozenset({"github-actions[bot]", "github-actions"})
VALID_STATES: frozenset[str] = frozenset({"ok", "run", "ready", "warn", "fail", "skip", "wait"})
STAGE_KEYS: tuple[str, ...] = ("pr_check", "ai_review", "autofix", "merge_gate", "release_sync", "local_sync")
ICONS: dict[str, str] = {"ok": "✅", "run": "🔄", "ready": "✅", "warn": "⚠️", "fail": "❌", "skip": "⏭️", "wait": "⏳"}
CANCELLED_CONCLUSIONS: frozenset[str] = frozenset({"CANCELLED", "SKIPPED", "STALE"})
FAST_TRACK_COPY: dict[str, tuple[str, str]] = {
    "release-fast-track": ("纯发版快道", "纯发版 PR 跳过 AI 审阅"),
    "version-sync-fast-track": ("纯版本同步快道", "纯版本文件同步 PR 跳过 AI 审阅"),
    "doc-fast-track": ("纯说明文档快道", "纯说明文档 PR 跳过 AI 审阅"),
}


def _fast_track_label(state: dict[str, Any]) -> str:
    kind = str(state.get("fast_track_kind") or "").strip().lower()
    if kind in FAST_TRACK_COPY:
        return FAST_TRACK_COPY[kind][0]
    return "纯发版快道" if state.get("fast_track") else "快道"
MAX_STATE_BYTES = 16384
MAX_HISTORY = 12
MAX_BLOCKERS = 2
DEFAULT_MAX_ROUNDS = 2
DEFAULT_MODEL = "codex/gpt-6.3-astra"
DEFAULT_ESCALATION_LABEL = "needs-human"
DEFAULT_READY_LABEL = "ready-to-merge"
DEFAULT_IN_PROGRESS_LABEL = "autopilot-running"
DEFAULT_BLOCK_LABELS: tuple[str, ...] = ("hold", "do-not-merge", "wip")
IN_PROGRESS_LABEL_COLOR = "0969DA"
IN_PROGRESS_LABEL_DESC = "PR checks or Autopilot review/auto-fix in progress"
SCHEMA_VERSION = "pr-loop-card/1"

ApiRequester = Callable[[str, str, str, dict[str, Any] | None], tuple[int, Any, str]]


def _pos_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 1


def _iso_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    try:
        dt = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s)
    except ValueError:
        return None
    return (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).astimezone(timezone.utc)


def _fmt_dur(sec: int | float | None) -> str:
    if sec is None or isinstance(sec, bool):
        return ""
    n = max(0, int(round(float(sec))))
    if n < 60:
        return f"{n}s"
    m, r = divmod(n, 60)
    return f"{m}m{r:02d}s" if m < 60 else f"{m // 60}h{m % 60:02d}m"


def _elapsed(start_iso: Any, end_iso: Any) -> str:
    s, e = _parse_iso(start_iso), _parse_iso(end_iso)
    if s and e and 0 <= (d := (e - s).total_seconds()) <= 86400:
        return _fmt_dur(d)
    return ""


def _clean_sha(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    return s if SHA_RE.fullmatch(s) else ""


def _safe_url(raw: Any) -> str:
    s = str(raw or "").strip()
    return s if s and len(s) <= 300 and GITHUB_URL_RE.fullmatch(s) else ""


def _scrub(raw: Any) -> str:
    return LOCAL_PATH_RE.sub("[local-path]", str(raw or ""))


def _tok(raw: Any, limit: int = 48) -> str:
    return re.sub(r"[^A-Za-z0-9._/@:+-]", "", str(raw or "").strip())[:limit]


def _md(raw: Any, limit: int = 180) -> str:
    t = re.sub(r"\s+", " ", re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", _scrub(raw))).strip()
    t = t.replace("|", "\\|").replace("<", "&lt;").replace(">", "&gt;").replace("`", "'")
    return (t[: limit - 1].rstrip() + "…") if len(t) > limit else t


def _mmd(raw: Any, limit: int = 20) -> str:
    t = re.sub(r"\s+", " ", re.sub(r'["\'`\[\]\(\)\{\}<>;#|\\\r\n\t\x00-\x1f\x7f]+', "", _scrub(raw))).strip()
    return (t[: limit - 1].rstrip() + "…") if len(t) > limit else t


def _run_link(url: str, run_id: str) -> str:
    su = _safe_url(url)
    rid = re.sub(r"[^0-9]", "", str(run_id or ""))
    return f"[{'Run #' + rid if rid else 'Run'}]({su})" if su else "—"


def card_marker(pr_number: int) -> str:
    return f"{CARD_MARKER_PREFIX}{int(pr_number)} -->"


def _stage(state: str = "wait", badge: str = "待执行", detail: str = "等待上游阶段完成", meta: str = "", node_sub: str | None = None) -> dict[str, str]:
    return {"state": state, "badge": badge, "detail": detail, "meta": meta, "node_sub": badge if node_sub is None else node_sub, "run_id": "", "run_url": "", "started_at": "", "updated_at": ""}


def make_initial_state(pr_number: int, *, head_sha: str = "", max_autofix_rounds: int = DEFAULT_MAX_ROUNDS, review_model: str = DEFAULT_MODEL, now_iso: str = "") -> dict[str, Any]:
    mr = max_autofix_rounds if _pos_int(max_autofix_rounds) else DEFAULT_MAX_ROUNDS
    rm = _tok(review_model, 48) or DEFAULT_MODEL
    return {
        "schema": SCHEMA_VERSION,
        "pr": int(pr_number),
        "head_sha": _clean_sha(head_sha),
        "merged": False,
        "merge_mode": "",
        "fast_track": False,
        "fast_track_kind": "",
        "review_model": rm,
        "autofix_round": 0,
        "autofix_max": mr,
        "headline_state": "wait",
        "headline": "等待流水线回报",
        "blockers": [],
        "updated_at": now_iso or _iso_utc(),
        "stages": {
            "pr_check": _stage("wait", "待执行", "等待 PR Check CI 完成"),
            "ai_review": _stage("wait", "待执行", f"等待 reviewer[bot] ({rm})"),
            "autofix": _stage("wait", "未触发", f"有界修复上限 {mr} 轮 (ci-failed / p0-review)", meta=f"0/{mr}", node_sub=f"0/{mr}"),
            "merge_gate": _stage("wait", "待评估", "等待门禁与安全护栏评估"),
            "release_sync": _stage("wait", "待合入", "合入 main 后自动归档发版"),
            "local_sync": _stage("wait", "待发版", "发版后安全快进本地 main 并清理分支"),
        },
        "history": [],
    }


def encode_state(state: dict[str, Any]) -> str:
    raw = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_STATE_BYTES:
        trimmed = {**state, "history": (state.get("history") or [])[-4:], "blockers": [str(b)[:100] for b in (state.get("blockers") or [])[:MAX_BLOCKERS]]}
        raw = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_state(comment_body: str, expected_pr: int) -> dict[str, Any] | None:
    if not isinstance(comment_body, str) or card_marker(expected_pr) not in comment_body:
        return None
    m = STATE_COMMENT_RE.search(comment_body)
    if not m or len(m.group(1)) > MAX_STATE_BYTES * 2:
        return None
    tok = m.group(1)
    try:
        raw = base64.urlsafe_b64decode(tok + "=" * ((4 - len(tok) % 4) % 4))
        if len(raw) > MAX_STATE_BYTES:
            return None
        obj = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(obj, dict) or obj.get("schema") != SCHEMA_VERSION or obj.get("pr") != int(expected_pr):
        return None
    base = make_initial_state(expected_pr, head_sha=str(obj.get("head_sha") or ""), max_autofix_rounds=obj.get("autofix_max") or DEFAULT_MAX_ROUNDS, review_model=str(obj.get("review_model") or DEFAULT_MODEL), now_iso=str(obj.get("updated_at") or _iso_utc()))
    raw_ft_kind = str(obj.get("fast_track_kind") or "").strip().lower()
    base.update(merged=bool(obj.get("merged", False)), merge_mode=str(obj.get("merge_mode") or "")[:32], fast_track=bool(obj.get("fast_track", False)), fast_track_kind=raw_ft_kind if raw_ft_kind in FAST_TRACK_COPY else "")
    if isinstance(obj.get("autofix_round"), int) and not isinstance(obj.get("autofix_round"), bool) and 0 <= obj["autofix_round"] <= 20:
        base["autofix_round"] = obj["autofix_round"]
    hs = str(obj.get("headline_state") or "wait")
    base["headline_state"] = hs if hs in VALID_STATES else "wait"
    base["headline"] = _scrub(obj.get("headline") or base["headline"])[:180]
    if isinstance(obj.get("blockers"), list):
        base["blockers"] = [_scrub(b)[:200] for b in obj["blockers"][:MAX_BLOCKERS] if str(b).strip()]
    if isinstance(obj.get("stages"), dict):
        for k in STAGE_KEYS:
            item = obj["stages"].get(k)
            if not isinstance(item, dict):
                continue
            cur = base["stages"][k]
            cur["state"] = item.get("state") if item.get("state") in VALID_STATES else "wait"
            for fk, lim in (("badge", 40), ("detail", 220), ("meta", 64), ("node_sub", 32), ("run_id", 24), ("started_at", 40), ("updated_at", 40)):
                if isinstance(item.get(fk), str):
                    cur[fk] = _scrub(item[fk])[:lim]
            cur["run_url"] = _safe_url(item.get("run_url"))
    if isinstance(obj.get("history"), list):
        base["history"] = [
            {"ts": str(e.get("ts") or "")[:40], "stage": str(e.get("stage") or "")[:40], "state": e.get("state") if e.get("state") in VALID_STATES else "wait", "note": _scrub(e.get("note") or "")[:160], "run_id": re.sub(r"[^0-9]", "", str(e.get("run_id") or ""))[:24], "run_url": _safe_url(e.get("run_url"))}
            for e in obj["history"][-MAX_HISTORY:]
            if isinstance(e, dict)
        ]
    return base


def _set(state: dict[str, Any], key: str, st: str, badge: str, detail: str, *, sub: str | None = None, meta: str | None = None, rid: str = "", url: str = "", started: str | None = None, ts: str = "") -> None:
    cur = state["stages"][key]
    cur["state"] = st if st in VALID_STATES else "wait"
    cur["badge"] = _scrub(badge)[:40]
    cur["detail"] = _scrub(detail)[:220]
    cur["node_sub"] = _scrub(badge if sub is None else sub)[:32]
    if meta is not None:
        cur["meta"] = _scrub(meta)[:64]
    if rid:
        cur["run_id"] = re.sub(r"[^0-9]", "", str(rid))[:24]
    if su := _safe_url(url):
        cur["run_url"] = su
    if started is not None:
        cur["started_at"] = started[:40]
    if ts:
        cur["updated_at"] = ts[:40]


def _log(state: dict[str, Any], ts: str, stage: str, st: str, note: str, rid: str = "", url: str = "") -> None:
    entry = {"ts": ts, "stage": stage[:40], "state": st if st in VALID_STATES else "wait", "note": _scrub(note)[:160], "run_id": re.sub(r"[^0-9]", "", str(rid))[:24], "run_url": _safe_url(url)}
    hist = state.setdefault("history", [])
    if hist and all(hist[-1].get(k) == entry[k] for k in ("stage", "state", "note", "run_id")):
        hist[-1]["ts"] = ts
        return
    hist.append(entry)
    del hist[:-MAX_HISTORY]


def _fmt_blockers(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [re.sub(r"\s+", " ", _scrub(x)).strip()[:180] for x in raw if str(x).strip()][:MAX_BLOCKERS]


def _finish(state: dict[str, Any], ts: str) -> bool:
    st = state["stages"]
    ls, rs, mg, af, rv, pc = (st[k]["state"] for k in ("local_sync", "release_sync", "merge_gate", "autofix", "ai_review", "pr_check"))
    tag = f" ({st['release_sync']['node_sub']})" if st["release_sync"]["node_sub"].startswith("v") else ""
    ft_lbl = _fast_track_label(state)
    rules: list[tuple[bool, str, str]] = [
        (ls == "ok" and rs in {"ok", "skip"}, "ok", f"全链路闭环完成{tag}"),
        (ls == "warn", "warn", "已发版并同步，本地清理存在保留项/提醒"),
        (ls == "fail", "fail", "本地同步/清理失败（远端已合入）"),
        (rs == "fail", "fail", "已合入，但自动发版归档失败"),
        (rs == "ok" and ls == "skip", "ok", f"已自动发版{tag}（未启用本地同步）"),
        (rs == "ok", "run", f"已发版{tag}，等待本地主仓同步"),
        (rs == "skip" and bool(state.get("merged")), "ok" if ls == "skip" else "run", "已合入（跳过自动发版）" if ls == "skip" else "已合入（跳过发版），等待本地同步"),
        (bool(state.get("merged")) or mg == "ok", "run", f"{f'{ft_lbl}已自动合入' if state.get('merge_mode') == 'fast-track' else ('已自动 Squash 合入' if state.get('merge_mode') == 'auto' else '已合入 main')}，等待自动发版归档"),
        (af == "run", "run", "Auto-Fix 正在评估/执行自动修复"),
        (rv == "run", "run", "AI 只读审阅执行中"),
        (mg == "ready", "ready", f"{ft_lbl} CI 已通过，等待点击合入" if state.get("fast_track") else "审阅与门禁已通过，等待点击合入"),
        (mg == "warn", "warn", f"需人工介入：{st['merge_gate']['badge']}"),
        (mg == "fail", "fail", f"合入门禁异常：{st['merge_gate']['badge']}"),
        (af == "warn" and "已推送" in st["autofix"]["badge"], "run", f"已推送第 {state['autofix_round']}/{state['autofix_max']} 轮自动修复，等待下一轮 CI"),
        (pc == "fail", "warn", "PR Check 未通过，等待 Autopilot 评估"),
        (pc == "ok", "run", "PR Check 已通过，等待 PR Autopilot 排队执行"),
    ]
    state["headline_state"], state["headline"] = next(((hs, hl) for cond, hs, hl in rules if cond), ("wait", "等待流水线回报"))
    state["updated_at"] = ts
    return True


def _set_review_action(state: dict[str, Any], action: str, rm: str, dur: str, rid: str, url: str, ts: str, *, suffix: str = "") -> None:
    if action in FAST_TRACK_COPY:
        state["fast_track"] = True
        state["fast_track_kind"] = action
        _set(state, "ai_review", "skip", "快道跳过", FAST_TRACK_COPY[action][1], meta="fast-track" if action == "release-fast-track" else action, rid=rid, url=url, ts=ts)
    elif action in {"submitted", "reused"}:
        _set(state, "ai_review", "ok", "APPROVED", f"reviewer[bot] ({rm}) · {action}{suffix}", sub=dur or "APPROVED", meta=dur or action, rid=rid, url=url, ts=ts)
    elif action == "skipped":
        _set(state, "ai_review", "skip", "手动跳过", "workflow_dispatch --skip-review", sub="跳过", meta="skip-review", rid=rid, url=url, ts=ts)


def _reset_stale_autofix(state: dict[str, Any], sha: str, ts: str, *, force: bool = False) -> None:
    af = state["stages"]["autofix"]
    if not force and af["state"] == "warn" and "已推送" in af["badge"]:
        return
    if not force and af["state"] == "wait":
        return
    rm_cur = f"{state['autofix_round']}/{state['autofix_max']}"
    detail = f"新提交 {sha[:7]} 尚未触发自动修复 ({rm_cur})" if sha else f"当前提交尚未触发自动修复 ({rm_cur})"
    _set(state, "autofix", "wait", "未触发", detail, sub=rm_cur, meta=rm_cur, started="", ts=ts)
    af["run_id"] = ""
    af["run_url"] = ""


def _reset_for_new_head(state: dict[str, Any], sha: str, ts: str) -> None:
    state["fast_track"], state["fast_track_kind"], state["blockers"] = False, "", []
    _set(state, "ai_review", "wait", "待复审", f"新提交 {sha[:7]} 等待 reviewer[bot] ({state['review_model']})", meta="", started="", ts=ts)
    _set(state, "merge_gate", "wait", "待评估", "等待新提交审阅与门禁评估", meta="", ts=ts)
    _reset_stale_autofix(state, sha, ts)


def _settle_autofix_on_pass(state: dict[str, Any], rmeta: str, ts: str, converged_detail: str) -> None:
    if state["autofix_round"] > 0:
        _set(state, "autofix", "ok", f"已收敛 {rmeta}", converged_detail, meta=rmeta, ts=ts)
    elif state["stages"]["autofix"]["state"] != "wait":
        _reset_stale_autofix(state, state.get("head_sha") or "", ts, force=True)


def _classify_pr_check(linux_result: str, win_result: str) -> tuple[bool, bool, str, bool, str]:
    lres = (linux_result or "unknown").strip().lower()
    has_win = bool((win_result or "").strip())
    wres = win_result.strip().lower() if has_win else ""
    gate_ok = lres == "success" and (not has_win or wres == "success")
    cancelled = not gate_ok and ({lres, wres} if has_win else {lres}).issubset({"cancelled", "skipped", "success"})
    return gate_ok, cancelled, lres, has_win, wres


def apply_pr_check(state: dict[str, Any], *, head_sha: str, linux_result: str, win_result: str, duration_sec: int | None = None, job_notes: str = "", run_id: str = "", run_url: str = "", now_iso: str = "") -> bool:
    ts, sha = now_iso or _iso_utc(), _clean_sha(head_sha)
    gate_ok, cancelled, lres, has_win, wres = _classify_pr_check(linux_result, win_result)
    prev = state.get("head_sha") or ""
    if sha and not state.get("merged"):
        state["head_sha"] = sha
        if prev and prev != sha:
            _reset_for_new_head(state, sha, ts)
    dur = _fmt_dur(duration_sec)
    parts = ([f"linux-verify: {lres}", f"windows-smoke: {wres}"] if has_win else [f"verify: {lres}"]) + [f"pr-gate: {'success' if gate_ok else 'failure'}"]
    if job_notes:
        parts.append(job_notes)
    st, badge, sub = ("ok", "通过", dur or "通过") if gate_ok else (("skip", "已取消", "已取消") if cancelled else ("fail", "未通过", "失败"))
    if gate_ok and not state.get("merged") and state["stages"]["ai_review"]["state"] == "wait":
        state["stages"]["ai_review"]["detail"] = "排队等待 self-hosted runner 执行 PR Autopilot"
    _set(state, "pr_check", st, badge, " · ".join(parts), sub=sub, meta=dur or "—", rid=run_id, url=run_url, ts=ts)
    note = (f"linux={lres}, win={wres}" if has_win else f"verify={lres}") + (f" ({dur})" if dur else "")
    _log(state, ts, "PR Check", st, f"{badge}{f' ({sha[:7]})' if sha else ''} · {note}", run_id, run_url)
    return _finish(state, ts)


def apply_autopilot_start(state: dict[str, Any], *, head_sha: str = "", pr_check_conclusion: str = "", review_model: str = "", run_id: str = "", run_url: str = "", now_iso: str = "") -> bool:
    conc = (pr_check_conclusion or "").strip().upper()
    if state.get("merged") or conc in CANCELLED_CONCLUSIONS:
        return False
    ts, sha = now_iso or _iso_utc(), _clean_sha(head_sha)
    prev = state.get("head_sha") or ""
    if sha:
        state["head_sha"] = sha
        if prev and prev != sha:
            _reset_for_new_head(state, sha, ts)
    if rm := _tok(review_model, 48):
        state["review_model"] = rm
    rm_cur = f"{state['autofix_round']}/{state['autofix_max']}"
    if conc and conc != "SUCCESS":
        if state["stages"]["pr_check"]["state"] != "fail":
            _set(state, "pr_check", "fail", "未通过", f"PR Check conclusion={conc.lower()}", sub="失败", ts=ts)
        _set(state, "autofix", "run", "评估修复中", f"CI 失败，正在检查有界自动修复 ({rm_cur})", sub=f"修复中 {rm_cur}", meta=rm_cur, rid=run_id, url=run_url, started=ts, ts=ts)
        _log(state, ts, "PR Autopilot", "run", f"开始处理 ci-failed ({sha[:7] or 'head'})", run_id, run_url)
    else:
        _set(state, "ai_review", "run", "审阅中", f"reviewer[bot] 运行中 ({state['review_model']})", meta="进行中", rid=run_id, url=run_url, started=ts, ts=ts)
        _log(state, ts, "PR Autopilot", "run", f"开始只读审阅与门禁评估 ({sha[:7] or 'head'})", run_id, run_url)
    return _finish(state, ts)


def apply_autopilot_end(state: dict[str, Any], result: dict[str, Any] | None, *, exit_code: int = 0, live_head_sha: str = "", run_id: str = "", run_url: str = "", now_iso: str = "") -> bool:
    ts = now_iso or _iso_utc()
    if not isinstance(result, dict):
        if state.get("merged"):
            return False
        for k in ("ai_review", "autofix"):
            if state["stages"][k]["state"] == "run":
                _set(state, k, "fail", "执行中断", f"PR Autopilot 异常退出 (exit={exit_code})", sub="中断", rid=run_id, url=run_url, ts=ts)
        _set(state, "merge_gate", "fail", "执行异常", f"PR Autopilot 未输出有效 JSON (exit={exit_code})", sub="异常", rid=run_id, url=run_url, ts=ts)
        state["blockers"] = [f"autopilot exited with code {exit_code} without JSON receipt"]
        _log(state, ts, "PR Autopilot", "fail", f"无 JSON 回执 (exit={exit_code})", run_id, run_url)
        return _finish(state, ts)

    status = str(result.get("status") or "").strip().lower()
    reason = str(result.get("reason") or "").strip()
    action = str(result.get("review_action") or "").strip().lower()
    res_head, live_head, fix_head = _clean_sha(result.get("head_sha")), _clean_sha(live_head_sha), _clean_sha(result.get("fix_sha"))
    blockers = _fmt_blockers(result.get("blockers"))
    rm = state.get("review_model") or DEFAULT_MODEL

    if status == "skipped":
        low = reason.lower()
        if "superseded" in low or "head sha moved" in low:
            return False
        if "state is merged" in low:
            state["merged"], state["blockers"] = True, []
            if state["stages"]["merge_gate"]["state"] != "ok":
                state["merge_mode"] = state["merge_mode"] or "manual"
                _set(state, "merge_gate", "ok", "已合入", "PR 已提前合入 (人工/外部)，Autopilot 幂等跳过", rid=run_id, url=run_url, ts=ts)
            if state["stages"]["ai_review"]["state"] == "run":
                _set(state, "ai_review", "skip", "已跳过", "PR 已合并，跳过审阅", ts=ts)
            if state["stages"]["autofix"]["state"] == "run":
                _set(state, "autofix", "wait", "未触发", "PR 已合并，停止评估", sub=f"{state['autofix_round']}/{state['autofix_max']}", ts=ts)
            _log(state, ts, "PR Autopilot", "skip", "skipped: PR state is MERGED", run_id, run_url)
            return _finish(state, ts)
        if state.get("merged"):
            return False
        if "draft" in low:
            _set(state, "ai_review", "skip", "Draft 跳过", "Draft PR 自动跳过审阅与合入", sub="Draft", rid=run_id, url=run_url, ts=ts)
        elif "blocked by label" in low:
            _set(state, "ai_review", "skip", "标签暂停", reason, rid=run_id, url=run_url, ts=ts)
            if state["stages"]["autofix"]["state"] == "run":
                _set(state, "autofix", "skip", "标签暂停", reason, sub="暂停", rid=run_id, url=run_url, ts=ts)
            _set(state, "merge_gate", "warn", "标签暂停", reason, sub="暂停", rid=run_id, url=run_url, ts=ts)
        elif "conclusion=" in low:
            _set(state, "ai_review", "skip", "已跳过", reason, rid=run_id, url=run_url, ts=ts)
        else:
            return False
        _log(state, ts, "PR Autopilot", "skip", reason, run_id, run_url)
        return _finish(state, ts)

    if state.get("merged") and status != "merged":
        return False
    cur_head = state.get("head_sha") or ""
    if res_head and status != "merged":
        if live_head and res_head != live_head and not (status == "autofix-pushed" and fix_head == live_head):
            return False
        if not live_head and cur_head and res_head != cur_head and (state["stages"]["pr_check"]["updated_at"] or state["stages"]["ai_review"]["started_at"]):
            return False
    if res_head and (status != "autofix-pushed" or not cur_head):
        state["head_sha"] = res_head

    rev_dur = _elapsed(state["stages"]["ai_review"]["started_at"], ts)
    af_dur = _elapsed(state["stages"]["autofix"]["started_at"], ts)
    if _pos_int(result.get("max_rounds")):
        state["autofix_max"] = int(result["max_rounds"])
    if _pos_int(result.get("round")) and int(result["round"]) > state["autofix_round"]:
        state["autofix_round"] = int(result["round"])
    rmeta = f"{state['autofix_round']}/{state['autofix_max']}"

    if status == "merged":
        is_ft = action in FAST_TRACK_COPY
        state["merged"], state["blockers"] = True, []
        state["merge_mode"] = "fast-track" if is_ft else "auto"
        state["fast_track"] = is_ft
        state["fast_track_kind"] = action if is_ft else ""
        _set_review_action(state, action, rm, rev_dur, run_id, run_url, ts, suffix=" · 0 P0")
        ft_lbl = _fast_track_label(state)
        _set(state, "merge_gate", "ok", "已自动合入", f"{ft_lbl if is_ft else '全部门禁与护栏通过，自动'} Squash 合入 (--match-head-commit)", sub="快道合入" if is_ft else "自动合入", meta=res_head[:7] or "—", rid=run_id, url=run_url, ts=ts)
        _settle_autofix_on_pass(state, rmeta, ts, f"经 {state['autofix_round']} 轮有界自动修复后通过门禁并合入")
        _log(state, ts, "PR Autopilot", "ok", f"merged ({action or 'auto'}, {res_head[:7]})", run_id, run_url)
    elif status == "autofix-pushed":
        trig = str(result.get("trigger") or "unknown").strip()
        state["blockers"] = []
        if trig == "p0-review":
            _set(state, "ai_review", "fail", "P0 打回", "reviewer[bot] 提交 CHANGES_REQUESTED，已转自动修复", meta=rev_dur or "—", rid=run_id, url=run_url, ts=ts)
        elif trig == "ci-failed" and state["stages"]["pr_check"]["state"] != "fail":
            _set(state, "pr_check", "fail", "未通过", "PR Check 失败，已转自动修复", sub="失败", ts=ts)
        hint = f" → {fix_head[:7]}" if fix_head else ""
        af_eng = str(result.get("engine") or "agy").strip()
        af_mod = str(result.get("model") or "").strip()
        eng_lbl = f"{af_eng}/{af_mod}" if af_mod and af_mod != "default" else af_eng
        _set(state, "autofix", "warn", f"已推送 {rmeta}", f"触发源 {trig} · {eng_lbl} 沙盒修复并通过本地校验{hint}，等待下一轮 CI", sub=f"已推 {rmeta}", meta=rmeta + (f" ({af_dur})" if af_dur else ""), rid=run_id, url=run_url, ts=ts)
        _set(state, "merge_gate", "wait", "等待重跑", f"等待修复提交 {fix_head[:7]} 重新触发 PR Check", sub="待重跑", ts=ts)
        _log(state, ts, "Auto-Fix", "warn", f"推送第 {rmeta} 轮 ({trig}{hint})", run_id, run_url)
    elif status == "ready-to-merge":
        state["blockers"] = blockers
        first = blockers[0] if blockers else reason or "manual-merge-required"
        _set_review_action(state, action, rm, rev_dur, run_id, run_url, ts)
        _settle_autofix_on_pass(state, rmeta, ts, f"经 {state['autofix_round']} 轮有界自动修复后通过审阅与门禁")
        mg_detail = f"{_fast_track_label(state)} CI 与门禁已通过，直接点击合入即可 · {first}" if state.get("fast_track") else f"已通过 CI、AI 审阅与门禁，直接点击合入即可 · {first}"
        _set(state, "merge_gate", "ready", "待点合入", mg_detail, sub="待点合入", meta="ready-to-merge", rid=run_id, url=run_url, ts=ts)
        _log(state, ts, "PR Autopilot", "ready", f"ready-to-merge ({reason or 'manual-confirm'})", run_id, run_url)
    elif status == "dry-run-ready":
        state["blockers"] = []
        _set_review_action(state, action, rm, rev_dur, run_id, run_url, ts)
        _settle_autofix_on_pass(state, rmeta, ts, f"经 {state['autofix_round']} 轮有界自动修复后通过审阅与门禁")
        _set(state, "merge_gate", "warn", "dry-run 就绪", "满足全部门禁与护栏（dry-run 未执行合入）", sub="dry-run", rid=run_id, url=run_url, ts=ts)
        _log(state, ts, "PR Autopilot", "warn", f"dry-run-ready ({action})", run_id, run_url)
    elif status == "dry-run-autofix":
        trig = str(result.get("trigger") or "unknown").strip()
        _set(state, "autofix", "warn", f"dry-run {rmeta}", f"模拟触发 {trig} 自动修复（未推送）", sub=f"dry {rmeta}", meta=rmeta, rid=run_id, url=run_url, ts=ts)
        _log(state, ts, "Auto-Fix", "warn", f"dry-run-autofix {rmeta} ({trig})", run_id, run_url)
    elif status == "needs-human":
        state["blockers"] = blockers
        first = blockers[0] if blockers else reason or "needs-human"
        badge_map = {"guardrail-blocked": "护栏拦截", "merge-blocked": "门禁未过", "ci-failed": "CI 失败停车", "autofix-exhausted": "修复超限", "changes-requested": "审阅打回", "self-review-blocked": "审阅打回"}
        if reason in {"guardrail-blocked", "merge-blocked"} and (isinstance(result.get("guardrails"), dict) or reason == "merge-blocked"):
            _set_review_action(state, action, rm, rev_dur, run_id, run_url, ts)
        elif reason == "guardrail-blocked":
            if action:
                _set(state, "ai_review", "fail", "P0 打回", "存在 P0 阻塞项，自动修复被护栏拦截", meta=rev_dur or "—", rid=run_id, url=run_url, ts=ts)
            elif state["stages"]["pr_check"]["state"] != "fail":
                _set(state, "pr_check", "fail", "未通过", "PR Check 未通过", sub="失败", ts=ts)
            _set(state, "autofix", "skip", "护栏跳过", "触及受保护路径/急停标签，禁止自动修改", meta=rmeta, rid=run_id, url=run_url, ts=ts)
        elif reason == "ci-failed":
            if state["stages"]["pr_check"]["state"] != "fail":
                _set(state, "pr_check", "fail", "未通过", first, sub="失败", ts=ts)
            if state["stages"]["autofix"]["state"] == "run":
                _set(state, "autofix", "fail", "修复中止", first, sub="中止", meta=rmeta, rid=run_id, url=run_url, ts=ts)
        elif reason == "autofix-exhausted":
            af_max = state["autofix_max"]
            if action:
                _set(state, "ai_review", "fail", "P0 打回", f"{af_max} 轮修复后仍有 P0 阻塞项", rid=run_id, url=run_url, ts=ts)
            else:
                _set(state, "pr_check", "fail", "未通过", f"{af_max} 轮修复后 CI 仍未通过", sub="失败", ts=ts)
            _set(state, "autofix", "fail", f"额度耗尽 {rmeta}", "已达最大自动修复轮次，转人工处理", sub=f"耗尽 {rmeta}", meta=rmeta, rid=run_id, url=run_url, ts=ts)
        elif reason in {"changes-requested", "self-review-blocked"}:
            _set(state, "ai_review", "fail", "打回/阻断", first, sub="打回", meta=rev_dur or "—", rid=run_id, url=run_url, ts=ts)
        else:
            if action:
                _set(state, "ai_review", "fail", "P0 打回", "存在 P0 阻塞项", meta=rev_dur or "—", rid=run_id, url=run_url, ts=ts)
            if reason == "external-golden-drift":
                _set(state, "autofix", "skip", "基线漂移跳过", first, sub="漂移跳过", meta=rmeta, rid=run_id, url=run_url, ts=ts)
            elif reason.startswith("autofix") or state["stages"]["autofix"]["state"] == "run":
                _set(state, "autofix", "fail", reason or "修复中止", first, sub="修复失败", meta=rmeta, rid=run_id, url=run_url, ts=ts)
        _set(state, "merge_gate", "warn", badge_map.get(reason, reason or "needs-human"), f"needs-human ({reason or 'paused'}) · {first}", sub="待人工", meta=reason or "needs-human", rid=run_id, url=run_url, ts=ts)
        _log(state, ts, "PR Autopilot", "warn", f"needs-human: {reason or 'paused'}", run_id, run_url)
    elif status == "reviewer-error":
        state["blockers"] = blockers
        msg = blockers[0] if blockers else "审阅引擎异常"
        _set(state, "ai_review", "fail", "审阅异常", msg, sub="异常", meta=rev_dur or "—", rid=run_id, url=run_url, ts=ts)
        _set(state, "merge_gate", "warn", "待人工", f"needs-human (reviewer-error) · {msg}", meta="reviewer-error", rid=run_id, url=run_url, ts=ts)
        _log(state, ts, "PR Autopilot", "fail", f"reviewer-error ({rev_dur or 'err'})", run_id, run_url)
    elif status in {"merge-error", "error"}:
        state["blockers"] = blockers or (_fmt_blockers([reason]) if reason else [])
        msg = blockers[0] if blockers else (reason or status)
        _set(state, "merge_gate", "fail", "执行失败", msg, sub="失败", meta=status, rid=run_id, url=run_url, ts=ts)
        _log(state, ts, "PR Autopilot", "fail", f"{status}: {msg[:80]}", run_id, run_url)
    else:
        return False
    return _finish(state, ts)


def apply_release_sync(state: dict[str, Any], pr_number: int, result: dict[str, Any] | None, *, remote_cleanup: dict[str, Any] | None = None, has_local_sync: bool = True, exit_code: int = 0, run_id: str = "", run_url: str = "", now_iso: str = "") -> bool:
    ts = now_iso or _iso_utc()
    state["merged"], state["blockers"] = True, []
    if state["stages"]["merge_gate"]["state"] != "ok":
        state["merge_mode"] = state["merge_mode"] or "manual"
        _set(state, "merge_gate", "ok", "已合入", "已合入 main（人工或外部合入）", ts=ts)
    if state["stages"]["ai_review"]["state"] == "run":
        _set(state, "ai_review", "skip", "已跳过", "PR 已合入", ts=ts)
    rc_st = str((remote_cleanup or {}).get("status") or "").strip() if isinstance(remote_cleanup, dict) else ""
    rc_note = f" · 远端分支 {rc_st}" if rc_st else ""
    if not isinstance(result, dict):
        _set(state, "release_sync", "fail", "发版异常", f"auto_release_changelog 未输出有效 JSON (exit={exit_code}){rc_note}", sub="异常", rid=run_id, url=run_url, ts=ts)
        _log(state, ts, "Release Sync", "fail", f"无 JSON 回执 (exit={exit_code})", run_id, run_url)
    else:
        rel = next((r for r in (result.get("releases") or []) if isinstance(r, dict) and r.get("pr") == int(pr_number)), None)
        rej = next((r for r in (result.get("rejected_prs") or []) if isinstance(r, dict) and r.get("pr") == int(pr_number)), None)
        status, reason = str(result.get("status") or "").strip().lower(), str(result.get("reason") or "").strip()
        if rel is not None:
            raw_ver = str(rel.get("version") or "").strip()
            tag = _tok(rel.get("tag") or (f"v{raw_ver}" if raw_ver else "released"), 32)
            date_s = _tok(rel.get("date") or "", 16)
            if status == "dry-run":
                _set(state, "release_sync", "warn", "dry-run", f"计划归档 {tag}（未推送）", sub=f"dry {tag}", meta=tag, rid=run_id, url=run_url, ts=ts)
                _log(state, ts, "Release Sync", "warn", f"dry-run {tag}", run_id, run_url)
            else:
                _set(state, "release_sync", "ok", "已发版", f"{tag}{f' ({date_s})' if date_s else ''}{rc_note}", sub=tag, meta=tag, rid=run_id, url=run_url, ts=ts)
                _log(state, ts, "Release Sync", "ok", f"released {tag}", run_id, run_url)
        elif rej is not None:
            msg = str(rej.get("reason") or "changelog/title validation failed").strip()
            state["blockers"] = _fmt_blockers([f"release-sync rejected PR #{pr_number}: {msg}"])
            _set(state, "release_sync", "fail", "校验失败", f"{msg}{rc_note}", rid=run_id, url=run_url, ts=ts)
            _log(state, ts, "Release Sync", "fail", f"rejected: {msg[:80]}", run_id, run_url)
        elif status == "skipped":
            _set(state, "release_sync", "skip", "已跳过", f"{reason or 'skipped'}{rc_note}", meta=reason[:24], rid=run_id, url=run_url, ts=ts)
            _log(state, ts, "Release Sync", "skip", reason or "skipped", run_id, run_url)
        elif status == "noop":
            _set(state, "release_sync", "ok", "已归档", f"无需重复发版 (noop){rc_note}", rid=run_id, url=run_url, ts=ts)
            _log(state, ts, "Release Sync", "ok", "noop (already archived)", run_id, run_url)
        else:
            msg = reason or f"release-sync failed (exit={exit_code})"
            st_c = "warn" if status == "dry-run" else "fail"
            if st_c == "fail":
                state["blockers"] = _fmt_blockers([msg])
            _set(state, "release_sync", st_c, "dry-run" if st_c == "warn" else "发版失败", f"{msg}{rc_note}", sub="dry-run" if st_c == "warn" else "失败", rid=run_id, url=run_url, ts=ts)
            _log(state, ts, "Release Sync", st_c, msg[:80], run_id, run_url)
    if state["stages"]["local_sync"]["state"] == "wait":
        if not has_local_sync:
            _set(state, "local_sync", "skip", "未启用", "未配置仓库变量 AUTOPILOT_LOCAL_REPO_ROOT", ts=ts)
        elif state["stages"]["release_sync"]["state"] == "fail":
            _set(state, "local_sync", "skip", "已跳过", "上游 release-sync 失败", ts=ts)
    return _finish(state, ts)


def apply_local_sync(state: dict[str, Any], result: dict[str, Any] | None, *, head_branch: str = "", exit_code: int = 0, run_id: str = "", run_url: str = "", now_iso: str = "") -> bool:
    ts = now_iso or _iso_utc()
    state["merged"] = True
    if not isinstance(result, dict):
        _set(state, "local_sync", "fail", "同步异常", f"cleanup_merged_branches 未输出有效 JSON (exit={exit_code})", sub="异常", rid=run_id, url=run_url, ts=ts)
        _log(state, ts, "Local Sync", "fail", f"无 JSON 回执 (exit={exit_code})", run_id, run_url)
        return _finish(state, ts)
    status = str(result.get("status") or "").strip().lower()
    if exit_code != 0 or status == "error" or result.get("ok") is False:
        reason = str(result.get("reason") or f"exit={exit_code}").strip()
        state["blockers"] = _fmt_blockers([f"local-sync error: {reason}"])
        _set(state, "local_sync", "fail", "同步失败", reason, sub="失败", rid=run_id, url=run_url, ts=ts)
        _log(state, ts, "Local Sync", "fail", reason[:80], run_id, run_url)
        return _finish(state, ts)
    if status == "skipped":
        reason = str(result.get("reason") or "skipped").strip()
        _set(state, "local_sync", "skip", "已跳过", reason, rid=run_id, url=run_url, ts=ts)
        _log(state, ts, "Local Sync", "skip", reason[:80], run_id, run_url)
        return _finish(state, ts)
    si = result.get("sync_local") if isinstance(result.get("sync_local"), dict) else {}
    removed = [r for r in (result.get("removed") or []) if isinstance(r, dict)]
    skipped = [s for s in (result.get("skipped") or []) if isinstance(s, dict)]
    warnings = [str(w).strip() for w in (result.get("warnings") or []) if str(w).strip()]
    own_skip = next((s for s in skipped if head_branch.strip() and str(s.get("branch") or "").strip() == head_branch.strip()), None)
    sync_skip = bool(si.get("skipped", False))
    lhead, lver = _clean_sha(si.get("local_head"))[:7], _tok(si.get("local_version") or "", 24)
    parts = [f"main @ {lhead}{f' ({lver})' if lver else ''}"] if lhead else ([str(si.get("sync_mode") or "")] if si.get("sync_mode") else [])
    if sync_skip:
        parts.append(f"主仓同步跳过: {si.get('message') or 'dirty/diverged'}")
    parts.append(f"清理 {len(removed)} / 保留 {len(skipped)}")
    if own_skip:
        parts.append(f"本PR分支保留: {own_skip.get('reason') or 'retained'}")
    elif warnings:
        parts.append(f"警告: {warnings[0]}")
    if status == "dry-run":
        st, badge = "warn", "dry-run"
    elif sync_skip or warnings or own_skip:
        st, badge = "warn", "主仓跳过" if sync_skip else "已同步(有保留)"
    else:
        st, badge = "ok", "已同步"
    _set(state, "local_sync", st, badge, " · ".join(parts), meta=f"删{len(removed)}/留{len(skipped)}", rid=run_id, url=run_url, ts=ts)
    _log(state, ts, "Local Sync", st, f"{badge} ({len(removed)} 删 / {len(skipped)} 留)", run_id, run_url)
    return _finish(state, ts)


def render_mermaid(state: dict[str, Any]) -> str:
    st = state["stages"]
    lbl = lambda title, k: f"{title}<br/>{ICONS.get(st[k]['state'], '⏳')} {_mmd(st[k].get('node_sub') or st[k].get('badge') or '')}"
    lines = ["```mermaid", "flowchart LR", f'  S1["1. 提 PR<br/>✅ 已创建"] --> S2["{lbl("2. PR Check", "pr_check")}"]']
    if state.get("fast_track"):
        lines.extend([f'  S2 -. 快道 .-> S4["{lbl("4. 合入门禁", "merge_gate")}"]', f'  S2 -. 跳过 .-> S3["{lbl("3. AI 审阅", "ai_review")}"]'])
    else:
        lines.extend([f'  S2 --> S3["{lbl("3. AI 审阅", "ai_review")}"]', f'  S3 --> S4["{lbl("4. 合入门禁", "merge_gate")}"]'])
    lines.extend([f'  S4 --> S5["{lbl("5. 自动发版", "release_sync")}"]', f'  S5 --> S6["{lbl("6. 本地同步", "local_sync")}"]', f'  S2 -. ci-fail .-> AF["{lbl("Auto-Fix", "autofix")}"]', "  S3 -. P0 .-> AF", "  AF -. push .-> S2"])
    for cls, colors in (("ok", "#1a7f37,#2da44e,#ffffff"), ("run", "#0969da,#218bff,#ffffff"), ("ready", "#0f766e,#14b8a6,#ffffff"), ("warn", "#9a6700,#d29922,#ffffff"), ("fail", "#cf222e,#f85149,#ffffff"), ("skip", "#57606a,#8b949e,#ffffff"), ("wait", "#24292f,#6e7781,#d0d7de")):
        f_c, s_c, t_c = colors.split(",")
        lines.append(f"  classDef {cls} fill:{f_c},stroke:{s_c},color:{t_c};")
    buckets: dict[str, list[str]] = {"ok": ["S1"]}
    for nid, k in (("S2", "pr_check"), ("S3", "ai_review"), ("S4", "merge_gate"), ("S5", "release_sync"), ("S6", "local_sync"), ("AF", "autofix")):
        buckets.setdefault(st[k]["state"] if st[k]["state"] in VALID_STATES else "wait", []).append(nid)
    for cls in ("ok", "run", "ready", "warn", "fail", "skip", "wait"):
        if ids := buckets.get(cls):
            lines.append(f"  class {','.join(ids)} {cls};")
    return "\n".join([*lines, "```"])


def render_card_markdown(state: dict[str, Any], *, include_state_markers: bool = True) -> str:
    pr_num = int(state["pr"])
    sha_s = f" (`{state['head_sha'][:7]}`)" if state.get("head_sha") else ""
    dt = _parse_iso(state.get("updated_at"))
    upd = dt.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S CST") if dt else "—"
    title_pr = f"PR #{pr_num}" if pr_num > 0 else "Manual Dispatch"
    lines = [card_marker(pr_num), f"<!-- pr-loop-state:{encode_state(state)} -->"] if include_state_markers else []
    lines.extend([
        f"### 🔁 PR Autopilot 自动化闭环状态 · {title_pr}{sha_s}",
        "",
        f"> **当前结论**：{ICONS.get(state.get('headline_state', 'wait'), '⏳')} {_md(state.get('headline', ''), 160)} · **Auto-Fix**：`{state.get('autofix_round', 0)}/{state.get('autofix_max', DEFAULT_MAX_ROUNDS)}` · **更新时间**：`{upd}`",
    ])
    if blockers := state.get("blockers") or []:
        note_lbl = "待确认项" if state.get("headline_state") == "ready" else "阻断摘要"
        lines.extend([">", f"> **{note_lbl}**：" + "；".join(_md(b, 140) for b in blockers[:MAX_BLOCKERS])])
    lines.extend(["", render_mermaid(state), "", "| 阶段 | 状态 | 详情 | 耗时 / 指标 | 日志 |", "| --- | --- | --- | --- | --- |", f"| 1. 提 PR | ✅ 已创建 | {title_pr}{sha_s} | — | — |"])
    for label, key in (("2. PR Check", "pr_check"), ("3. AI 审阅", "ai_review"), ("4. Auto-Fix", "autofix"), ("5. 合入门禁", "merge_gate"), ("6. 自动发版", "release_sync"), ("7. 本地同步", "local_sync")):
        s = state["stages"][key]
        meta = (s.get("meta") or "").strip()
        lines.append(f"| {label} | {ICONS.get(s['state'], '⏳')} {_md(s['badge'], 36)} | {_md(s.get('detail') or '—', 160)} | {f'<code>{_md(meta, 40)}</code>' if meta and meta != '—' else '—'} | {_run_link(s.get('run_url', ''), s.get('run_id', ''))} |")
    if hist := state.get("history") or []:
        lines.extend(["", "<details>", f"<summary>📜 闭环事件流水（最近 {len(hist)} 条）</summary>", ""])
        for ev in hist:
            edt = _parse_iso(ev.get("ts"))
            t_s = edt.astimezone(SHANGHAI_TZ).strftime("%H:%M:%S") if edt else "—"
            lnk = _run_link(ev.get("run_url", ""), ev.get("run_id", ""))
            lines.append(f"- `{t_s}` · **{_md(ev.get('stage', ''), 32)}** · {ICONS.get(ev.get('state', 'wait'), '⏳')} {_md(ev.get('note', ''), 120)}{f' · {lnk}' if lnk != '—' else ''}")
        lines.extend(["", "</details>"])
    lines.extend(["", "<sub>由受信任 <code>main</code> 基线 <code>scripts/ci/pr_status_card.py</code> 自动原地刷新（仅 <code>github-actions[bot]</code> 写入，失败不阻塞门禁）。</sub>", ""])
    return "\n".join(lines)


def default_api_request(method: str, url: str, token: str, payload: dict[str, Any] | None = None) -> tuple[int, Any, str]:
    headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "pr-autopilot-status-card/1"}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else None), ""
    except urllib.error.HTTPError as exc:
        return exc.code, None, f"HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')[:240]}"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return 0, None, str(exc)


def _same_repo(pr_obj: Any, repo: str) -> bool:
    hr = ((pr_obj.get("head") or {}).get("repo") or {}).get("full_name") if isinstance(pr_obj, dict) else None
    return isinstance(hr, str) and hr.strip().lower() == repo.strip().lower()


def _fetch_pr(repo: str, pr: int, token: str, req: ApiRequester) -> dict[str, Any] | None:
    code, data, _ = req("GET", f"{GITHUB_API_ROOT}/repos/{repo}/pulls/{int(pr)}", token, None)
    return data if code == 200 and isinstance(data, dict) else None


def _resolve_status_labels(pol: dict[str, Any]) -> tuple[str, str, str, tuple[str, ...]]:
    mg = pol.get("merge_gate") if isinstance(pol.get("merge_gate"), dict) else {}
    am = mg.get("auto_merge") if isinstance(mg.get("auto_merge"), dict) else {}
    esc = str(am.get("escalation_label") or DEFAULT_ESCALATION_LABEL).strip() or DEFAULT_ESCALATION_LABEL
    ready = str(am.get("ready_to_merge_label") or DEFAULT_READY_LABEL).strip() or DEFAULT_READY_LABEL
    raw_blk = am.get("block_labels")
    blks = tuple(str(x).strip() for x in raw_blk if str(x).strip()) if isinstance(raw_blk, list) else DEFAULT_BLOCK_LABELS
    if "in_progress_label" in am:
        raw_ip = am.get("in_progress_label")
        in_prog = raw_ip.strip() if isinstance(raw_ip, str) else ""
    else:
        in_prog = DEFAULT_IN_PROGRESS_LABEL
    if in_prog and in_prog.lower() in {esc.lower(), ready.lower(), *(b.lower() for b in blks)}:
        in_prog = ""
    return esc, ready, in_prog, blks


def _pr_label_names(meta: Any) -> list[str]:
    raw = meta.get("labels") if isinstance(meta, dict) else None
    if not isinstance(raw, list):
        return []
    return [nm for it in raw if isinstance(it, dict) and (nm := str(it.get("name") or "").strip())]


def _remove_pr_label(repo: str, pr: int, existing: Sequence[str], target: str, token: str, req: ApiRequester) -> tuple[bool, bool, str]:
    matches = [lbl for lbl in existing if target and lbl.lower() == target.lower()]
    if not matches:
        return False, True, ""
    removed = False
    for actual in matches:
        enc = urllib.parse.quote(actual, safe="")
        code, _, err = req("DELETE", f"{GITHUB_API_ROOT}/repos/{repo}/issues/{int(pr)}/labels/{enc}", token, None)
        if code in (200, 204):
            removed = True
        elif code != 404:
            return removed, False, f"remove label {actual!r} failed for PR #{pr}: {err or code}"
    return removed, True, ""


def _ensure_and_add_pr_label(repo: str, pr: int, existing: Sequence[str], label: str, token: str, req: ApiRequester) -> tuple[bool, str]:
    if not label or any(lbl.lower() == label.lower() for lbl in existing):
        return False, ""
    req("POST", f"{GITHUB_API_ROOT}/repos/{repo}/labels", token, {"name": label, "color": IN_PROGRESS_LABEL_COLOR, "description": IN_PROGRESS_LABEL_DESC})
    code, _, err = req("POST", f"{GITHUB_API_ROOT}/repos/{repo}/issues/{int(pr)}/labels", token, {"labels": [label]})
    return (True, "") if code in (200, 201) else (False, f"add label {label!r} failed for PR #{pr}: {err or code}")


def _sync_running_labels(repo: str, pr: int, meta: Any, *, stale_targets: Sequence[str], in_progress_label: str, block_labels: Sequence[str], token: str, req: ApiRequester) -> tuple[bool, list[str]]:
    if not (token and pr > 0 and isinstance(meta, dict)):
        return False, []
    existing = _pr_label_names(meta)
    blk_set = {str(b).strip().lower() for b in block_labels if str(b).strip()}
    ip = str(in_progress_label or "").strip()
    if any(lbl.lower() in blk_set for lbl in existing):
        rem, _, warn = _remove_pr_label(repo, pr, existing, ip, token, req)
        return rem, ([warn] if warn else [])
    targets = [t for t in dict.fromkeys(str(x).strip() for x in stale_targets if str(x).strip()) if any(lbl.lower() == t.lower() for lbl in existing)]
    if not targets:
        return False, []
    safe_ip = "" if (not ip or ip.lower() in {*(str(x).strip().lower() for x in stale_targets if str(x).strip()), *blk_set}) else ip
    changed, all_ok, warns = False, True, []
    for target in targets:
        rem, ok, warn = _remove_pr_label(repo, pr, existing, target, token, req)
        changed = changed or rem
        if not ok:
            all_ok = False
        if warn:
            warns.append(warn)
    if all_ok and safe_ip:
        added, warn = _ensure_and_add_pr_label(repo, pr, existing, safe_ip, token, req)
        changed = changed or added
        if warn:
            warns.append(warn)
    return changed, warns


def _is_active_target_pr(meta: Any, repo: str, default_branch: str, expected_sha: str) -> bool:
    if not isinstance(meta, dict) or not _same_repo(meta, repo):
        return False
    if str(meta.get("state") or "").lower() != "open" or meta.get("draft"):
        return False
    base_ref = str(((meta.get("base") or {}).get("ref")) or "").strip()
    if base_ref and base_ref != default_branch:
        return False
    live = _clean_sha((meta.get("head") or {}).get("sha"))
    return not (expected_sha and live and expected_sha != live)


def _upsert_card(repo: str, pr: int, token: str, max_r: int, model: str, init_sha: str, mutator: Callable[[dict[str, Any]], bool], can_write: bool, req: ApiRequester, ts: str) -> tuple[dict[str, Any], bool, str]:
    cid: int | None = None
    state: dict[str, Any] | None = None
    warn = ""
    if can_write and token and pr > 0:
        marker = card_marker(pr)
        for page in range(1, 11):
            code, data, err = req("GET", f"{GITHUB_API_ROOT}/repos/{repo}/issues/{pr}/comments?per_page=100&page={page}", token, None)
            if code != 200 or not isinstance(data, list):
                warn = f"read comments failed for PR #{pr}: {err or code}"
                break
            hit = next((it for it in data if isinstance(it, dict) and str((it.get("user") or {}).get("login") or "").lower() in TRUSTED_AUTHORS and marker in str(it.get("body") or "") and _pos_int(it.get("id"))), None)
            if hit:
                cid, state = int(hit["id"]), decode_state(str(hit.get("body") or ""), pr)
                break
            if len(data) < 100:
                break
    state = make_initial_state(pr, head_sha=init_sha, max_autofix_rounds=max_r, review_model=model, now_iso=ts) if state is None else {**state, "autofix_max": max_r, "review_model": _tok(model, 48) or state["review_model"]}
    if not mutator(state) or not (can_write and token and pr > 0 and not warn):
        return state, False, warn
    body = {"body": render_card_markdown(state, include_state_markers=True)}
    if cid is not None:
        code, _, err = req("PATCH", f"{GITHUB_API_ROOT}/repos/{repo}/issues/comments/{cid}", token, body)
        if code == 200:
            return state, True, ""
        if code != 404:
            return state, False, f"upsert card failed for PR #{pr}: {err or code}"
    code, _, err = req("POST", f"{GITHUB_API_ROOT}/repos/{repo}/issues/{pr}/comments", token, body)
    return (state, True, "") if code in (200, 201) else (state, False, f"upsert card failed for PR #{pr}: {err or code}")


def _load_json(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace").strip()
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        idx = raw.rfind("\n{") if "raw" in locals() else -1
        if idx != -1:
            try:
                obj = json.loads(raw[idx + 1 :])
                return obj if isinstance(obj, dict) else None
            except ValueError:
                pass
        return None


def _wr_pr(ev: dict[str, Any] | None, default_branch: str) -> tuple[int | None, str, str]:
    wr = ev.get("workflow_run") if isinstance(ev, dict) else None
    if not isinstance(wr, dict):
        return None, "", ""
    sha, conc = _clean_sha(wr.get("head_sha")), str(wr.get("conclusion") or "").strip()
    for it in wr.get("pull_requests") or ():
        base_ref = str(((it.get("base") or {}).get("ref")) or "").strip() if isinstance(it, dict) else ""
        if isinstance(it, dict) and _pos_int(it.get("number")) and (not base_ref or base_ref == default_branch):
            return int(it["number"]), sha, conc
    return None, sha, conc


def execute_update(*, stage: str, repo: str, default_branch: str, max_rounds: int, review_model: str, token: str, escalation_label: str = DEFAULT_ESCALATION_LABEL, ready_to_merge_label: str = DEFAULT_READY_LABEL, in_progress_label: str = DEFAULT_IN_PROGRESS_LABEL, block_labels: Sequence[str] = DEFAULT_BLOCK_LABELS, sync_labels: bool = True, pr_number: int | None = None, prs_raw: str = "", head_sha: str = "", head_branch: str = "", linux_result: str = "", win_result: str = "", has_local_sync: bool = True, exit_code: int = 0, run_id: str = "", run_url: str = "", event_data: dict[str, Any] | None = None, result_data: dict[str, Any] | None = None, remote_cleanup_data: dict[str, Any] | None = None, write_summary: bool = True, summary_path: str | None = None, requester: ApiRequester = default_api_request, now_iso: str = "") -> tuple[int, dict[str, Any]]:
    if not REPO_SLUG_RE.fullmatch(repo):
        return 1, {"ok": False, "stage": stage, "reason": f"invalid repo slug: {repo!r}"}
    ts, warnings, updated, summaries = now_iso or _iso_utc(), [], [], []
    pr_obj = event_data.get("pull_request") if isinstance(event_data, dict) and isinstance(event_data.get("pull_request"), dict) else None
    ev_pr = int(pr_obj["number"]) if pr_obj and _pos_int(pr_obj.get("number")) else None
    explicit_prs = [int(t) for t in dict.fromkeys(re.split(r"[\s,]+", (prs_raw or "").strip())) if re.fullmatch(r"[1-9][0-9]*", t)]

    if stage == "pr-check-start":
        tpr = pr_number or ev_pr
        sha = _clean_sha(head_sha) or _clean_sha((pr_obj.get("head") or {}).get("sha") if pr_obj else "")
        if not sync_labels or not tpr or not token or (pr_obj and not _same_repo(pr_obj, repo)):
            return 0, {"ok": True, "stage": stage, "updated_prs": []}
        meta = _fetch_pr(repo, tpr, token, requester) or pr_obj
        if not _is_active_target_pr(meta, repo, default_branch, sha):
            return 0, {"ok": True, "stage": stage, "updated_prs": []}
        changed, lw = _sync_running_labels(repo, tpr, meta, stale_targets=(escalation_label, ready_to_merge_label), in_progress_label=in_progress_label, block_labels=block_labels, token=token, req=requester)
        warnings.extend(lw)
        if changed:
            updated.append(tpr)
        write_summary = False
    elif stage == "pr-check":
        tpr = pr_number or ev_pr
        sha = _clean_sha(head_sha) or _clean_sha((pr_obj.get("head") or {}).get("sha") if pr_obj else "")
        fetched_meta = _fetch_pr(repo, tpr, token, requester) if (tpr and token and (not pr_obj or _same_repo(pr_obj, repo))) else None
        meta = fetched_meta or pr_obj
        can = bool(tpr and token and _same_repo(meta, repo))
        prev_sha_box: list[str] = []

        def _mut_pr_check(s: dict[str, Any]) -> bool:
            prev_sha_box.append(str(s.get("head_sha") or ""))
            return apply_pr_check(s, head_sha=sha, linux_result=linux_result, win_result=win_result, run_id=run_id, run_url=run_url, now_iso=ts)

        st, ok, w = _upsert_card(repo, tpr or 0, token, max_rounds, review_model, sha, _mut_pr_check, can, requester, ts)
        if w:
            warnings.append(w)
        if ok and tpr:
            updated.append(tpr)
        if sync_labels and can and tpr and meta and not st.get("merged"):
            gate_ok, cancelled, _, _, _ = _classify_pr_check(linux_result, win_result)
            live = _clean_sha((meta.get("head") or {}).get("sha"))
            same_live = fetched_meta is not None and (not sha or live == sha)
            if _is_active_target_pr(meta, repo, default_branch, sha):
                if cancelled:
                    if same_live and in_progress_label:
                        _, _, lw_one = _remove_pr_label(repo, tpr, _pr_label_names(meta), in_progress_label, token, requester)
                        if lw_one:
                            warnings.append(lw_one)
                else:
                    prev_sha = prev_sha_box[0] if prev_sha_box else ""
                    head_changed = bool(prev_sha and sha and prev_sha != sha)
                    targets = (escalation_label, ready_to_merge_label) if head_changed else ((escalation_label,) if gate_ok else (ready_to_merge_label,))
                    _, lw = _sync_running_labels(repo, tpr, meta, stale_targets=targets, in_progress_label=in_progress_label, block_labels=block_labels, token=token, req=requester)
                    warnings.extend(lw)
            elif same_live and in_progress_label and meta.get("draft"):
                _, _, lw_one = _remove_pr_label(repo, tpr, _pr_label_names(meta), in_progress_label, token, requester)
                if lw_one:
                    warnings.append(lw_one)
        summaries.append(st)
    elif stage == "autopilot-start":
        wrp, wrs, wrc = _wr_pr(event_data, default_branch)
        tpr, sha = pr_number or wrp, _clean_sha(head_sha) or wrs
        if not tpr or not token or wrc.upper() in CANCELLED_CONCLUSIONS:
            return 0, {"ok": True, "stage": stage, "updated_prs": []}
        meta = _fetch_pr(repo, tpr, token, requester)
        if not _is_active_target_pr(meta, repo, default_branch, sha):
            return 0, {"ok": True, "stage": stage, "updated_prs": []}
        live = _clean_sha((meta.get("head") or {}).get("sha")) if meta else ""
        if sync_labels:
            _, lw = _sync_running_labels(repo, tpr, meta, stale_targets=(escalation_label, ready_to_merge_label), in_progress_label=in_progress_label, block_labels=block_labels, token=token, req=requester)
            warnings.extend(lw)
        _, ok, w = _upsert_card(repo, tpr, token, max_rounds, review_model, live or sha, lambda s: apply_autopilot_start(s, head_sha=live or sha, pr_check_conclusion=wrc, review_model=review_model, run_id=run_id, run_url=run_url, now_iso=ts), True, requester, ts)
        if w:
            warnings.append(w)
        if ok:
            updated.append(tpr)
        write_summary = False
    elif stage == "autopilot-end":
        wrp, wrs, _ = _wr_pr(event_data, default_branch)
        rpr = int(result_data["pr"]) if isinstance(result_data, dict) and _pos_int(result_data.get("pr")) else None
        tpr = rpr or pr_number or wrp
        if not tpr:
            return 0, {"ok": True, "stage": stage, "updated_prs": []}
        sha = _clean_sha((result_data or {}).get("head_sha") if isinstance(result_data, dict) else "") or _clean_sha(head_sha) or wrs
        can = bool(token and not (isinstance(result_data, dict) and result_data.get("reason") == "fork-pr"))
        live = ""
        meta = None
        if can:
            meta = _fetch_pr(repo, tpr, token, requester)
            if meta is None:
                wr = (event_data or {}).get("workflow_run") if isinstance(event_data, dict) else None
                hr = ((wr.get("head_repository") or {}).get("full_name")) if isinstance(wr, dict) else ""
                can = isinstance(hr, str) and hr.strip().lower() == repo.lower()
            else:
                live = _clean_sha((meta.get("head") or {}).get("sha"))
                rst = str((result_data or {}).get("status") or "").lower() if isinstance(result_data, dict) else ""
                fsha = _clean_sha((result_data or {}).get("fix_sha")) if isinstance(result_data, dict) else ""
                can = _same_repo(meta, repo) and not (live and sha and sha != live and not (rst == "autofix-pushed" and fsha == live) and rst not in {"merged", "skipped"})
        st, ok, w = _upsert_card(repo, tpr, token, max_rounds, review_model, sha, lambda s: apply_autopilot_end(s, result_data, exit_code=exit_code, live_head_sha=live, run_id=run_id, run_url=run_url, now_iso=ts), can, requester, ts)
        if w:
            warnings.append(w)
        if ok:
            updated.append(tpr)
        if sync_labels and can and meta is not None and not isinstance(result_data, dict) and in_progress_label and (not live or not sha or live == sha):
            _, _, lw_one = _remove_pr_label(repo, tpr, _pr_label_names(meta), in_progress_label, token, requester)
            if lw_one:
                warnings.append(lw_one)
        summaries.append(st)
    elif stage in {"release-sync", "local-sync"}:
        ev_same = _same_repo(pr_obj, repo) if pr_obj else False
        raw_t = ([ev_pr] if ev_pr and ev_same else []) + ([pr_number] if pr_number else [])
        if stage == "release-sync" and isinstance(result_data, dict):
            raw_t += [int(e["pr"]) for k in ("releases", "rejected_prs") for e in (result_data.get(k) or ()) if isinstance(e, dict) and _pos_int(e.get("pr"))]
            if _pos_int(result_data.get("pr")):
                raw_t.append(int(result_data["pr"]))
        for num in list(dict.fromkeys(raw_t + explicit_prs))[:20]:
            br = head_branch or (str((pr_obj.get("head") or {}).get("ref") or "").strip() if pr_obj and num == ev_pr else "")
            can = bool(token)
            src_meta = pr_obj if (num == ev_pr and ev_same) else None
            if can and src_meta is None:
                src_meta = _fetch_pr(repo, num, token, requester)
                can = _same_repo(src_meta, repo)
                if src_meta and not br:
                    br = str((src_meta.get("head") or {}).get("ref") or "").strip()
            init_sha = _clean_sha((pr_obj.get("head") or {}).get("sha")) if stage == "release-sync" and pr_obj and num == ev_pr else ""
            mut = (lambda s, _n=num: apply_release_sync(s, _n, result_data, remote_cleanup=remote_cleanup_data if _n == ev_pr else None, has_local_sync=has_local_sync, exit_code=exit_code, run_id=run_id, run_url=run_url, now_iso=ts)) if stage == "release-sync" else (lambda s, _b=br: apply_local_sync(s, result_data, head_branch=_b, exit_code=exit_code, run_id=run_id, run_url=run_url, now_iso=ts))
            st, ok, w = _upsert_card(repo, num, token, max_rounds, review_model, init_sha, mut, can, requester, ts)
            if w:
                warnings.append(w)
            if ok:
                updated.append(num)
            if sync_labels and stage == "release-sync" and can and src_meta is not None and in_progress_label:
                _, _, lw_one = _remove_pr_label(repo, num, _pr_label_names(src_meta), in_progress_label, token, requester)
                if lw_one:
                    warnings.append(lw_one)
            if len(summaries) < 3:
                summaries.append(st)
    else:
        return 1, {"ok": False, "stage": stage, "reason": f"unsupported stage: {stage!r}"}

    target = (summary_path if summary_path is not None else os.environ.get("GITHUB_STEP_SUMMARY", "")).strip()
    if write_summary and target and summaries:
        try:
            with open(target, "a", encoding="utf-8", newline="\n") as fh:
                for st_obj in summaries:
                    fh.write("\n---\n\n" + render_card_markdown(st_obj, include_state_markers=False))
        except OSError:
            pass
    return (0 if not warnings else 1), {"ok": not warnings, "stage": stage, "updated_prs": updated, "warnings": warnings}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Update idempotent PR automation loop Mermaid status card")
    u = p.add_subparsers(dest="command", required=True).add_parser("update")
    u.add_argument("--stage", required=True, choices=("pr-check-start", "pr-check", "autopilot-start", "autopilot-end", "release-sync", "local-sync"))
    u.add_argument("--policy", type=Path, default=Path(".autopilot/policy.json"))
    for flag in ("--repo", "--prs", "--head-sha", "--head-branch", "--linux-result", "--win-result", "--run-id", "--run-url"):
        u.add_argument(flag, default="")
    u.add_argument("--pr", type=int, default=None)
    for flag in ("--event-path", "--result-file", "--remote-cleanup-file"):
        u.add_argument(flag, type=Path, default=None)
    u.add_argument("--has-local-sync", default="true")
    u.add_argument("--exit-code", type=int, default=0)
    u.add_argument("--no-summary", action="store_true")
    u.add_argument("--no-label-sync", action="store_true")
    u.add_argument("--non-blocking", action="store_true")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    pol = _load_json(args.policy) or {}
    rev = pol.get("review") if isinstance(pol.get("review"), dict) else {}
    pol_repo = str(pol.get("repository") or "").strip()
    repo = (args.repo or os.environ.get("GITHUB_REPOSITORY", "") or (pol_repo if REPO_SLUG_RE.fullmatch(pol_repo) else "")).strip()
    run_id = (args.run_id or os.environ.get("GITHUB_RUN_ID", "")).strip()
    rid_num = re.sub(r"[^0-9]", "", run_id)
    run_url = (args.run_url or (f"https://github.com/{repo}/actions/runs/{rid_num}" if rid_num and REPO_SLUG_RE.fullmatch(repo) else "")).strip()
    ev_path = args.event_path or (Path(ep) if (ep := os.environ.get("GITHUB_EVENT_PATH", "").strip()) else None)
    mg = pol.get("merge_gate") if isinstance(pol.get("merge_gate"), dict) else {}
    am = mg.get("auto_merge") if isinstance(mg.get("auto_merge"), dict) else {}
    esc_label, ready_label, in_progress_label, block_labels = _resolve_status_labels(pol)
    rc, info = execute_update(
        stage=args.stage,
        repo=repo,
        default_branch=str(pol.get("default_branch") or "main").strip() or "main",
        max_rounds=int(rev["max_auto_fix_rounds"]) if _pos_int(rev.get("max_auto_fix_rounds")) else DEFAULT_MAX_ROUNDS,
        review_model=_tok(rev.get("model") or "", 48) or DEFAULT_MODEL,
        token=(os.environ.get("GITHUB_TOKEN") or "").strip(),
        escalation_label=esc_label,
        ready_to_merge_label=ready_label,
        in_progress_label=in_progress_label,
        block_labels=block_labels,
        sync_labels=not (bool(args.no_label_sync) or bool(am.get("dry_run", False))),
        pr_number=args.pr,
        prs_raw=args.prs,
        head_sha=args.head_sha,
        head_branch=args.head_branch,
        linux_result=args.linux_result,
        win_result=args.win_result,
        has_local_sync=str(args.has_local_sync).strip().lower() not in {"0", "false", "no", ""},
        exit_code=int(args.exit_code),
        run_id=run_id,
        run_url=run_url,
        event_data=_load_json(ev_path),
        result_data=_load_json(args.result_file),
        remote_cleanup_data=_load_json(args.remote_cleanup_file),
        write_summary=not bool(args.no_summary),
    )
    for w in info.get("warnings") or []:
        clean_w = re.sub(r"[\r\n]+", " ", str(w)).strip()
        print(f"::warning::[pr_status_card] {clean_w}", file=sys.stderr, flush=True)
    print(json.dumps(info, ensure_ascii=False), flush=True)
    return 0 if args.non_blocking else rc


if __name__ == "__main__":
    raise SystemExit(main())
