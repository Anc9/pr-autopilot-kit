#!/usr/bin/env python3
"""GitHub Actions wrapper around `scripts/release_sync.py` (pure stdlib, fail-closed).

Invoked from trusted `main` by `.github/workflows/release-sync.yml`:
- `pull_request_target` (`closed`, `merged == true`): reads PR metadata from
  `GITHUB_EVENT_PATH`, enforces `.autopilot/policy.json` `release.strategy` (`per-pr` /
  `label-gated` / `batch`) and `skip-release` / `no-changelog` opt-out labels,
  and (when `GITHUB_TOKEN` is present) also scans recent closed PRs against
  `main` (`>= release.auto_since_pr`) so any pending run displaced by rapid
  merges or out-of-order merges is archived automatically in `(merged_at, pr)`
  order via `scripts/release_sync.py apply --skip-archived --push`.
- `workflow_dispatch`: backfills explicit `--prs 58,59,60` or auto-scans recent
  merged PRs `>= release.auto_since_pr` not yet present in `CHANGELOG.md`
  (sorted strictly by `(merged_at, pr_number)` ascending) via GitHub REST API.
- If a PR leaves the optional `## Changelog` section empty (whitespace / HTML
  comments only) or omits it, supplies a single Conventional-Commit summary
  bullet while keeping strict validation for any supplied entries.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
_WIN_NO_WINDOW: dict[str, object] = {"startupinfo": subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=subprocess.SW_HIDE)} if hasattr(subprocess, "STARTF_USESHOWWINDOW") else {}
import sys
import tempfile
from typing import Any, Callable, Sequence
import urllib.error
import urllib.parse
import urllib.request

CI_DIR = Path(__file__).resolve().parent
TOOLS_DIR = CI_DIR.parent
REPO_ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import release_sync  # noqa: E402

SHANGHAI_TZ = timezone(timedelta(hours=8))
GITHUB_API_ROOT = "https://api.github.com"
REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
SKIP_LABELS = frozenset({"skip-release", "no-changelog"})
RELEASE_GATE_LABEL = "release"
SUPPORTED_STRATEGIES = frozenset({"per-pr", "batch", "label-gated"})
DEFAULT_AUTO_SINCE_PR = 1
RELEASE_PR_TITLE_RE = re.compile(r"^chore\(release\):\s+", re.IGNORECASE)
PULLS_PAGE_SIZE = 100
MAX_SCAN_PAGES = 5


def is_release_pr_title(title: Any) -> bool:
    return bool(RELEASE_PR_TITLE_RE.match(str(title or "").strip()))


def _is_positive_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 1


def parse_merged_timestamp_utc(merged_at: Any) -> datetime:
    if not isinstance(merged_at, str) or not merged_at.strip():
        raise ValueError(f"missing or empty merged_at timestamp: {merged_at!r}")
    raw = merged_at.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_merged_date_shanghai(merged_at: Any) -> str:
    return parse_merged_timestamp_utc(merged_at).astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d")


def extract_label_names(raw_labels: Any) -> list[str]:
    if not isinstance(raw_labels, list):
        return []
    out: list[str] = []
    for entry in raw_labels:
        if isinstance(entry, str) and entry.strip():
            out.append(entry.strip().lower())
        elif isinstance(entry, dict):
            nm = str(entry.get("name") or "").strip().lower()
            if nm:
                out.append(nm)
    return out


def should_trigger_for_pr(
    strategy: str,
    labels: Sequence[str],
    *,
    manual: bool = False,
) -> tuple[bool, str]:
    strat = str(strategy or "").strip()
    if strat not in SUPPORTED_STRATEGIES:
        raise ValueError(f"unsupported release.strategy in policy: {strategy!r}")
    if manual:
        return True, "workflow_dispatch"
    lbl_set = {str(x).strip().lower() for x in labels if str(x).strip()}
    hit_skip = sorted(lbl_set & SKIP_LABELS)
    if hit_skip:
        return False, f"skip-label:{','.join(hit_skip)}"
    if strat == "per-pr":
        return True, "strategy:per-pr"
    if strat == "label-gated":
        if RELEASE_GATE_LABEL in lbl_set:
            return True, f"label:{RELEASE_GATE_LABEL}"
        return False, f"missing-label:{RELEASE_GATE_LABEL}"
    return False, "strategy:batch"


def pr_obj_to_spec(
    pr_obj: Any,
    *,
    default_branch: str = "main",
) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(pr_obj, dict):
        return None, "pull request payload is not an object"
    num = pr_obj.get("number")
    if not _is_positive_int(num):
        return None, f"invalid PR number: {num!r}"
    if "merged" in pr_obj and pr_obj.get("merged") is not True:
        return None, f"PR #{num} is not merged"
    merged_at = pr_obj.get("merged_at")
    if not isinstance(merged_at, str) or not merged_at.strip():
        return None, f"PR #{num} has no merged_at timestamp"
    base_ref = str(((pr_obj.get("base") or {}).get("ref")) or "").strip()
    if base_ref != default_branch:
        return None, f"PR #{num} base.ref={base_ref!r} != {default_branch!r}"
    title = str(pr_obj.get("title") or "").strip()
    if not title:
        return None, f"PR #{num} has empty title"
    try:
        merged_dt = parse_merged_timestamp_utc(merged_at)
    except ValueError as exc:
        return None, f"PR #{num} invalid merged_at: {exc}"
    body = str(pr_obj.get("body") or "")
    return (
        {
            "pr": int(num),
            "title": title,
            "body": body,
            "date": merged_dt.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d"),
            "_merged_dt": merged_dt,
        },
        "",
    )


def parse_explicit_pr_numbers(raw: str) -> list[int]:
    text = (raw or "").strip()
    if not text:
        return []
    nums: list[int] = []
    seen: set[int] = set()
    for tok in re.split(r"[\s,，]+", text):
        if not tok:
            continue
        if not re.fullmatch(r"[1-9][0-9]*", tok):
            raise ValueError(f"invalid PR number token: {tok!r}")
        val = int(tok)
        if val not in seen:
            seen.add(val)
            nums.append(val)
    return nums


def resolve_auto_since_pr(rel_cfg: dict[str, Any]) -> int:
    raw = rel_cfg.get("auto_since_pr", DEFAULT_AUTO_SINCE_PR)
    if not _is_positive_int(raw):
        raise ValueError(f"invalid release.auto_since_pr in policy: {raw!r} (expected positive integer)")
    return int(raw)


def attach_fallback_notes_if_empty(spec: dict[str, Any]) -> dict[str, Any]:
    """Attach a title-derived bullet only when `## Changelog` has no entries.

    Preserves strict fail-closed validation in `scripts/release_sync.py` when a
    supplied `## Changelog` block contains malformed lines/placeholders or when
    the PR title fails Conventional Commits / placeholder validation.
    """
    if spec.get("notes") is not None or spec.get("notes_file"):
        return dict(spec)
    title = str(spec.get("title") or "").strip()
    body = str(spec.get("body") or "")
    try:
        parsed_title = release_sync.parse_pr_title(title)
        default_sec = release_sync.DEFAULT_SECTION_BY_TYPE.get(parsed_title.cc_type, "Docs & Chore")
        extracted = release_sync.extract_changelog_from_pr_body(body, default_section=default_sec)
    except release_sync.ReleaseSyncError:
        return dict(spec)
    if extracted:
        return dict(spec)
    try:
        cleaned_sections, _ = release_sync.parse_json_notes_payload({default_sec: [parsed_title.summary]})
    except release_sync.ReleaseSyncError:
        return dict(spec)
    if not cleaned_sections:
        return dict(spec)
    enriched = dict(spec)
    enriched["notes"] = cleaned_sections
    return enriched


def validate_release_spec(spec: dict[str, Any]) -> str:
    """Validate a prepared PR spec using `release_sync`'s canonical validators.

    Returns an empty string when valid, otherwise a concise human-readable error.
    """
    try:
        date_str = str(spec.get("date") or "").strip()
        if date_str:
            release_sync.validate_date_str(date_str)
        title = str(spec.get("title") or "").strip()
        ov_type = str(spec.get("type") or "").strip()
        ov_scope = str(spec.get("scope") or "").strip()
        ov_summary = str(spec.get("summary") or "").strip()
        ov_bump = str(spec.get("bump") or "").strip()
        parsed_title = release_sync.parse_pr_title(
            title,
            override_type=ov_type,
            override_scope=ov_scope,
            override_summary=ov_summary,
            override_bump=ov_bump,
        )
        default_sec = release_sync.DEFAULT_SECTION_BY_TYPE.get(parsed_title.cc_type, "Docs & Chore")
        has_notes = "notes" in spec and spec["notes"] is not None
        notes_raw = spec.get("notes") if has_notes else None
        pr_spec = release_sync.PRSpec(
            pr=int(spec["pr"]),
            title=title,
            override_type=ov_type,
            override_scope=ov_scope,
            override_summary=ov_summary,
            override_bump=ov_bump,
            date=date_str,
            body=str(spec.get("body") or ""),
            notes_raw=notes_raw,
            notes_is_json=isinstance(notes_raw, dict),
            has_explicit_notes=has_notes,
        )
        sections, notes_summary, _ = release_sync.resolve_pr_notes(pr_spec, default_section=default_sec)
        if not sections:
            return f"PR #{spec.get('pr')} has no valid Changelog entries"
        final_summary = re.sub(r"\s+", " ", ov_summary or notes_summary or parsed_title.summary).strip()
        final_summary = release_sync.TRAILING_PR_SUFFIX_RE.sub("", final_summary).strip()
        if not final_summary:
            return f"PR #{spec.get('pr')} summary cannot be empty"
    except (release_sync.ReleaseSyncError, ValueError, TypeError) as exc:
        return str(exc)
    return ""


def partition_valid_release_specs(
    specs: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split prepared specs into `(valid_specs, rejected_prs)` preserving merge order."""
    valid: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for item in specs:
        err = validate_release_spec(item)
        if err:
            rejected.append(
                {
                    "pr": item.get("pr"),
                    "title": str(item.get("title") or ""),
                    "reason": err,
                }
            )
        else:
            valid.append(item)
    return valid, rejected


def select_unarchived_merged_prs(
    pr_objs: Sequence[dict[str, Any]],
    archived_prs: set[int] | frozenset[int],
    *,
    default_branch: str = "main",
    explicit_mode: bool = False,
    min_pr: int | None = None,
    require_release_label: bool = False,
    include_event_pr: int | None = None,
) -> list[dict[str, Any]]:
    cutoff_pr = DEFAULT_AUTO_SINCE_PR if min_pr is None else min_pr
    if not explicit_mode and not _is_positive_int(cutoff_pr):
        raise ValueError(f"invalid min_pr cutoff: {cutoff_pr!r} (expected positive integer)")
    selected: list[dict[str, Any]] = []
    seen: set[int] = set()
    for obj in pr_objs:
        spec, err = pr_obj_to_spec(obj, default_branch=default_branch)
        if err or spec is None:
            continue
        num = int(spec["pr"])
        if num in seen:
            continue
        # Record before floor/label filtering so the first (freshest API) merged
        # record for a PR cannot be overridden by a stale webhook duplicate.
        seen.add(num)
        if num in archived_prs:
            continue
        if not explicit_mode:
            if num < int(cutoff_pr) and num != include_event_pr:
                continue
            labels = set(extract_label_names(obj.get("labels")))
            if labels & SKIP_LABELS:
                continue
            if is_release_pr_title(spec.get("title")):
                continue
            if require_release_label and RELEASE_GATE_LABEL not in labels:
                continue
        selected.append(spec)
    selected.sort(key=lambda item: (item["_merged_dt"], item["pr"]))
    return [{k: v for k, v in item.items() if not k.startswith("_")} for item in selected]


def list_recent_closed_prs(
    repo: str,
    default_branch: str,
    token: str,
    api_get: Callable[[str, str], Any],
) -> list[dict[str, Any]]:
    encoded_base = urllib.parse.quote(default_branch, safe="")
    listing: list[dict[str, Any]] = []
    for page in range(1, MAX_SCAN_PAGES + 1):
        path = (
            f"/repos/{repo}/pulls?state=closed&base={encoded_base}"
            f"&sort=updated&direction=desc&per_page={PULLS_PAGE_SIZE}&page={page}"
        )
        chunk = api_get(path, token)
        if not isinstance(chunk, list):
            raise RuntimeError("unexpected non-list GitHub pulls response")
        if not all(isinstance(item, dict) for item in chunk):
            raise RuntimeError("unexpected non-object element in GitHub pulls response")
        listing.extend(chunk)
        if len(chunk) < PULLS_PAGE_SIZE:
            break
    return listing


def load_archived_prs(repo_root: Path) -> set[int]:
    changelog = repo_root / "CHANGELOG.md"
    if not changelog.is_file():
        return set()
    info = release_sync.parse_changelog_structure(changelog.read_text(encoding="utf-8"))
    return set(info.archived_prs.keys())


def github_get_json(path: str, token: str, *, timeout: int = 30) -> Any:
    if not token:
        raise RuntimeError("GITHUB_TOKEN is required for workflow_dispatch PR lookup")
    url = path if path.startswith("https://") else GITHUB_API_ROOT + path
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "pr-autopilot-release-sync/1",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()[:300]
        raise RuntimeError(f"GitHub API GET {path} failed ({exc.code}): {detail}") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise RuntimeError(f"GitHub API GET {path} error: {exc}") from None


def _default_runner(cmd: Sequence[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
        **_WIN_NO_WINDOW
    )


def run_auto_release(
    *,
    repo_root: Path = REPO_ROOT,
    policy_path: Path | None = None,
    event_data: dict[str, Any] | None = None,
    explicit_prs_raw: str = "",
    manual: bool = False,
    push: bool = False,
    dry_run: bool = False,
    remote: str = "origin",
    token: str = "",
    repo_override: str = "",
    python_exe: str | None = None,
    api_get: Callable[[str, str], Any] = github_get_json,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _default_runner,
) -> tuple[int, dict[str, Any]]:
    if policy_path is None:
        pol_file = repo_root / ".autopilot" / "policy.json"
    elif not policy_path.is_absolute() and not policy_path.is_file() and (repo_root / policy_path).is_file():
        pol_file = repo_root / policy_path
    else:
        pol_file = policy_path
    try:
        policy = json.loads(pol_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return 1, {"ok": False, "status": "error", "reason": f"failed to load policy: {exc}"}
    if not isinstance(policy, dict):
        return 1, {"ok": False, "status": "error", "reason": "policy must be a JSON object"}

    repo = (repo_override or str(policy.get("repository") or "")).strip()
    if not REPO_SLUG_RE.match(repo):
        return 1, {"ok": False, "status": "error", "reason": f"invalid repository slug: {repo!r}"}

    default_branch = str(policy.get("default_branch") or "main").strip() or "main"
    rel_cfg = policy.get("release") or {}
    if not isinstance(rel_cfg, dict):
        return 1, {"ok": False, "status": "error", "reason": "policy.release must be a JSON object"}
    strategy = str(rel_cfg.get("strategy") or "").strip()
    raw_create_tags = rel_cfg.get("create_tags", True)
    if not isinstance(raw_create_tags, bool):
        return 1, {"ok": False, "status": "error", "reason": f"invalid release.create_tags: {raw_create_tags!r} (expected boolean)"}
    create_tags = raw_create_tags

    specs: list[dict[str, Any]] = []
    catchup_mode = False
    event_pr_num: int | None = None
    event_go = False
    event_trig_reason = ""
    if not manual:
        pr_obj = (event_data or {}).get("pull_request")
        if not isinstance(pr_obj, dict):
            return 0, {"ok": True, "status": "skipped", "reason": "no pull_request payload in event"}
        spec, err = pr_obj_to_spec(pr_obj, default_branch=default_branch)
        if err or spec is None:
            return 0, {"ok": True, "status": "skipped", "reason": err}
        event_pr_num = int(spec["pr"])
        labels = extract_label_names(pr_obj.get("labels"))
        try:
            go, trig_reason = should_trigger_for_pr(strategy, labels, manual=False)
            auto_since_pr = resolve_auto_since_pr(rel_cfg)
        except ValueError as exc:
            return 1, {"ok": False, "status": "error", "reason": str(exc)}
        event_go = go
        event_trig_reason = trig_reason
        if is_release_pr_title(spec.get("title")):
            event_go = False
            event_trig_reason = "release-pr-exempt"
        if strategy == "batch":
            return 0, {"ok": True, "status": "skipped", "pr": spec["pr"], "reason": trig_reason}
        if token:
            catchup_mode = True
            archived = load_archived_prs(repo_root)
            try:
                listing = list_recent_closed_prs(repo, default_branch, token, api_get)
            except RuntimeError as exc:
                return 1, {"ok": False, "status": "error", "reason": str(exc)}
            # Put API listing before webhook snapshot so post-merge label/body edits win,
            # while still retaining `pr_obj` if the listing lags behind eventual consistency.
            specs = select_unarchived_merged_prs(
                [*listing, pr_obj],
                archived,
                default_branch=default_branch,
                explicit_mode=False,
                min_pr=auto_since_pr,
                require_release_label=(strategy == "label-gated"),
                include_event_pr=spec["pr"],
            )
            if not specs:
                if not event_go:
                    return 0, {"ok": True, "status": "skipped", "pr": spec["pr"], "reason": event_trig_reason}
                return 0, {
                    "ok": True,
                    "status": "noop",
                    "pr": spec["pr"],
                    "reason": "all candidate merged PRs are already archived or excluded",
                }
        else:
            if not event_go:
                return 0, {"ok": True, "status": "skipped", "pr": spec["pr"], "reason": event_trig_reason}
            specs = [{k: v for k, v in spec.items() if not k.startswith("_")}]
    else:
        try:
            should_trigger_for_pr(strategy, (), manual=True)
            explicit_nums = parse_explicit_pr_numbers(explicit_prs_raw)
            auto_since_pr = resolve_auto_since_pr(rel_cfg)
        except ValueError as exc:
            return 1, {"ok": False, "status": "error", "reason": str(exc)}
        archived = load_archived_prs(repo_root)
        try:
            if explicit_nums:
                fetched = []
                for num in explicit_nums:
                    obj = api_get(f"/repos/{repo}/pulls/{num}", token)
                    spec_chk, err_chk = pr_obj_to_spec(obj, default_branch=default_branch)
                    if err_chk or spec_chk is None:
                        return 1, {"ok": False, "status": "error", "reason": err_chk}
                    fetched.append(obj)
                specs = select_unarchived_merged_prs(
                    fetched, archived, default_branch=default_branch, explicit_mode=True
                )
            else:
                catchup_mode = True
                listing = list_recent_closed_prs(repo, default_branch, token, api_get)
                specs = select_unarchived_merged_prs(
                    listing,
                    archived,
                    default_branch=default_branch,
                    explicit_mode=False,
                    min_pr=auto_since_pr,
                    require_release_label=(strategy == "label-gated"),
                )
        except RuntimeError as exc:
            return 1, {"ok": False, "status": "error", "reason": str(exc)}
        if not specs:
            return 0, {"ok": True, "status": "noop", "reason": "all candidate merged PRs are already archived"}

    specs = [attach_fallback_notes_if_empty(item) for item in specs]
    rejected_prs: list[dict[str, Any]] = []
    if catchup_mode:
        # Isolate invalid catch-up candidates so one malformed PR cannot block
        # later valid releases; keep them unarchived and report exact reasons.
        specs, rejected_prs = partition_valid_release_specs(specs)
        rejected_by_pr = {item["pr"]: item for item in rejected_prs}
        if not specs:
            if not manual and event_pr_num is not None and event_pr_num not in rejected_by_pr:
                return 0, {
                    "ok": True,
                    "status": "skipped" if not event_go else "noop",
                    "pr": event_pr_num,
                    "reason": (
                        event_trig_reason
                        if not event_go
                        else "event PR already archived or excluded; only invalid catch-up candidates remained"
                    ),
                    "rejected_prs": rejected_prs,
                }
            summary_err = "; ".join(f"PR #{r['pr']}: {r['reason']}" for r in rejected_prs)
            return 1, {
                "ok": False,
                "status": "error",
                "prs": [],
                "rejected_prs": rejected_prs,
                "reason": f"no valid release candidates ({summary_err})",
            }

    py = python_exe or sys.executable
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="\n",
        prefix="autopilot-rel-prs-",
        suffix=".json",
        delete=False,
    ) as tf:
        json.dump(specs, tf, ensure_ascii=False, indent=2)
        prs_json_path = Path(tf.name)

    try:
        cmd = [
            py,
            "-X",
            "utf8",
            "-B",
            str(TOOLS_DIR / "release_sync.py"),
            "apply",
            "--repo-dir",
            str(repo_root),
            "--remote",
            remote,
            "--branch",
            default_branch,
            "--prs-json",
            str(prs_json_path),
            "--skip-archived",
        ]
        if not create_tags:
            cmd.append("--no-tags")
        if dry_run or not push:
            cmd.append("--dry-run")
        else:
            cmd.append("--push")
        prev_pol_env = os.environ.get("AUTOPILOT_POLICY_PATH")
        if pol_file.is_file():
            os.environ["AUTOPILOT_POLICY_PATH"] = str(pol_file.resolve())
        try:
            proc = runner(cmd, cwd=repo_root)
        except subprocess.TimeoutExpired as exc:
            return 1, {"ok": False, "status": "error", "prs": [s["pr"] for s in specs], "reason": f"release_sync apply timed out after {exc.timeout}s"}
        except OSError as exc:
            return 1, {"ok": False, "status": "error", "prs": [s["pr"] for s in specs], "reason": f"failed to launch release_sync apply: {exc}"}
        finally:
            if prev_pol_env is None:
                os.environ.pop("AUTOPILOT_POLICY_PATH", None)
            else:
                os.environ["AUTOPILOT_POLICY_PATH"] = prev_pol_env
    finally:
        try:
            prs_json_path.unlink(missing_ok=True)
        except OSError:
            pass

    parsed_out: dict[str, Any] | None = None
    if proc.stdout.strip():
        try:
            raw_obj = json.loads(proc.stdout)
            if isinstance(raw_obj, dict):
                parsed_out = raw_obj
        except json.JSONDecodeError:
            parsed_out = None

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-800:]
        err_payload: dict[str, Any] = {
            "ok": False,
            "status": "error",
            "prs": [s["pr"] for s in specs],
            "reason": f"release_sync apply failed (rc={proc.returncode}): {detail}",
        }
        if rejected_prs:
            err_payload["rejected_prs"] = rejected_prs
        return proc.returncode, err_payload

    is_noop = bool(parsed_out and parsed_out.get("noop"))
    status = "noop" if is_noop else ("dry-run" if (dry_run or not push) else "released")
    trigger_rej = next(
        (r for r in rejected_prs if not manual and event_pr_num is not None and r.get("pr") == event_pr_num),
        None,
    )
    payload: dict[str, Any] = {
        "ok": trigger_rej is None,
        "status": "partial-error" if trigger_rej is not None else status,
        "prs": [s["pr"] for s in specs],
        "create_tags": create_tags,
        "version": (parsed_out or {}).get("version"),
        "tag": (parsed_out or {}).get("tag"),
        "pushed": bool((parsed_out or {}).get("pushed", False)),
        "skipped_prs": (parsed_out or {}).get("skipped_prs", []),
        "rejected_prs": rejected_prs,
        "releases": [
            {"pr": r.get("pr"), "version": r.get("version"), "tag": r.get("tag"), "date": r.get("date")}
            for r in ((parsed_out or {}).get("releases") or [])
            if isinstance(r, dict)
        ],
    }
    if trigger_rej is not None:
        payload["reason"] = (
            f"archived valid catch-up PRs, but triggering PR #{trigger_rej['pr']} failed validation: "
            f"{trigger_rej['reason']}"
        )
        return 1, payload
    return 0, payload


def _write_step_summary(result: dict[str, Any]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    lines = [
        "## Auto Release & Changelog Sync",
        "",
        f"- **Status**: `{result.get('status', 'unknown')}`",
    ]
    if result.get("version"):
        tag_val = str(result.get("tag") or "").strip()
        tag_note = f" (tag `{tag_val}`)" if tag_val else " (no tag)"
        lines.append(f"- **Latest Version**: `{result['version']}`{tag_note}")
    if result.get("pushed"):
        lines.append("- **Pushed**: `true` (atomic fast-forward, non-force)")
    if result.get("reason"):
        lines.append(f"- **Reason**: {result['reason']}")
    rels = result.get("releases") or []
    if rels:
        lines.append("- **Archived Releases**:")
        for r in rels:
            label = r.get("tag") or (f"v{r['version']}" if r.get("version") else "")
            lines.append(f"  - PR `#{r.get('pr')}` -> `{label}` (`{r.get('date')}`)")
    rejs = result.get("rejected_prs") or []
    if rejs:
        lines.append("- **Rejected / Unarchived PRs** (fix title/body or add `skip-release`):")
        for r in rejs:
            reason_line = re.sub(r"[\r\n]+", " ", str(r.get("reason") or "")).strip()
            lines.append(f"  - PR `#{r.get('pr')}`: {reason_line}")
    try:
        with open(summary_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(lines) + "\n")
    except OSError:
        pass


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Auto release & CHANGELOG sync wrapper for GitHub Actions")
    parser.add_argument("--repo-root", type=Path, default=None, help="Git repository root (defaults to cwd when --policy is outside kit)")
    parser.add_argument("--policy", type=Path, default=None, help="Path to trusted .autopilot/policy.json")
    parser.add_argument("--event-path", type=Path, default=None, help="GitHub pull_request_target event JSON")
    parser.add_argument("--manual", action="store_true", help="workflow_dispatch backfill/catch-up mode")
    parser.add_argument("--prs", default="", help="Optional comma-separated PR numbers (manual mode)")
    parser.add_argument("--remote", default="origin", help="Git remote name (default: origin)")
    parser.add_argument("--push", action="store_true", help="Execute atomic non-force git push")
    parser.add_argument("--dry-run", action="store_true", help="Preview without modifying remote")
    parser.add_argument("--repo", default="", help="Optional GitHub repo slug override")
    args = parser.parse_args(argv)

    event_data: dict[str, Any] | None = None
    if args.event_path is not None and args.event_path.is_file():
        loaded = json.loads(args.event_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            event_data = loaded

    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if args.repo_root is not None:
        resolved_root = args.repo_root.resolve()
    elif args.policy is not None:
        try:
            args.policy.resolve().relative_to(REPO_ROOT.resolve())
            resolved_root = REPO_ROOT
        except ValueError:
            resolved_root = Path.cwd().resolve()
    else:
        resolved_root = REPO_ROOT
    rc, result = run_auto_release(
        repo_root=resolved_root,
        policy_path=args.policy,
        event_data=event_data,
        explicit_prs_raw=args.prs,
        manual=bool(args.manual),
        push=bool(args.push),
        dry_run=bool(args.dry_run),
        remote=args.remote,
        token=token,
        repo_override=args.repo,
    )
    _write_step_summary(result)
    for rej in result.get("rejected_prs") or []:
        msg = re.sub(r"[\r\n]+", " ", str(rej.get("reason") or "")).strip()
        print(f"::warning::Skipped unarchived invalid PR #{rej.get('pr')}: {msg}", file=sys.stderr, flush=True)
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
