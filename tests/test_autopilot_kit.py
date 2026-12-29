#!/usr/bin/env python3
"""Offline contract & behavioral unit tests for pr-autopilot-kit."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest import mock
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent


def load_mod(name: str, rel_path: str):
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {rel_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


GH_BOT = load_mod("kit_gh_bot", "scripts/gh_bot.py")
MERGE_GATE = load_mod("kit_merge_gate", "scripts/merge_gate.py")
PR_REV = load_mod("kit_pr_auto_review", "scripts/pr_auto_review.py")
PR_AUTOFIX = load_mod("kit_pr_autofix", "scripts/_pr_autofix.py")
STATUS_CARD = load_mod("kit_pr_status_card", "scripts/ci/pr_status_card.py")
RELEASE_SYNC = load_mod("kit_release_sync", "scripts/release_sync.py")
AUTO_REL = load_mod("kit_auto_release", "scripts/ci/auto_release_changelog.py")
SYNC_LOCAL = load_mod("kit_sync_local", "scripts/sync_local.py")
CLEANUP = load_mod("kit_cleanup_branches", "scripts/ci/cleanup_merged_branches.py")
WATCH_CHECK = load_mod("kit_pr_watch_check", "scripts/pr_watch_check.py")


class AutopilotKitTests(unittest.TestCase):
    def test_policy_and_templates_security_invariants(self) -> None:
        for rel in (".autopilot/policy.json", "config/policy.example.json"):
            pol = json.loads((REPO_ROOT / rel).read_text(encoding="utf-8"))
            am = pol["merge_gate"]["auto_merge"]
            self.assertFalse(am["allow_fork_prs"], rel)
            self.assertTrue(pol["merge_gate"]["require_match_head_commit"], rel)
            self.assertTrue(pol["merge_gate"]["require_exact_head_approval"], rel)
            for req_prot in (
                ".github/workflows/",
                ".autopilot/policy.json",
                "scripts/gh_bot.py",
                "scripts/merge_gate.py",
                "scripts/pr_auto_review.py",
                "scripts/_pr_autofix.py",
                "scripts/release_sync.py",
                "scripts/sync_local.py",
                "scripts/ci/",
            ):
                self.assertIn(req_prot, am["protected_paths"], f"{rel} missing {req_prot}")

        # Policy example defaults to dry_run=True for safe first onboarding
        ex_pol = json.loads((REPO_ROOT / "config/policy.example.json").read_text(encoding="utf-8"))
        self.assertTrue(ex_pol["merge_gate"]["auto_merge"]["dry_run"])

        # All workflow templates wire scripts/ci/pr_status_card.py and use pure LF
        for wf_name in ("pr-check.yml", "pr-autopilot.yml", "release-sync.yml"):
            raw = (REPO_ROOT / "templates/.github/workflows" / wf_name).read_bytes()
            self.assertNotIn(b"\r\n", raw, wf_name)
            self.assertIn("scripts/ci/pr_status_card.py", raw.decode("utf-8"), wf_name)

        # gh_bot refuses in-repo config/keys & exposes no merge command
        with self.assertRaises(ValueError):
            GH_BOT.assert_outside_repo(REPO_ROOT / "config/gh-apps.config.example.json", repo_root=REPO_ROOT)
        parser = GH_BOT.build_parser()
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["merge"])

    def test_merge_gate_guardrails_and_release_fast_track(self) -> None:
        policy = json.loads((REPO_ROOT / ".autopilot/policy.json").read_text(encoding="utf-8"))
        sha = "a" * 40
        reviewers = PR_REV._reviewer_logins(policy["review"]["bot_login"])
        self.assertIn("pr-reviewer[bot]", reviewers)

        # Exact-head approval + green PR Gate required
        pr_base = {
            "state": "OPEN",
            "isDraft": False,
            "headRefOid": sha,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "reviews": [],
            "statusCheckRollup": [
                {
                    "__typename": "CheckRun",
                    "workflowName": "PR Check",
                    "name": "PR Gate (pr-gate)",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                }
            ],
        }
        g_missing = MERGE_GATE.evaluate_merge_gate(pr_base, required_reviewers=reviewers, require_review=True)
        self.assertFalse(g_missing["ok"])
        self.assertTrue(any("no reviews found" in b for b in g_missing["blockers"]))
        pr_stale = {
            **pr_base,
            "reviews": [
                {
                    "author": {"login": "pr-reviewer[bot]"},
                    "state": "APPROVED",
                    "commit": {"oid": "0" * 40},
                    "submittedAt": "2026-12-09T01:00:00Z",
                }
            ],
        }
        g_stale = MERGE_GATE.evaluate_merge_gate(pr_stale, required_reviewers=reviewers, require_review=True)
        self.assertFalse(g_stale["ok"])
        self.assertTrue(any("pr-reviewer[bot]" in b for b in g_stale["blockers"]))

        pr_approved = {
            **pr_base,
            "reviews": [
                {
                    "author": {"login": "pr-reviewer[bot]"},
                    "state": "APPROVED",
                    "commit": {"oid": sha},
                    "submittedAt": "2026-12-09T01:00:00Z",
                }
            ],
        }
        self.assertTrue(MERGE_GATE.evaluate_merge_gate(pr_approved, required_reviewers=reviewers, require_review=True)["ok"])

        # Pure release PR fast-track skips AI review when strictly editing release.allowed_files
        self.assertTrue(MERGE_GATE.evaluate_merge_gate(pr_base, required_reviewers=reviewers, require_review=False)["ok"])
        self.assertTrue(
            MERGE_GATE.is_pure_release_pr(
                [{"filename": "VERSION"}, {"filename": "CHANGELOG.md"}, {"filename": "README.md"}],
                policy,
                reported_count=3,
            )[0]
        )
        self.assertFalse(MERGE_GATE.is_pure_release_pr([{"filename": "README.md"}], policy, reported_count=1)[0])
        self.assertFalse(
            MERGE_GATE.is_pure_release_pr(
                [{"filename": "VERSION"}, {"filename": "scripts/gh_bot.py"}], policy, reported_count=2
            )[0]
        )

        # Guardrails block protected paths, fork PRs, hold labels; allow normal multi-file PRs
        meta_ok = {"baseRefName": "main", "isCrossRepository": False, "labels": [], "changedFiles": 12}
        normal_files = [{"filename": f"app/mod_{i}.py", "additions": 20, "deletions": 5} for i in range(12)]
        self.assertTrue(MERGE_GATE.evaluate_auto_merge_guardrails(meta_ok, normal_files, policy)["ok"])
        self.assertFalse(
            MERGE_GATE.evaluate_auto_merge_guardrails(
                {**meta_ok, "changedFiles": 1},
                [{"filename": "scripts/_pr_autofix.py", "additions": 1, "deletions": 0}],
                policy,
            )["ok"]
        )
        self.assertFalse(MERGE_GATE.evaluate_auto_merge_guardrails({**meta_ok, "isCrossRepository": True}, normal_files, policy)["ok"])
        self.assertFalse(
            MERGE_GATE.evaluate_auto_merge_guardrails({**meta_ok, "labels": [{"name": "hold"}]}, normal_files, policy)["ok"]
        )

    def test_review_prompt_schema_and_markdown_use_configured_bot(self) -> None:
        policy = json.loads((REPO_ROOT / ".autopilot/policy.json").read_text(encoding="utf-8"))
        policy["repository"] = "Acme/demo-svc"
        policy["review"]["bot_login"] = "acme-reviewer[bot]"
        prompt = PR_REV.build_review_prompt(
            {"number": 42, "title": "feat(api): add endpoint", "headRefOid": "c" * 40, "baseRefName": "main"},
            "1 file changed",
            ["README.md"],
            "+hello",
            policy,
        )
        self.assertIn("acme-reviewer[bot]", prompt)
        self.assertIn("Acme/demo-svc", prompt)
        self.assertIn("`P1/P2` MUST NEVER block", prompt)

        md = PR_REV.render_review_markdown(
            {
                "verdict": "REQUEST_CHANGES",
                "summary": "发现 1 处 P0 崩溃风险",
                "blocking_findings": [
                    {
                        "severity": "P0",
                        "category": "runtime_crash",
                        "path": "README.md",
                        "line": 1,
                        "title": "空输入崩溃",
                        "evidence": "未判空",
                        "repro_input": "''",
                        "minimal_fix": "提前返回",
                    }
                ],
                "advisory_notes": ["补充说明"],
            },
            head_sha="c" * 40,
            model="gemini-4-carbon-medium",
            effort="medium",
            bot_login="acme-reviewer[bot]",
        )
        self.assertIn("`acme-reviewer[bot]`", md)
        self.assertIn("阻塞项", md)

        # P1 findings rejected when block_on_severities == ["P0"]
        bad, errs = PR_REV.validate_review_payload(
            {
                "verdict": "REQUEST_CHANGES",
                "summary": "s",
                "blocking_findings": [
                    {
                        "severity": "P1",
                        "category": "runtime_crash",
                        "path": "README.md",
                        "line": 1,
                        "title": "t",
                        "evidence": "e",
                        "repro_input": "r",
                        "minimal_fix": "m",
                    }
                ],
                "advisory_notes": [],
            },
            repo_root=REPO_ROOT,
            changed_files=["README.md"],
            blocking_categories=policy["review"]["blocking_categories"],
            block_severities=["P0"],
        )
        self.assertIsNone(bad)
        self.assertTrue(errs)

    def test_autofix_verify_command_timeout_and_external_drift_skip(self) -> None:
        # 1) Parameterized verify_command replaces {python} token cleanly
        cmd = PR_AUTOFIX.resolve_verify_command({"verify_command": ["{python}", "-m", "pytest", "-q"]})
        self.assertEqual(cmd, [sys.executable, "-m", "pytest", "-q"])

        # 2) _resolve_temp_dir honors existing RUNNER_TEMP
        prev_rt = os.environ.get("RUNNER_TEMP")
        try:
            with tempfile.TemporaryDirectory() as td:
                os.environ["RUNNER_TEMP"] = td
                self.assertEqual(PR_AUTOFIX._resolve_temp_dir(), td)
            os.environ["RUNNER_TEMP"] = str(REPO_ROOT / "__missing_runner_temp__")
            self.assertIsNone(PR_AUTOFIX._resolve_temp_dir())
        finally:
            if prev_rt is None:
                os.environ.pop("RUNNER_TEMP", None)
            else:
                os.environ["RUNNER_TEMP"] = prev_rt

        # 3) _is_external_golden_drift_only positive & negative cases
        drift_log = (
            "| `integrity` | **PASS** | 2.0 | ok |\n"
            "| `golden_drift_compare` | **FAIL** | 0.001 | detected 4 metric drift(s) |\n"
        )
        self.assertTrue(PR_AUTOFIX._is_external_golden_drift_only(drift_log))
        self.assertFalse(PR_AUTOFIX._is_external_golden_drift_only(drift_log + "| `unit` | **FAIL** | 1.0 | err |\n"))
        self.assertFalse(PR_AUTOFIX._is_external_golden_drift_only("... (truncated to last 24000 bytes) ...\n" + drift_log))

        # 4) TimeoutExpired caught in fetch_failed_run_log, clone, and _invoke_autofix_safe
        def _boom_timeout(cmd, **_kw):
            raise subprocess.TimeoutExpired(cmd, 45)

        txt, err = PR_AUTOFIX.fetch_failed_run_log("Acme/demo", 999, runner=_boom_timeout)
        self.assertEqual(txt, "")
        self.assertIn("timed out after 45s", err)

        policy = json.loads((REPO_ROOT / ".autopilot/policy.json").read_text(encoding="utf-8"))
        sha = "d" * 40
        pr_meta = {
            "baseRefName": "main",
            "headRefName": "fix/sample",
            "headRefOid": sha,
            "isCrossRepository": False,
            "isDraft": False,
            "labels": [],
            "changedFiles": 1,
            "title": "fix(core): sample",
        }
        pr_files = [{"filename": "app/main.py", "additions": 3, "deletions": 1}]

        def _drift_runner(cmd, **_kw):
            if "issues/10/comments" in " ".join(cmd):
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            raise AssertionError(f"should not clone on external drift: {cmd}")

        out_d, info_d = PR_AUTOFIX.attempt_bounded_autofix(
            repo="Acme/demo",
            pr_number=10,
            pr_meta=pr_meta,
            pr_files=pr_files,
            head_sha=sha,
            trigger="ci-failed",
            failure_context=drift_log,
            policy=policy,
            repo_root=REPO_ROOT,
            agy_bin="agy",
            gh_bot_path=REPO_ROOT / "scripts/gh_bot.py",
            dry_run=False,
            runner=_drift_runner,
        )
        self.assertEqual((out_d, info_d["reason"]), ("escalate", "external-golden-drift"))

        def _clone_to_runner(cmd, **_kw):
            s = " ".join(cmd)
            if "issues/10/comments" in s:
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            if " fetch " in s:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if " rev-parse " in s:
                return subprocess.CompletedProcess(cmd, 0, sha + "\n", "")
            if " clone " in s:
                raise subprocess.TimeoutExpired(cmd, PR_AUTOFIX.DEFAULT_GIT_CLONE_TIMEOUT_SEC)
            raise AssertionError(f"unexpected cmd: {cmd}")

        out_t, info_t = PR_AUTOFIX.attempt_bounded_autofix(
            repo="Acme/demo",
            pr_number=10,
            pr_meta=pr_meta,
            pr_files=pr_files,
            head_sha=sha,
            trigger="ci-failed",
            failure_context="FAILED (failures=1)",
            policy=policy,
            repo_root=REPO_ROOT,
            agy_bin="agy",
            gh_bot_path=REPO_ROOT / "scripts/gh_bot.py",
            dry_run=False,
            runner=_clone_to_runner,
        )
        self.assertEqual((out_t, info_t["reason"]), ("escalate", "autofix-error"))
        self.assertTrue(any("timed out after 240s" in b for b in info_t["blockers"]))

        orig = PR_REV._pr_autofix.attempt_bounded_autofix
        try:
            PR_REV._pr_autofix.attempt_bounded_autofix = lambda **_kw: (_ for _ in ()).throw(
                subprocess.TimeoutExpired(["git", "clone"], 90)
            )
            so, si = PR_REV._invoke_autofix_safe(repo="Acme/demo")
            self.assertEqual((so, si["reason"]), ("escalate", "autofix-error"))
        finally:
            PR_REV._pr_autofix.attempt_bounded_autofix = orig

    def test_status_card_sanitization_and_release_sync_readme_contract(self) -> None:
        sha = "e" * 40
        st = STATUS_CARD.make_initial_state(12, head_sha=sha)
        bad_path = "E:" + "\\PrivateWork\\secret.py"
        STATUS_CARD.apply_autopilot_end(
            st,
            {
                "status": "needs-human",
                "reason": 'x"]-->EVIL',
                "pr": 12,
                "head_sha": sha,
                "blockers": [f"err | <script> at {bad_path}"],
            },
            run_url="javascript:alert(1)",
        )
        md = STATUS_CARD.render_card_markdown(st)
        self.assertIn("<!-- pr-loop-card:v1:pr=12 -->", md)
        self.assertIn("PR Autopilot 自动化闭环状态", md)
        self.assertNotIn("javascript:", md)
        self.assertNotIn("<script>", md)
        self.assertNotIn(bad_path, md)
        self.assertIn("[local-path]", md)
        decoded = STATUS_CARD.decode_state(md, 12)
        self.assertIsNotNone(decoded)
        self.assertNotIn(bad_path, json.dumps(decoded, ensure_ascii=False))

        # Verify README.md + VERSION + CHANGELOG.md in this repo satisfy release_sync parsers
        ver = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
        self.assertTrue(RELEASE_SYNC.SEMVER_STRICT_RE.match(ver))
        readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        cl_info = RELEASE_SYNC.parse_changelog_structure((REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8"))
        self.assertEqual(cl_info.top_version, ver)
        badge_matches = list(RELEASE_SYNC.README_VERSION_BADGE_RE.finditer(readme_text))
        self.assertEqual(len(badge_matches), 1)
        self.assertEqual(badge_matches[0].group(1), ver)
        parsed = RELEASE_SYNC.parse_pr_title("feat(kit): 新增通用参数化支持")
        self.assertEqual(parsed.cc_type, "feat")
        self.assertTrue(callable(AUTO_REL.run_auto_release))
        self.assertTrue(callable(SYNC_LOCAL.sync_local_repo))
        self.assertTrue(callable(CLEANUP.cleanup_local_merged_branches))

    def test_out_of_tree_policy_and_verify_scripts_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ext_repo = Path(td) / "target_repo"
            custom_pol = ext_repo / ".custom" / "policy.json"
            custom_pol.parent.mkdir(parents=True)
            custom_pol.write_text(
                json.dumps({"release": {"verify_scripts": ["tools/check_a.py", "tests/check_b.py"]}}),
                encoding="utf-8",
            )
            self.assertEqual(
                RELEASE_SYNC._resolve_mandatory_check_scripts(ext_repo, policy_path=custom_pol),
                ("tools/check_a.py", "tests/check_b.py"),
            )
            prev = os.environ.get("AUTOPILOT_POLICY_PATH")
            try:
                os.environ["AUTOPILOT_POLICY_PATH"] = str(custom_pol)
                self.assertEqual(
                    RELEASE_SYNC._resolve_mandatory_check_scripts(ext_repo),
                    ("tools/check_a.py", "tests/check_b.py"),
                )
            finally:
                if prev is None:
                    os.environ.pop("AUTOPILOT_POLICY_PATH", None)
                else:
                    os.environ["AUTOPILOT_POLICY_PATH"] = prev

            # gh_bot refuses config stored inside an external --repo target
            bad_cfg = ext_repo / "gh-apps.json"
            bad_cfg.write_text("{}", encoding="utf-8")
            with self.assertRaises(ValueError):
                GH_BOT.assert_outside_repo(bad_cfg, repo_root=ext_repo)

    def test_p0_escalate_passes_configured_reviewer_role(self) -> None:
        sha = "f" * 40
        pr_overview = {
            "number": 19,
            "title": "feat(demo): fork change",
            "url": "https://github.com/Acme/demo/pull/19",
            "state": "OPEN",
            "isDraft": False,
            "headRefName": "feat/fork",
            "headRefOid": sha,
            "baseRefName": "main",
            "isCrossRepository": True,
            "author": {"login": "outsider"},
            "labels": [],
            "changedFiles": 1,
            "reviews": [],
        }
        base_pol = json.loads((REPO_ROOT / ".autopilot/policy.json").read_text(encoding="utf-8"))
        for configured_role, expected_role in (("custom-rev", "custom-rev"), ("", "reviewer")):
            pol = json.loads(json.dumps(base_pol))
            pol["repository"] = "Acme/demo"
            if configured_role:
                pol["review"]["reviewer_role"] = configured_role
            else:
                pol["review"].pop("reviewer_role", None)
            bot_cmds: list[list[str]] = []

            def _runner(cmd, **_kw):
                cmd_list = list(cmd)
                joined = " ".join(cmd_list)
                if "gh pr view" in joined:
                    return subprocess.CompletedProcess(cmd_list, 0, json.dumps(pr_overview), "")
                if "issues/19/comments" in joined:
                    return subprocess.CompletedProcess(cmd_list, 0, "[]", "")
                if "pr-comment" in cmd_list:
                    bot_cmds.append(cmd_list)
                    return subprocess.CompletedProcess(cmd_list, 0, '{"ok": true}', "")
                return subprocess.CompletedProcess(cmd_list, 0, "", "")

            rc, res = PR_REV.run_autopilot(repo="Acme/demo", policy=pol, pr_number=19, runner=_runner)
            self.assertEqual((rc, res["status"], res["reason"]), (0, "needs-human", "fork-pr"))
            self.assertEqual(len(bot_cmds), 1)
            as_idx = bot_cmds[0].index("--as")
            self.assertEqual(bot_cmds[0][as_idx + 1], expected_role)

    def test_p0_merge_gate_cli_honors_policy_bot_login_and_repo(self) -> None:
        sha = "b" * 40
        pol = json.loads((REPO_ROOT / ".autopilot/policy.json").read_text(encoding="utf-8"))
        pol["repository"] = "Acme/custom-repo"
        pol["review"]["bot_login"] = "acme-reviewer[bot]"
        pol_empty_repo = json.loads(json.dumps(pol))
        pol_empty_repo["repository"] = ""

        seen_repos: list[str] = []
        active_reviewer = ["pr-reviewer[bot]"]

        def _fake_pr_data(repo: str, _pr: int):
            seen_repos.append(repo)
            return (
                {
                    "state": "OPEN",
                    "isDraft": False,
                    "headRefOid": sha,
                    "mergeable": "MERGEABLE",
                    "mergeStateStatus": "CLEAN",
                    "reviews": [
                        {
                            "author": {"login": active_reviewer[0]},
                            "state": "APPROVED",
                            "commit": {"oid": sha},
                            "submittedAt": "2026-12-09T01:00:00Z",
                        }
                    ],
                    "statusCheckRollup": [
                        {
                            "__typename": "CheckRun",
                            "workflowName": "PR Check",
                            "name": "PR Gate (pr-gate)",
                            "status": "COMPLETED",
                            "conclusion": "SUCCESS",
                        }
                    ],
                },
                "",
            )

        orig = (
            MERGE_GATE.DEFAULT_REPO,
            MERGE_GATE.fetch_pr_data,
            MERGE_GATE.fetch_pr_guardrail_meta,
            MERGE_GATE.fetch_pr_files,
        )
        try:
            MERGE_GATE.DEFAULT_REPO = ""
            MERGE_GATE.fetch_pr_data = _fake_pr_data
            MERGE_GATE.fetch_pr_guardrail_meta = lambda _r, _p: (
                {"baseRefName": "main", "isCrossRepository": False, "labels": [], "changedFiles": 1},
                "",
            )
            MERGE_GATE.fetch_pr_files = lambda _r, _p: (
                [{"filename": "app/main.py", "additions": 2, "deletions": 1}],
                "",
            )
            with tempfile.TemporaryDirectory() as td:
                pol_path = Path(td) / "policy.json"
                pol_path.write_text(json.dumps(pol), encoding="utf-8")

                # Negative: legacy default reviewer must be rejected when policy specifies acme-reviewer[bot]
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc_bad = MERGE_GATE.main(["--pr", "7", "--policy", str(pol_path), "--json"])
                out_bad = json.loads(buf.getvalue())
                self.assertEqual(rc_bad, 1)
                self.assertFalse(out_bad["ok"])
                self.assertEqual(out_bad["repo"], "Acme/custom-repo")
                self.assertTrue(any("acme-reviewer[bot]" in b for b in out_bad["blockers"]))

                # Positive: configured reviewer passes without passing --repo explicitly
                active_reviewer[0] = "acme-reviewer[bot]"
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc_ok = MERGE_GATE.main(["--pr", "7", "--policy", str(pol_path), "--json"])
                out_ok = json.loads(buf.getvalue())
                self.assertEqual(rc_ok, 0)
                self.assertTrue(out_ok["ok"])
                self.assertEqual(seen_repos, ["Acme/custom-repo", "Acme/custom-repo"])

                # Negative: missing policy file fails closed
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc_miss = MERGE_GATE.main(["--pr", "7", "--policy", str(Path(td) / "missing.json"), "--json"])
                self.assertEqual(rc_miss, 1)
                self.assertTrue(any("failed to load policy" in b for b in json.loads(buf.getvalue())["blockers"]))

                # Negative: empty repo fails closed
                empty_path = Path(td) / "empty-repo.json"
                empty_path.write_text(json.dumps(pol_empty_repo), encoding="utf-8")
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc_norepo = MERGE_GATE.main(["--pr", "7", "--policy", str(empty_path), "--json"])
                self.assertEqual(rc_norepo, 1)
                self.assertTrue(any("missing repository" in b for b in json.loads(buf.getvalue())["blockers"]))
        finally:
            (
                MERGE_GATE.DEFAULT_REPO,
                MERGE_GATE.fetch_pr_data,
                MERGE_GATE.fetch_pr_guardrail_meta,
                MERGE_GATE.fetch_pr_files,
            ) = orig

    def test_release_sync_isolated_apply_and_reconcile(self) -> None:
        self.assertEqual(RELEASE_SYNC._resolve_mandatory_check_scripts(None), ())
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            RELEASE_SYNC.build_parser().parse_args(["apply", "--bare-cache", "x.git"])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src"
            remote_bare = root / "origin.git"
            src.mkdir()

            def _git(cwd: Path, *args: str) -> str:
                proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", check=False)
                self.assertEqual(proc.returncode, 0, f"git {args} failed: {proc.stderr or proc.stdout}")
                return proc.stdout.strip()

            _git(src, "init", "-b", "main")
            _git(src, "config", "user.name", "Test Bot")
            _git(src, "config", "user.email", "test-bot@example.com")
            (src / "VERSION").write_bytes(b"1.0.0\n")
            (src / "README.md").write_bytes(b"# Demo\n\nVersion: [VERSION](VERSION) (`1.0.0`)\n")
            (src / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [Unreleased]\n\n## [1.0.0] - 2026-12-09\n\n### Added\n- init\n")
            (src / ".autopilot").mkdir()
            (src / ".autopilot" / "policy.json").write_bytes(b'{"release": {"verify_scripts": ["check_ok.py"]}}\n')
            (src / "check_ok.py").write_bytes(b"print('ok')\n")
            _git(src, "add", ".")
            _git(src, "commit", "-m", "chore: init")
            _git(src, "tag", "v1.0.0")
            _git(root, "clone", "--bare", str(src), str(remote_bare))
            _git(src, "remote", "add", "origin", str(remote_bare))
            head_before = _git(src, "rev-parse", "HEAD")

            # auto_release_changelog validator & fallback notes integration
            enriched = AUTO_REL.attach_fallback_notes_if_empty({"pr": 1, "title": "fix(release): repair edge", "body": "", "date": "2026-12-09"})
            self.assertEqual(AUTO_REL.validate_release_spec(enriched), "")

            notes_file = root / "notes.json"
            notes_file.write_text(json.dumps({"Fixed": ["修复边界异常"]}), encoding="utf-8")

            # Non-push apply builds & runs verify_scripts in isolated worktree with zero residue
            rc, payload = RELEASE_SYNC._run_cli_internal([
                "apply", "--repo-dir", str(src), "--pr", "1",
                "--title", "fix(release): repair edge", "--notes-file", str(notes_file), "--date", "2026-12-09",
            ])
            self.assertEqual((rc, payload["ok"], payload["version"], payload["pushed"], payload["checks_run"]), (0, True, "1.0.1", False, ["check_ok.py"]))
            self.assertEqual(_git(src, "rev-parse", "HEAD"), head_before)
            self.assertEqual(_git(src, "for-each-ref", "refs/autopilot-release-tx/"), "")

            # --push executes real non-force atomic push to local bare remote
            rc_p, pay_p = RELEASE_SYNC._run_cli_internal([
                "apply", "--repo-dir", str(src), "--push", "--pr", "1",
                "--title", "fix(release): repair edge", "--notes-file", str(notes_file), "--date", "2026-12-09",
            ])
            self.assertEqual((rc_p, pay_p["ok"], pay_p["pushed"], pay_p["tag"]), (0, True, True, "v1.0.1"))
            self.assertEqual(_git(src, "rev-parse", "HEAD"), pay_p["commit_sha"])
            self.assertEqual((src / "VERSION").read_text(encoding="utf-8").strip(), "1.0.1")
            self.assertIn("v1.0.1", _git(remote_bare, "tag", "-l").splitlines())

            # --skip-archived returns noop for already-archived PR #1
            rc_n, pay_n = RELEASE_SYNC._run_cli_internal([
                "apply", "--repo-dir", str(src), "--skip-archived", "--pr", "1",
                "--title", "fix(release): repair edge", "--notes-file", str(notes_file), "--date", "2026-12-09",
            ])
            self.assertEqual((rc_n, pay_n["ok"], pay_n["noop"]), (0, True, True))

            # Negative: rejected when check script fails
            (src / "check_ok.py").write_bytes(b"import sys; sys.exit(2)\n")
            _git(src, "add", "check_ok.py")
            _git(src, "commit", "-m", "test: break check")
            with self.assertRaises(RELEASE_SYNC.ReleaseSyncError):
                RELEASE_SYNC._run_cli_internal([
                    "apply", "--repo-dir", str(src), "--pr", "2",
                    "--title", "feat(core): new", "--notes-file", str(notes_file), "--date", "2026-12-09",
                ])
            self.assertEqual(_git(src, "for-each-ref", "refs/autopilot-release-tx/"), "")

    def test_status_card_release_and_local_sync_lifecycle(self) -> None:
        sha = "a" * 40
        st = STATUS_CARD.make_initial_state(15, head_sha=sha)
        STATUS_CARD.apply_autopilot_end(st, {"status": "merged", "review_action": "submitted", "head_sha": sha})
        self.assertTrue(st["merged"])
        self.assertEqual(st["stages"]["merge_gate"]["state"], "ok")
        STATUS_CARD.apply_release_sync(st, 15, {"status": "released", "releases": [{"pr": 15, "tag": "v1.2.0", "date": "2026-12-09"}]}, remote_cleanup={"status": "deleted"}, has_local_sync=True)
        self.assertEqual(st["stages"]["release_sync"]["state"], "ok")
        self.assertEqual(st["stages"]["release_sync"]["node_sub"], "v1.2.0")
        STATUS_CARD.apply_local_sync(st, {"ok": True, "status": "cleaned", "sync_local": {"local_head": sha, "local_version": "1.2.0"}, "removed": [{"branch": "feat/x"}], "skipped": [], "warnings": []}, head_branch="feat/x")
        self.assertEqual(st["stages"]["local_sync"]["state"], "ok")
        self.assertEqual(st["headline_state"], "ok")
        # Late non-merge event must not regress merged card
        self.assertFalse(STATUS_CARD.apply_autopilot_end(st, {"status": "needs-human", "reason": "ci-failed", "head_sha": sha, "blockers": ["late"]}))
        md = STATUS_CARD.render_card_markdown(st)
        self.assertIn("v1.2.0", md)
        self.assertEqual(STATUS_CARD.decode_state(md, 15)["headline_state"], "ok")

    def test_speed_and_accuracy_optimizations(self) -> None:
        # 1) pr-autopilot.yml sets queue: max so 3+ concurrent PRs don't drop waiting runs
        ap_wf = (REPO_ROOT / "templates/.github/workflows/pr-autopilot.yml").read_text(encoding="utf-8")
        self.assertIn("queue: max", ap_wf)

        # 2) validate_review_payload rejects hallucinated line numbers exceeding actual file length
        policy = json.loads((REPO_ROOT / ".autopilot/policy.json").read_text(encoding="utf-8"))
        out_of_range, errs = PR_REV.validate_review_payload(
            {
                "verdict": "REQUEST_CHANGES",
                "summary": "line check",
                "blocking_findings": [
                    {
                        "severity": "P0",
                        "category": "runtime_crash",
                        "path": "VERSION",
                        "line": 999,
                        "title": "oob",
                        "evidence": "e",
                        "repro_input": "r",
                        "minimal_fix": "m",
                    }
                ],
                "advisory_notes": [],
            },
            repo_root=REPO_ROOT,
            changed_files=["VERSION"],
            blocking_categories=policy["review"]["blocking_categories"],
            block_severities=["P0"],
        )
        self.assertIsNone(out_of_range)
        self.assertTrue(any("exceeds line count" in e for e in errs))

        # Deleted file in diff (absent from snapshot) still allows line >= 1
        ok_deleted, del_errs = PR_REV.validate_review_payload(
            {
                "verdict": "REQUEST_CHANGES",
                "summary": "deleted file",
                "blocking_findings": [
                    {
                        "severity": "P0",
                        "category": "runtime_crash",
                        "path": "removed/old.py",
                        "line": 12,
                        "title": "removed caller",
                        "evidence": "e",
                        "repro_input": "r",
                        "minimal_fix": "m",
                    }
                ],
                "advisory_notes": [],
            },
            repo_root=REPO_ROOT,
            changed_files=["removed/old.py"],
            blocking_categories=policy["review"]["blocking_categories"],
            block_severities=["P0"],
        )
        self.assertIsNotNone(ok_deleted)
        self.assertEqual(del_errs, [])

        # 3) _truncate_utf8_lines cuts cleanly at newline boundary
        raw = ("line1-中文\n" * 200).encode("utf-8")
        trunc_txt, is_trunc = PR_REV._truncate_utf8_lines(raw, 1024, "diff")
        self.assertTrue(is_trunc)
        self.assertNotIn("\ufffd", trunc_txt)
        body_part = trunc_txt.split("\n... [diff truncated", 1)[0]
        self.assertTrue(body_part.endswith("line1-中文\n"))

        # 4) block_labels (hold/wip) short-circuit BEFORE invoking git archive or AI review
        sha = "1" * 40
        hold_overview = {
            "number": 33,
            "title": "feat(x): wip work",
            "url": "https://github.com/Acme/demo/pull/33",
            "state": "OPEN",
            "isDraft": False,
            "headRefName": "feat/wip",
            "headRefOid": sha,
            "baseRefName": "main",
            "isCrossRepository": False,
            "author": {"login": "pr-coder[bot]"},
            "labels": [{"name": "hold"}],
            "changedFiles": 1,
            "reviews": [],
        }
        calls: list[str] = []

        def _hold_runner(cmd, **_kw):
            s = " ".join(cmd)
            calls.append(s)
            if "gh pr view" in s:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(hold_overview), "")
            raise AssertionError(f"should not invoke downstream commands for held PR: {cmd}")

        rc_h, res_h = PR_REV.run_autopilot(repo="Acme/demo", policy=policy, pr_number=33, runner=_hold_runner)
        self.assertEqual((rc_h, res_h["status"]), (0, "skipped"))
        self.assertIn("blocked by label(s): hold", res_h["reason"])
        self.assertEqual(len(calls), 1)

        # 5) _fetch_merge_gate_with_retry waits for freshly-submitted review propagation
        attempts = [0]

        def _lagging_fetch(_repo: str, _pr: int):
            attempts[0] += 1
            revs = [] if attempts[0] == 1 else [
                {"author": {"login": "pr-reviewer[bot]"}, "state": "APPROVED", "commit": {"oid": sha}, "submittedAt": "2026-12-09T01:00:00Z"}
            ]
            return {"headRefOid": sha, "mergeable": "MERGEABLE", "reviews": revs}, ""

        slept: list[float] = []
        data_r, err_r = PR_REV._fetch_merge_gate_with_retry(
            "Acme/demo",
            33,
            expected_review_head=sha,
            required_bot_login="pr-reviewer[bot]",
            fetch_fn=_lagging_fetch,
            sleep_fn=slept.append,
        )
        self.assertEqual((attempts[0], len(slept), err_r), (2, 1, ""))
        self.assertEqual(len(data_r["reviews"]), 1)

        # 6) merge_gate.main skips second gh pr view when fetch_pr_data returns full fields
        full_pr = {
            "state": "OPEN",
            "isDraft": False,
            "headRefOid": sha,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "baseRefName": "main",
            "isCrossRepository": False,
            "labels": [],
            "changedFiles": 1,
            "reviews": [{"author": {"login": "pr-reviewer[bot]"}, "state": "APPROVED", "commit": {"oid": sha}, "submittedAt": "2026-12-09T01:00:00Z"}],
            "statusCheckRollup": [{"__typename": "CheckRun", "workflowName": "PR Check", "name": "PR Gate (pr-gate)", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        }
        orig_mg = (MERGE_GATE.fetch_pr_data, MERGE_GATE.fetch_pr_guardrail_meta, MERGE_GATE.fetch_pr_files)
        try:
            MERGE_GATE.fetch_pr_data = lambda _r, _p: (full_pr, "")
            MERGE_GATE.fetch_pr_guardrail_meta = lambda _r, _p: (_ for _ in ()).throw(AssertionError("redundant call"))
            MERGE_GATE.fetch_pr_files = lambda _r, _p: ([{"filename": "app/a.py", "additions": 1, "deletions": 0}], "")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_mg = MERGE_GATE.main(["--pr", "5", "--policy", str(REPO_ROOT / ".autopilot/policy.json"), "--json"])
            self.assertEqual(rc_mg, 0)
            self.assertTrue(json.loads(buf.getvalue())["ok"])
        finally:
            MERGE_GATE.fetch_pr_data, MERGE_GATE.fetch_pr_guardrail_meta, MERGE_GATE.fetch_pr_files = orig_mg

        # 7) _pr_autofix uses forced '+' refspec so force-pushed PR branches fetch cleanly
        fetch_cmds: list[list[str]] = []

        def _force_fetch_runner(cmd, **_kw):
            s = " ".join(cmd)
            if "issues/10/comments" in s:
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            if " fetch " in s:
                fetch_cmds.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if " rev-parse " in s:
                return subprocess.CompletedProcess(cmd, 0, "9" * 40 + "\n", "")
            raise AssertionError(f"unexpected cmd: {cmd}")

        out_f, _ = PR_AUTOFIX.attempt_bounded_autofix(
            repo="Acme/demo",
            pr_number=10,
            pr_meta={"baseRefName": "main", "headRefName": "feat/rebased", "headRefOid": sha, "isCrossRepository": False, "labels": [], "changedFiles": 1, "title": "fix: x"},
            pr_files=[{"filename": "app/x.py", "additions": 1, "deletions": 0}],
            head_sha=sha,
            trigger="ci-failed",
            failure_context="FAILED (failures=1)",
            policy=policy,
            repo_root=REPO_ROOT,
            agy_bin="agy",
            gh_bot_path=REPO_ROOT / "scripts/gh_bot.py",
            runner=_force_fetch_runner,
        )
        self.assertEqual(out_f, "superseded")
        self.assertIn("+refs/heads/feat/rebased:refs/remotes/origin/feat/rebased", fetch_cmds[0])

        # 8) auto_release_changelog exempts chore(release): PRs in automatic mode & defaults auto_since_pr=1
        self.assertEqual(AUTO_REL.DEFAULT_AUTO_SINCE_PR, 1)
        rel_pr_ev = {
            "pull_request": {
                "number": 2,
                "title": "chore(release): v1.2.0",
                "merged": True,
                "merged_at": "2026-12-09T02:00:00Z",
                "base": {"ref": "main"},
                "labels": [],
                "body": "",
            }
        }
        rc_rel, res_rel = AUTO_REL.run_auto_release(
            repo_root=REPO_ROOT,
            policy_path=REPO_ROOT / ".autopilot/policy.json",
            event_data=rel_pr_ev,
            token="",
        )
        self.assertEqual((rc_rel, res_rel["status"], res_rel["reason"]), (0, "skipped", "release-pr-exempt"))
        selected = AUTO_REL.select_unarchived_merged_prs([rel_pr_ev["pull_request"]], set(), min_pr=1)
        self.assertEqual(selected, [])

        # 9) pr_status_card handles single-job verify, settles external-golden-drift & result=None
        st_card = STATUS_CARD.make_initial_state(8, head_sha=sha, max_autofix_rounds=3)
        STATUS_CARD.apply_pr_check(st_card, head_sha=sha, linux_result="success", win_result="")
        self.assertEqual(st_card["stages"]["pr_check"]["state"], "ok")
        self.assertNotIn("windows-smoke", st_card["stages"]["pr_check"]["detail"])
        STATUS_CARD.apply_autopilot_start(st_card, head_sha=sha, pr_check_conclusion="failure")
        self.assertEqual(st_card["stages"]["autofix"]["state"], "run")
        STATUS_CARD.apply_autopilot_end(st_card, {"status": "needs-human", "reason": "external-golden-drift", "head_sha": sha, "blockers": ["drift"]})
        self.assertEqual(st_card["stages"]["autofix"]["state"], "skip")
        STATUS_CARD.apply_autopilot_start(st_card, head_sha=sha, pr_check_conclusion="success")
        STATUS_CARD.apply_autopilot_end(st_card, None, exit_code=1)
        self.assertEqual(st_card["stages"]["ai_review"]["state"], "fail")

        # 10) Prompt is domain-agnostic (no leaked BMS/firmware text) & default block severity is P0 only
        self.assertEqual(PR_REV.DEFAULT_BLOCK_SEVERITIES, ("P0",))
        prompt = PR_REV.build_review_prompt({"number": 1, "title": "fix: a", "headRefOid": sha, "baseRefName": "main"}, "", ["a.py"], "+x", policy)
        self.assertNotIn("BMS", prompt)
        self.assertNotIn("firmware", prompt)

        # 11) Single git-dir check in sync_local / cleanup_merged_branches detects in-progress ops accurately
        self.assertEqual(SYNC_LOCAL._detect_in_progress_ops(REPO_ROOT), [])
        self.assertEqual(CLEANUP._has_in_progress_ops(REPO_ROOT), [])
        with tempfile.TemporaryDirectory() as td_op:
            op_repo = Path(td_op)
            subprocess.run(["git", "init", "-q"], cwd=str(op_repo), check=True)
            (op_repo / ".git" / "MERGE_HEAD").write_text(sha + "\n", encoding="utf-8")
            self.assertEqual(SYNC_LOCAL._detect_in_progress_ops(op_repo), ["MERGE_HEAD"])
            self.assertEqual(CLEANUP._has_in_progress_ops(op_repo), ["MERGE_HEAD"])

        # 12) cleanup_merged_branches still executes sync_local when auto_cleanup_merged_branches=false
        with tempfile.TemporaryDirectory() as td:
            pol_nc = Path(td) / "pol.json"
            pol_nc.write_text(json.dumps({"repository": "Anc9/pr-autopilot-kit", "default_branch": "main", "release": {"auto_cleanup_merged_branches": False}}), encoding="utf-8")
            synced = []
            rc_nc, res_nc = CLEANUP.cleanup_local_merged_branches(
                local_repo=REPO_ROOT,
                policy_path=pol_nc,
                run_sync_local=True,
                token="",
                sync_fn=lambda repo, **_kw: (synced.append(repo) or {"ok": True, "sync_mode": "ff-only-pull", "local_version": "1.1.0", "local_head": sha, "message": "ok"}),
            )
            self.assertEqual((rc_nc, res_nc["status"], len(synced)), (0, "synced-only", 1))

    def test_parallel_autopilot_template_and_merge_base_race_retry(self) -> None:
        from unittest import mock

        ap_wf = (REPO_ROOT / "templates/.github/workflows/pr-autopilot.yml").read_text(encoding="utf-8")
        self.assertNotIn("\nconcurrency:\n", ap_wf)
        self.assertIn("\n    concurrency:\n", ap_wf)
        self.assertNotIn("pr-autopilot-main", ap_wf)
        self.assertIn("github.event.workflow_run.pull_requests[0].number", ap_wf)
        self.assertIn("github.event.workflow_run.head_branch", ap_wf)
        self.assertIn("cancel-in-progress: false", ap_wf)
        self.assertIn("queue: max", ap_wf)
        self.assertIn("conclusion != 'cancelled'", ap_wf)
        self.assertIn("conclusion != 'skipped'", ap_wf)

        sha = "d" * 40
        sleeps: list[float] = []
        seq = iter([
            subprocess.CompletedProcess(["gh"], 1, "", "GraphQL: Base branch was modified. Review and try the merge again."),
            subprocess.CompletedProcess(["gh"], 0, "Merged PR #12", ""),
        ])
        with mock.patch.object(MERGE_GATE.subprocess, "run", side_effect=lambda *_a, **_kw: next(seq)) as m_run:
            ok, msg = MERGE_GATE.execute_squash_merge("Acme/demo", 12, sha, max_attempts=3, backoff_sec=1.5, sleep_fn=sleeps.append)
        self.assertTrue(ok)
        self.assertEqual(msg, "Merged PR #12")
        self.assertEqual(m_run.call_count, 2)
        self.assertEqual(sleeps, [1.5])
        self.assertIn("--match-head-commit", m_run.call_args_list[0].args[0])

        for fatal_err in ("Head branch was modified", "Pull request is not mergeable"):
            sleeps.clear()
            with mock.patch.object(MERGE_GATE.subprocess, "run", return_value=subprocess.CompletedProcess(["gh"], 1, "", fatal_err)) as m_run:
                ok, msg = MERGE_GATE.execute_squash_merge("Acme/demo", 12, sha, max_attempts=3, backoff_sec=1.0, sleep_fn=sleeps.append)
            self.assertFalse(ok)
            self.assertIn(fatal_err, msg)
            self.assertEqual(m_run.call_count, 1)
            self.assertEqual(sleeps, [])

        sleeps.clear()
        with mock.patch.object(MERGE_GATE.subprocess, "run", return_value=subprocess.CompletedProcess(["gh"], 1, "", "Base branch was modified.")) as m_run:
            ok, msg = MERGE_GATE.execute_squash_merge("Acme/demo", 12, sha, max_attempts=3, backoff_sec=2.0, sleep_fn=sleeps.append)
        self.assertFalse(ok)
        self.assertIn("Base branch was modified", msg)
        self.assertEqual(m_run.call_count, 3)
        self.assertEqual(sleeps, [2.0, 4.0])

    def test_autofix_surfaces_agy_summary_on_no_file_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wd = Path(td)
            ok_payload = json.dumps({
                "status": "SUCCESS",
                "num_turns": 3,
                "duration_seconds": 42.34,
                "conversation_id": "cid-123",
                "response": "\x1b[31mSkipped\x1b[0m:\nrequires human choice. " + ("x" * 750) + " TAIL_BLOCKER",
            })
            seen_settings: list[dict] = []
            seen_cmds: list[list[str]] = []

            def _capture_ok(cmd, **_kw):
                c = list(cmd)
                seen_cmds.append(c)
                idx = c.index("--settings")
                seen_settings.append(json.loads(Path(c[idx + 1]).read_text(encoding="utf-8")))
                return subprocess.CompletedProcess(cmd, 0, ok_payload, "hook warn\n")

            ok, diag = PR_AUTOFIX.run_agy_fix("agy", "fix", work_dir=wd, model="m", effort="medium", runner=_capture_ok)
            self.assertTrue(ok)
            self.assertEqual(seen_settings, [{"permissions": {"deny": ["command(*)", "mcp(*)", "read_url(*)", "execute_url(*)", "download_url(*)"]}}])
            self.assertIn("--no-server", seen_cmds[0])
            for needle in ("status=SUCCESS", "turns=3", "duration=42.3s", "cid=cid-123", "Skipped: requires human choice.", " ... ", "TAIL_BLOCKER", "stderr=hook warn"):
                self.assertIn(needle, diag)
            self.assertNotIn("\x1b[", diag)

            denied_payload = json.dumps({"status": "SUCCESS", "num_turns": 1, "denied_actions": [{"action": "mcp", "display_name": "McpTool"}], "response": ""})
            retry_calls = {"n": 0}

            def _retry_denied_then_ok(cmd, **_kw):
                retry_calls["n"] += 1
                if retry_calls["n"] == 1:
                    return subprocess.CompletedProcess(cmd, 0, denied_payload, "auto-denied")
                return subprocess.CompletedProcess(cmd, 0, ok_payload, "")

            with contextlib.redirect_stderr(io.StringIO()):
                rk_ok, rk_diag = PR_AUTOFIX.run_agy_fix("agy", "fix", work_dir=wd, model="m", effort="medium", runner=_retry_denied_then_ok)
            self.assertTrue(rk_ok)
            self.assertEqual(retry_calls["n"], 2)
            self.assertIn("cid=cid-123", rk_diag)

            with contextlib.redirect_stderr(io.StringIO()):
                dn_ok, dn_diag = PR_AUTOFIX.run_agy_fix(
                    "agy", "fix", work_dir=wd, model="m", effort="medium",
                    runner=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, denied_payload, "auto-denied"),
                )
            self.assertTrue(dn_ok)
            self.assertIn("denied=[mcp:McpTool]", dn_diag)
            self.assertIn("response=(empty)", dn_diag)

            bad_ok, bad_msg = PR_AUTOFIX.run_agy_fix(
                "agy", "fix", work_dir=wd, model="m", effort="medium",
                runner=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, json.dumps({"status": "FAILED", "num_turns": 1, "response": "sandbox denied"}), ""),
            )
            self.assertFalse(bad_ok)
            self.assertIn("status=FAILED", bad_msg)
            self.assertIn("sandbox denied", bad_msg)

            nj_ok, nj_diag = PR_AUTOFIX.run_agy_fix(
                "agy", "fix", work_dir=wd, model="m", effort="medium",
                runner=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, "plain text line", "err line"),
            )
            self.assertTrue(nj_ok)
            self.assertIn("non-json stdout=plain text line", nj_diag)
            self.assertIn("stderr=err line", nj_diag)

            em_ok, em_diag = PR_AUTOFIX.run_agy_fix(
                "agy", "fix", work_dir=wd, model="m", effort="medium",
                runner=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, "", "only stderr"),
            )
            self.assertTrue(em_ok)
            self.assertEqual(em_diag, "empty stdout, stderr=only stderr")

        # End-to-end attempt_bounded_autofix surfaces summary in blockers & stderr when workspace stays clean
        policy = json.loads((REPO_ROOT / ".autopilot/policy.json").read_text(encoding="utf-8"))
        sha = "c" * 40
        agy_json = json.dumps({"status": "SUCCESS", "num_turns": 2, "duration_seconds": 12.5, "conversation_id": "cid-noop", "response": "Could not apply safely without protected file edit."})

        def _noop_runner(cmd, **_kw):
            s = " ".join(cmd)
            if "issues/21/comments" in s:
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            if " rev-parse " in s:
                return subprocess.CompletedProcess(cmd, 0, sha + "\n", "")
            if cmd[0] == "agy":
                return subprocess.CompletedProcess(cmd, 0, agy_json, "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            outcome, info = PR_AUTOFIX.attempt_bounded_autofix(
                repo="Acme/demo",
                pr_number=21,
                pr_meta={"baseRefName": "main", "headRefName": "fix/noop", "headRefOid": sha, "isCrossRepository": False, "labels": [], "changedFiles": 1, "title": "fix: noop"},
                pr_files=[{"filename": "app/main.py", "additions": 1, "deletions": 0}],
                head_sha=sha,
                trigger="ci-failed",
                failure_context="FAILED (failures=1)",
                policy=policy,
                repo_root=REPO_ROOT,
                agy_bin="agy",
                gh_bot_path=REPO_ROOT / "scripts/gh_bot.py",
                runner=_noop_runner,
            )
        self.assertEqual((outcome, info["reason"]), ("escalate", "autofix-rejected"))
        self.assertTrue(any("no file changes" in b for b in info["blockers"]))
        self.assertTrue(any("cid=cid-noop" in b and "protected file edit" in b for b in info["blockers"]))
        self.assertIn("cid=cid-noop", err_buf.getvalue())

    def test_ready_to_merge_distinguished_from_needs_human(self) -> None:
        from unittest import mock

        policy = json.loads((REPO_ROOT / ".autopilot/policy.json").read_text(encoding="utf-8"))
        meta_ok = {"baseRefName": "main", "isCrossRepository": False, "labels": [], "changedFiles": 1}
        prot_files = [{"filename": ".github/workflows/ci.yml", "additions": 2, "deletions": 1}]
        norm_files = [{"filename": "app/demo.py", "additions": 2, "deletions": 1}]

        g_prot = MERGE_GATE.evaluate_auto_merge_guardrails(meta_ok, prot_files, policy)
        self.assertFalse(g_prot["ok"])
        self.assertTrue(g_prot["manual_merge_only"])
        self.assertEqual(g_prot["ready_to_merge_label"], "ready-to-merge")

        pol_disabled = json.loads(json.dumps(policy))
        pol_disabled["merge_gate"]["auto_merge"]["enabled"] = False
        g_dis = MERGE_GATE.evaluate_auto_merge_guardrails(meta_ok, norm_files, pol_disabled)
        self.assertFalse(g_dis["ok"])
        self.assertTrue(g_dis["manual_merge_only"])

        pol_cap = json.loads(json.dumps(policy))
        pol_cap["merge_gate"]["auto_merge"]["max_changed_files"] = 1
        g_cap = MERGE_GATE.evaluate_auto_merge_guardrails({**meta_ok, "changedFiles": 2}, [*norm_files, {"filename": "app/b.py", "additions": 1, "deletions": 0}], pol_cap)
        self.assertFalse(g_cap["ok"])
        self.assertTrue(g_cap["manual_merge_only"])

        # Hard blockers (fork, hold label, or mixed with protected path) must stay manual_merge_only=False
        self.assertFalse(MERGE_GATE.evaluate_auto_merge_guardrails({**meta_ok, "isCrossRepository": True}, prot_files, policy)["manual_merge_only"])
        self.assertFalse(MERGE_GATE.evaluate_auto_merge_guardrails({**meta_ok, "labels": [{"name": "hold"}]}, prot_files, policy)["manual_merge_only"])
        pol_empty = json.loads(json.dumps(policy))
        pol_empty["merge_gate"]["auto_merge"]["protected_paths"] = []
        self.assertFalse(MERGE_GATE.evaluate_auto_merge_guardrails(meta_ok, norm_files, pol_empty)["manual_merge_only"])

        # run_autopilot: gate passed + protected path only -> ready-to-merge (adds green label, clears stale needs-human)
        sha = "e" * 40
        bot = policy["review"]["bot_login"]
        base_pr = {
            "number": 88,
            "title": "fix(ci): isolate creds",
            "url": "https://github.com/Acme/demo/pull/88",
            "state": "OPEN",
            "isDraft": False,
            "headRefName": "fix/creds",
            "headRefOid": sha,
            "baseRefName": "main",
            "isCrossRepository": False,
            "author": {"login": "Acme"},
            "labels": [{"name": "needs-human"}],
            "changedFiles": 1,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "reviews": [{"author": {"login": bot}, "state": "APPROVED", "commit": {"oid": sha}, "submittedAt": "2026-12-09T07:00:00Z"}],
            "statusCheckRollup": [{"__typename": "CheckRun", "workflowName": "PR Check", "name": "PR Gate (pr-gate)", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        }
        cmds: list[list[str]] = []
        posted_bodies: list[str] = []

        def _fake_runner(cmd, **_kw):
            c = list(cmd)
            cmds.append(c)
            if "--body-file" in c:
                posted_bodies.append(Path(c[c.index("--body-file") + 1]).read_text(encoding="utf-8"))
            if c[:3] == ["gh", "pr", "view"]:
                return subprocess.CompletedProcess(c, 0, json.dumps(base_pr), "")
            if "issues/88/comments" in " ".join(c):
                return subprocess.CompletedProcess(c, 0, "[]", "")
            return subprocess.CompletedProcess(c, 0, "", "")

        with mock.patch.object(PR_REV.merge_gate, "fetch_pr_data", return_value=(base_pr, "")), \
             mock.patch.object(PR_REV.merge_gate, "fetch_pr_files", return_value=(prot_files, "")):
            rc, res = PR_REV.run_autopilot(repo="Acme/demo", policy=policy, repo_root=REPO_ROOT, pr_number=88, runner=_fake_runner, sleep_fn=lambda _s: None)
        self.assertEqual((rc, res["status"], res.get("reason")), (0, "ready-to-merge", "protected-path-confirm"), res)
        self.assertTrue(any(c[:4] == ["gh", "label", "create", "ready-to-merge"] and "0E8A16" in c for c in cmds))
        self.assertTrue(any("--add-label" in c and "ready-to-merge" in c for c in cmds))
        self.assertTrue(any("--remove-label" in c and "needs-human" in c for c in cmds))
        self.assertTrue(any("已就绪待合入" in b and "直接点击 Merge" in b for b in posted_bodies))

        # run_autopilot: gate NOT passed (CONFLICTING) + protected path -> stays needs-human and strips stale ready-to-merge
        dirty_pr = {**base_pr, "labels": [{"name": "ready-to-merge"}], "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}
        cmds.clear()
        with mock.patch.object(PR_REV.merge_gate, "fetch_pr_data", return_value=(dirty_pr, "")), \
             mock.patch.object(PR_REV.merge_gate, "fetch_pr_files", return_value=(prot_files, "")):
            rc2, res2 = PR_REV.run_autopilot(repo="Acme/demo", policy=policy, repo_root=REPO_ROOT, pr_number=88, runner=_fake_runner, sleep_fn=lambda _s: None)
        self.assertEqual((rc2, res2["status"], res2.get("reason")), (0, "needs-human", "guardrail-blocked"), res2)
        self.assertTrue(any("--add-label" in c and "needs-human" in c for c in cmds))
        self.assertTrue(any("--remove-label" in c and "ready-to-merge" in c for c in cmds))

        # Status card rendering, persistence round-trip, and transition after manual merge
        st = STATUS_CARD.make_initial_state(88, head_sha=sha)
        STATUS_CARD.apply_pr_check(st, head_sha=sha, linux_result="success", win_result="success")
        STATUS_CARD.apply_autopilot_end(st, res)
        self.assertEqual(st["headline_state"], "ready")
        self.assertIn("等待点击合入", st["headline"])
        self.assertEqual(st["stages"]["merge_gate"]["state"], "ready")
        self.assertEqual(st["stages"]["merge_gate"]["badge"], "待点合入")
        md = STATUS_CARD.render_card_markdown(st)
        self.assertIn("**待确认项**", md)
        self.assertNotIn("**阻断摘要**", md)
        self.assertNotIn("需人工介入", md)
        self.assertEqual(STATUS_CARD.decode_state(md, 88)["headline_state"], "ready")
        STATUS_CARD.apply_release_sync(st, 88, {"status": "ok", "releases": [{"pr": 88, "tag": "v2.31.0"}]})
        self.assertEqual(st["stages"]["merge_gate"]["state"], "ok")
        self.assertEqual(st["stages"]["merge_gate"]["badge"], "已合入")

    def test_default_run_uses_create_no_window_only_for_agy(self) -> None:
        from unittest import mock

        for agy_cmd in (["agy", "--help"], [r"C:\Tools\bin\agy.exe", "--print=hi"], ["AGY.CMD", "--help"]):
            self.assertEqual(PR_REV._win_spawn_kwargs(agy_cmd), PR_REV._WIN_CREATE_NO_WINDOW, agy_cmd)
        for other_cmd in (["git", "status"], [r"C:\Python\python.exe", "-V"], ["gh", "pr", "view"], ["agy.py"]):
            self.assertEqual(PR_REV._win_spawn_kwargs(other_cmd), PR_REV._WIN_NO_WINDOW, other_cmd)
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            self.assertEqual(PR_REV._WIN_CREATE_NO_WINDOW.get("creationflags"), subprocess.CREATE_NO_WINDOW)
            self.assertNotIn("creationflags", PR_REV._WIN_NO_WINDOW)

        seen_kwargs: list[dict] = []
        seen_hidden: list[list[str]] = []

        def _fake_subproc_run(argv, **kw):
            seen_kwargs.append(kw)
            return subprocess.CompletedProcess(argv, 0, "", "")

        def _fake_hidden_ok(argv, **_kw):
            seen_hidden.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "hidden", "")

        with (
            mock.patch.object(PR_REV, "_run_win_hidden_desktop", side_effect=_fake_hidden_ok),
            mock.patch.object(PR_REV.subprocess, "run", side_effect=_fake_subproc_run),
        ):
            r_agy = PR_REV._default_run([r"C:\Tools\bin\agy.exe", "--help"])
            PR_REV._default_run(["git", "rev-parse", "HEAD"])
        if os.name == "nt":
            self.assertEqual(seen_hidden, [[r"C:\Tools\bin\agy.exe", "--help"]])
            self.assertEqual(r_agy.stdout, "hidden")
            self.assertEqual(len(seen_kwargs), 1)
            self.assertNotIn("creationflags", seen_kwargs[0])
            # Fallback to CREATE_NO_WINDOW when hidden desktop cannot be created
            seen_kwargs.clear()
            with (
                mock.patch.object(PR_REV, "_run_win_hidden_desktop", return_value=None),
                mock.patch.object(PR_REV.subprocess, "run", side_effect=_fake_subproc_run),
            ):
                PR_REV._default_run([r"C:\Tools\bin\agy.exe", "--help"])
            self.assertEqual(seen_kwargs[0].get("creationflags"), subprocess.CREATE_NO_WINDOW)
        elif hasattr(subprocess, "CREATE_NO_WINDOW"):
            self.assertEqual(seen_kwargs[0].get("creationflags"), subprocess.CREATE_NO_WINDOW)
            self.assertNotIn("creationflags", seen_kwargs[1])

        if os.name == "nt":
            import ctypes
            from ctypes import wintypes as wt

            u32 = ctypes.WinDLL("user32", use_last_error=True)
            wnd_proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

            def _visible_consoles() -> set[int]:
                found: set[int] = set()

                def _cb(hwnd, _lp):
                    if u32.IsWindowVisible(hwnd):
                        cls = ctypes.create_unicode_buffer(64)
                        u32.GetClassNameW(hwnd, cls, 64)
                        if cls.value == "ConsoleWindowClass":
                            found.add(int(hwnd))
                    return True

                u32.EnumWindows(wnd_proc(_cb), 0)
                return found

            probe_script = (
                "import ctypes, ctypes.wintypes as wt, json, os, subprocess, sys\n"
                "def _desk():\n"
                "    u, k = ctypes.WinDLL('user32'), ctypes.WinDLL('kernel32')\n"
                "    u.GetThreadDesktop.restype = wt.HANDLE\n"
                "    u.GetUserObjectInformationW.argtypes = [wt.HANDLE, ctypes.c_int, wt.LPVOID, wt.DWORD, ctypes.POINTER(wt.DWORD)]\n"
                "    b, n = ctypes.create_unicode_buffer(256), wt.DWORD(0)\n"
                "    u.GetUserObjectInformationW(u.GetThreadDesktop(k.GetCurrentThreadId()), 2, b, ctypes.sizeof(b), ctypes.byref(n))\n"
                "    return b.value\n"
                "if '--grandchild' in sys.argv:\n"
                "    import time; time.sleep(0.15); print(_desk()); sys.exit(0)\n"
                "gc = subprocess.check_output([sys.executable, '-X', 'utf8', '-B', '-c', sys.argv[1], '--grandchild'], "
                "creationflags=subprocess.CREATE_NEW_CONSOLE, text=True, encoding='utf-8').strip()\n"
                "sys.stdout.write(json.dumps({'desk': _desk(), 'grandchild_desk': gc, 'stdin': sys.stdin.read(), 'cwd': os.getcwd()}, ensure_ascii=False))\n"
                "sys.stderr.write('告警日志-测试\\n')\n"
                "sys.exit(7)\n"
            )
            before_vis = _visible_consoles()
            res = PR_REV._run_win_hidden_desktop(
                [sys.executable, "-X", "utf8", "-B", "-c", probe_script, probe_script],
                cwd=REPO_ROOT / "scripts",
                input_text="中文输入-ok",
                timeout=20,
            )
            self.assertIsNotNone(res)
            self.assertEqual(res.returncode, 7, res.stderr)
            payload = json.loads(res.stdout)
            self.assertEqual(payload["desk"], PR_REV._WIN_HIDDEN_DESKTOP)
            self.assertEqual(payload["grandchild_desk"], PR_REV._WIN_HIDDEN_DESKTOP)
            self.assertEqual(payload["stdin"], "中文输入-ok")
            self.assertEqual(Path(payload["cwd"]).resolve(), (REPO_ROOT / "scripts").resolve())
            self.assertEqual(res.stderr, "告警日志-测试\n")
            self.assertEqual(_visible_consoles() - before_vis, set())

            with self.assertRaises(subprocess.TimeoutExpired):
                PR_REV._run_win_hidden_desktop(
                    [sys.executable, "-X", "utf8", "-B", "-c", "import time; time.sleep(10)"],
                    timeout=0.3,
                )

    def test_gh_bot_push_clears_inherited_http_extraheader(self) -> None:
        import argparse
        from unittest import mock

        self.assertEqual(
            GH_BOT._extraheader_reset_args("https://github.com/Acme/demo.git"),
            [
                "-c", "http.extraheader=",
                "-c", "http.https://github.com/.extraheader=",
                "-c", "http.https://github.com.extraheader=",
            ],
        )
        self.assertEqual(
            GH_BOT._extraheader_reset_args("https://ghe.example.com:8443/Acme/demo.git"),
            [
                "-c", "http.extraheader=",
                "-c", "http.https://ghe.example.com:8443/.extraheader=",
                "-c", "http.https://ghe.example.com:8443.extraheader=",
            ],
        )
        self.assertEqual(GH_BOT._extraheader_reset_args("C:/bare/origin.git"), ["-c", "http.extraheader="])

        captured: list[list[str]] = []
        cfg = {
            "owner": "Acme",
            "repo": "demo",
            "bots": {"coder": {"login": "acme-coder[bot]", "allow_push": True, "app_id": "1", "installation_id": "2", "private_key_path": "unused.pem"}},
        }
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(GH_BOT, "mint_installation_token", return_value={"token": "tok_test", "permissions": {"contents": "write"}}), \
             mock.patch.object(GH_BOT.subprocess, "run", side_effect=lambda cmd, **_kw: captured.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, "", "")):
            args = argparse.Namespace(role="coder", repo=td, branch="chore/bump", force_with_lease=False)
            res = GH_BOT.cmd_push(cfg, args)
        self.assertTrue(res["ok"])
        self.assertEqual(len(captured), 1)
        joined = " ".join(captured[0])
        self.assertIn("-c http.extraheader=", joined)
        self.assertIn("-c http.https://github.com/.extraheader=", joined)
        self.assertIn("-c credential.helper=", joined)
        self.assertIn("core.askPass=", joined)

    def test_status_card_resets_stale_autofix_on_new_head(self) -> None:
        sha1, sha2, sha3 = "1" * 40, "2" * 40, "3" * 40
        st = STATUS_CARD.make_initial_state(94, head_sha=sha1)
        STATUS_CARD.apply_autopilot_start(st, head_sha=sha1, pr_check_conclusion="failure", run_id="100", run_url="https://github.com/Acme/demo/actions/runs/100")
        STATUS_CARD.apply_autopilot_end(st, {"status": "needs-human", "reason": "autofix-error", "head_sha": sha1, "blockers": ["boom"]}, run_id="100", run_url="https://github.com/Acme/demo/actions/runs/100")
        self.assertEqual((st["stages"]["autofix"]["state"], st["autofix_round"]), ("fail", 0))
        hist_before = len(st["history"])

        # New commit pushed via apply_pr_check clears stale fail state & old run link while preserving history
        STATUS_CARD.apply_pr_check(st, head_sha=sha2, linux_result="success", win_result="success")
        af = st["stages"]["autofix"]
        self.assertEqual((af["state"], af["badge"], af["node_sub"], af["run_id"], af["run_url"]), ("wait", "未触发", "0/2", "", ""))
        self.assertGreater(len(st["history"]), hist_before)

        # New commit pushed directly via apply_autopilot_start also clears stale fail (keeping round count)
        STATUS_CARD.apply_autopilot_end(st, {"status": "needs-human", "reason": "autofix-rejected", "round": 1, "head_sha": sha2, "blockers": ["no changes"]})
        self.assertEqual((st["stages"]["autofix"]["state"], st["autofix_round"]), ("fail", 1))
        STATUS_CARD.apply_autopilot_start(st, head_sha=sha3, pr_check_conclusion="success")
        self.assertEqual((st["stages"]["autofix"]["state"], st["stages"]["autofix"]["node_sub"], st["stages"]["merge_gate"]["state"]), ("wait", "1/2", "wait"))

        # Negative case: in-flight autofix-pushed warn badge stays visible when the pushed fix commit runs CI
        st_push = STATUS_CARD.make_initial_state(95, head_sha=sha1)
        STATUS_CARD.apply_autopilot_end(st_push, {"status": "autofix-pushed", "trigger": "ci-failed", "round": 1, "head_sha": sha1, "fix_sha": sha2})
        STATUS_CARD.apply_pr_check(st_push, head_sha=sha2, linux_result="success", win_result="success")
        self.assertEqual((st_push["stages"]["autofix"]["state"], st_push["stages"]["autofix"]["badge"]), ("warn", "已推送 1/2"))

        # Same-head recovery (e.g. card upgraded after stale 0/2 failure) resets autofix to wait on pass/merge
        for pass_status in ("ready-to-merge", "dry-run-ready", "merged"):
            st_same = STATUS_CARD.make_initial_state(96, head_sha=sha1)
            STATUS_CARD.apply_autopilot_end(st_same, {"status": "needs-human", "reason": "autofix-error", "head_sha": sha1, "blockers": ["old"]})
            STATUS_CARD.apply_autopilot_end(st_same, {"status": pass_status, "review_action": "submitted", "head_sha": sha1})
            self.assertEqual((st_same["stages"]["autofix"]["state"], st_same["stages"]["autofix"]["badge"]), ("wait", "未触发"), pass_status)

    def test_pr_watch_check_protocol_and_dedup(self) -> None:
        watch = load_mod("kit_pr_watch_check", "scripts/pr_watch_check.py")
        sha1, sha2 = "a" * 40, "b" * 40

        def _card_comment(st: dict) -> dict:
            return {"author": {"login": "github-actions"}, "body": STATUS_CARD.render_card_markdown(st)}

        base = {
            "number": 77,
            "title": "fix: demo",
            "url": "https://github.com/Acme/demo/pull/77",
            "state": "OPEN",
            "isDraft": False,
            "headRefName": "fix/demo",
            "headRefOid": sha1,
            "labels": [],
            "statusCheckRollup": [],
            "comments": [],
        }

        for term_state, exp_action in (("MERGED", "done_merged"), ("CLOSED", "done_closed")):
            res, _ = watch.evaluate_pr("Acme/demo", {**base, "state": term_state}, {})
            self.assertEqual((res["action"], res["cancel_schedule"]), (exp_action, True))

        fail_checks = [
            {"__typename": "CheckRun", "name": "PR Gate (pr-gate)", "status": "COMPLETED", "conclusion": "FAILURE", "detailsUrl": "https://github.com/Acme/demo/actions/runs/1/job/10", "completedAt": "2026-12-09T10:00:10Z"},
            {"__typename": "CheckRun", "name": "Linux Tests", "status": "COMPLETED", "conclusion": "FAILURE", "detailsUrl": "https://github.com/Acme/demo/actions/runs/1/job/11", "completedAt": "2026-12-09T10:00:05Z"},
        ]
        # Default passive mode stays quiet while Runner PR Autopilot handles bounded auto-fix
        log_calls = {"n": 0}
        r_pass, mem_pass = watch.evaluate_pr(
            "Acme/demo",
            {**base, "statusCheckRollup": fail_checks},
            {},
            fetch_log_fn=lambda _r, _u: (log_calls.__setitem__("n", log_calls["n"] + 1) or "SHOULD_NOT_FETCH"),
        )
        self.assertEqual((r_pass["action"], r_pass["cancel_schedule"], r_pass["waiting_for_autofix"]), ("noop", False, True))
        self.assertEqual(r_pass["failed_checks_count"], 2)
        self.assertEqual(r_pass["failed_check_names"], ["PR Gate (pr-gate)", "Linux Tests"])
        self.assertEqual(log_calls["n"], 0)
        self.assertEqual(mem_pass, {})

        # Explicit opt-in preserves legacy one-time-per-SHA notify_pr_check_failed alert
        r1, mem = watch.evaluate_pr("Acme/demo", {**base, "statusCheckRollup": fail_checks}, {}, fetch_log_fn=lambda _r, u: f"TAIL:{u}", notify_check_failures=True)
        self.assertEqual((r1["action"], r1["cancel_schedule"], r1["log_source"]), ("notify_pr_check_failed", False, "Linux Tests"))
        self.assertIn("job/11", r1["log_tail"])
        r2, mem = watch.evaluate_pr("Acme/demo", {**base, "statusCheckRollup": fail_checks}, mem, fetch_log_fn=lambda _r, _u: "DUP", notify_check_failures=True)
        self.assertEqual((r2["action"], r2["cancel_schedule"]), ("noop", False))
        r3, mem = watch.evaluate_pr("Acme/demo", {**base, "headRefOid": sha2, "statusCheckRollup": fail_checks}, mem, fetch_log_fn=lambda _r, _u: "NEW", notify_check_failures=True)
        self.assertEqual((r3["action"], r3["cancel_schedule"], r3["log_tail"]), ("notify_pr_check_failed", False, "NEW"))

        # Stale needs-human + pause comment from sha1 ignored while sha2 is running
        st = STATUS_CARD.make_initial_state(77, head_sha=sha1)
        STATUS_CARD.apply_autopilot_end(st, {"status": "needs-human", "reason": "autofix-exhausted", "round": 2, "head_sha": sha1, "blockers": ["still failing"]})
        STATUS_CARD.apply_pr_check(st, head_sha=sha2, linux_result="success", win_result="success")
        old_pause = {"author": {"login": "acme-reviewer[bot]"}, "body": f"{PR_REV.comment_marker(77, sha1, 'autofix-exhausted')}\n### PR Autopilot 已暂停"}
        r_stale, _ = watch.evaluate_pr("Acme/demo", {**base, "headRefOid": sha2, "labels": [{"name": "needs-human"}], "comments": [old_pause, _card_comment(st)]}, {})
        self.assertEqual((r_stale["action"], r_stale["cancel_schedule"]), ("noop", False))

        # Active autofix-exhausted on current sha2 triggers terminal notify_needs_human
        STATUS_CARD.apply_autopilot_end(st, {"status": "needs-human", "reason": "autofix-exhausted", "round": 2, "head_sha": sha2, "blockers": ["2 rounds exhausted"]}, run_id="777", run_url="https://github.com/Acme/demo/actions/runs/777")
        cur_pause = {"author": {"login": "acme-reviewer[bot]"}, "body": f"{PR_REV.comment_marker(77, sha2, 'autofix-exhausted')}\n- https://github.com/Acme/demo/actions/runs/777"}
        r_nh, _ = watch.evaluate_pr("Acme/demo", {**base, "headRefOid": sha2, "labels": [{"name": "needs-human"}], "comments": [cur_pause, _card_comment(st)]}, {})
        self.assertEqual((r_nh["action"], r_nh["cancel_schedule"], r_nh["reason"], r_nh["autofix"]), ("notify_needs_human", True, "autofix-exhausted", "2/2"))

        # Active ready-to-merge card/marker triggers terminal notify_ready
        st_ready = STATUS_CARD.make_initial_state(77, head_sha=sha2)
        STATUS_CARD.apply_autopilot_end(st_ready, {"status": "ready-to-merge", "reason": "protected-path-confirm", "review_action": "submitted", "head_sha": sha2, "blockers": ["protected path"]})
        r_rd, _ = watch.evaluate_pr("Acme/demo", {**base, "headRefOid": sha2, "labels": [{"name": "ready-to-merge"}], "comments": [_card_comment(st_ready)]}, {})
        self.assertEqual((r_rd["action"], r_rd["cancel_schedule"]), ("notify_ready", True))

        # Bootstrap fetch failure comment filtered by timestamp against latest check
        pending = [{"__typename": "CheckRun", "name": "Linux Tests", "status": "IN_PROGRESS", "conclusion": "", "startedAt": "2026-12-09T10:05:00Z"}]
        stale_bf = {"author": {"login": "github-actions"}, "createdAt": "2026-12-09T10:01:00Z", "body": "### PR Autopilot 前置拉取失败"}
        fresh_bf = {"author": {"login": "github-actions"}, "createdAt": "2026-12-09T10:06:00Z", "body": "### PR Autopilot 前置拉取失败\n- https://github.com/Acme/demo/actions/runs/888"}
        self.assertEqual(watch.evaluate_pr("Acme/demo", {**base, "headRefOid": sha2, "statusCheckRollup": pending, "comments": [stale_bf]}, {})[0]["action"], "noop")
        r_bf, _ = watch.evaluate_pr("Acme/demo", {**base, "headRefOid": sha2, "statusCheckRollup": pending, "comments": [fresh_bf]}, {})
        self.assertEqual((r_bf["action"], r_bf["cancel_schedule"], r_bf["reason"]), ("notify_needs_human", True, "fetch-autopilot-kit-failed"))

    def test_notify_downstream_workflow_security_and_tag_glob(self) -> None:
        import ast
        import re
        import textwrap

        raw = (REPO_ROOT / ".github/workflows/notify-downstream.yml").read_bytes()
        self.assertNotIn(b"\r\n", raw)
        wf = raw.decode("utf-8")
        for needle in (
            '- "v*.*.*"',
            "permissions: {}",
            "secrets.DOWNSTREAM_DISPATCH_REPOS",
            "secrets.DOWNSTREAM_DISPATCH_TOKEN",
            "::add-mask::",
            "autopilot-kit-released",
        ):
            self.assertIn(needle, wf)
        # Ensure embedded Python heredoc parses cleanly and enforces strict stable SemVer tags
        body = textwrap.dedent(wf.split("<<'PY'\n", 1)[1].rsplit("\n          PY", 1)[0])
        ast.parse(body)
        m = re.search(r'SEMVER_TAG_RE = re\.compile\(r"([^"]+)"\)', body)
        self.assertIsNotNone(m)
        pat = re.compile(m.group(1))
        self.assertTrue(pat.fullmatch("v1.3.4"))
        self.assertIsNone(pat.fullmatch("v1.4.0-rc.1"))
        self.assertIsNone(pat.fullmatch("v01.2.3"))

    def test_run_agy_exec_denies_commands_extracts_fenced_and_retries_once(self) -> None:
        schema = {"type": "object"}
        verdict_obj = {"verdict": "APPROVE", "summary": "无阻塞问题", "blocking_findings": [], "advisory_notes": []}

        # 1) Extracts fenced JSON containing `verdict` even when wrapped with preamble prose; ignores unrelated JSON snippet
        prose_ok = json.dumps({"status": "SUCCESS", "response": f"已完成只读核查：\n```json\n{json.dumps(verdict_obj, ensure_ascii=False)}\n```"})
        parsed, err = PR_REV._extract_agy_json_envelope(prose_ok)
        self.assertEqual((parsed, err), (verdict_obj, ""))

        prose_unrelated = json.dumps({"status": "SUCCESS", "num_turns": 1, "duration_seconds": 12.3, "conversation_id": "cid-rev-1", "denied_actions": [{"action": "command", "display_name": "Bash"}], "response": "说明：\n```json\n{\"foo\": 1}\n```"})
        p_bad, e_bad = PR_REV._extract_agy_json_envelope(prose_unrelated, "warn tail")
        self.assertIsNone(p_bad)
        for needle in ("missing dict `structured_output`", "cid=cid-rev-1", "denied=[command:Bash]", "stderr=warn tail"):
            self.assertIn(needle, e_bad)

        with tempfile.TemporaryDirectory() as td:
            snap = Path(td)
            (snap / "demo.py").write_text("x = 1\n", encoding="utf-8")

            # 2) Injects --settings denying command(*), retries once on missing structured_output using remaining wall-clock budget
            seen_cmds: list[list[str]] = []
            seen_settings: list[dict] = []
            ticks = iter([100.0, 300.0])
            responses = iter([
                subprocess.CompletedProcess(["agy"], 0, prose_unrelated, "auto-denied"),
                subprocess.CompletedProcess(["agy"], 0, json.dumps({"status": "SUCCESS", "structured_output": verdict_obj}), ""),
            ])

            def _retry_runner(cmd, **_kw):
                c = list(cmd)
                seen_cmds.append(c)
                if "--settings" in c:
                    seen_settings.append(json.loads(Path(c[c.index("--settings") + 1]).read_text(encoding="utf-8")))
                return next(responses)

            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                out, rerr = PR_REV.run_agy_exec("agy", "review", snapshot_dir=snap, schema=schema, model="m", effort="medium", timeout_sec=600, runner=_retry_runner, clock_fn=lambda: next(ticks))
            self.assertEqual((out, rerr), (verdict_obj, ""))
            self.assertEqual(len(seen_cmds), 2)
            expected_deny = json.loads(PR_REV._build_headless_review_settings(snap))
            deny_rules = expected_deny["permissions"]["deny"]
            for req_rule in ("command(*)", "write_file(*)", "read_url(*)", "execute_url(*)", "download_url(*)", "mcp(*)", f"read_file({(snap.resolve() / '.git').as_posix()})", "read_file(.git)"):
                self.assertIn(req_rule, deny_rules)
            self.assertEqual(seen_settings, [expected_deny] * 2)
            self.assertIn("NO `.git` directory", seen_cmds[0][-1])
            self.assertIn("--mode", seen_cmds[0])
            self.assertEqual(seen_cmds[0][seen_cmds[0].index("--mode") + 1], "plan")
            self.assertIn("--sandbox", seen_cmds[0])
            self.assertEqual(seen_cmds[1][seen_cmds[1].index("--print-timeout") + 1], "400s")
            self.assertIn("Previous read-only attempt", seen_cmds[1][-1])
            self.assertIn("`.git/`", seen_cmds[1][-1])
            self.assertIn("cid=cid-rev-1", err_buf.getvalue())

            # 3) Skips retry when remaining wall-clock budget < 60s
            low_ticks = iter([100.0, 660.0])
            calls = {"n": 0}
            with contextlib.redirect_stderr(io.StringIO()):
                out_low, err_low = PR_REV.run_agy_exec(
                    "agy", "review", snapshot_dir=snap, schema=schema, model="m", effort="medium", timeout_sec=600,
                    runner=lambda cmd, **_kw: (calls.__setitem__("n", calls["n"] + 1) or subprocess.CompletedProcess(cmd, 0, prose_unrelated, "")),
                    clock_fn=lambda: next(low_ticks),
                )
            self.assertIsNone(out_low)
            self.assertEqual(calls["n"], 1)
            self.assertIn("retry skipped: only 40s remaining", err_low)

            # 4) Does NOT retry on non-zero exit code, status=FAILED, or read-only snapshot mutation
            for proc_ret in (
                subprocess.CompletedProcess(["agy"], 1, "", "boom"),
                subprocess.CompletedProcess(["agy"], 0, json.dumps({"status": "FAILED", "error": "quota"}), ""),
            ):
                calls["n"] = 0
                with contextlib.redirect_stderr(io.StringIO()):
                    out_nr, _ = PR_REV.run_agy_exec(
                        "agy", "review", snapshot_dir=snap, schema=schema, model="m", effort="medium", timeout_sec=600,
                        runner=lambda _c, r=proc_ret, **_kw: (calls.__setitem__("n", calls["n"] + 1) or r),
                    )
                self.assertIsNone(out_nr)
                self.assertEqual(calls["n"], 1)

            def _mutating_runner(cmd, **_kw):
                (snap / "demo.py").write_text("x = 2\n", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, prose_unrelated, "")

            out_mut, err_mut = PR_REV.run_agy_exec("agy", "review", snapshot_dir=snap, schema=schema, model="m", effort="medium", timeout_sec=600, runner=_mutating_runner)
            self.assertIsNone(out_mut)
            self.assertIn("read-only integrity violation", err_mut)

    def test_doc_and_version_sync_fast_tracks_fail_closed(self) -> None:
        base_policy = json.loads((REPO_ROOT / ".autopilot/policy.json").read_text(encoding="utf-8"))
        # Both new fast-tracks default to disabled (opt-in fail-closed)
        self.assertFalse(MERGE_GATE.is_pure_doc_pr([{"filename": "docs/guide.md"}], base_policy, reported_count=1)[0])
        self.assertFalse(
            MERGE_GATE.is_pure_version_sync_pr([{"filename": "KIT_VERSION"}], base_policy, reported_count=1)[0]
        )

        # Cross-module fast-track action contract stays aligned
        self.assertEqual(set(STATUS_CARD.FAST_TRACK_COPY), MERGE_GATE.FAST_TRACK_ACTIONS)
        self.assertEqual(set(PR_REV._FAST_TRACK_LABELS), MERGE_GATE.FAST_TRACK_ACTIONS)
        self.assertTrue(MERGE_GATE.FAST_TRACK_ACTIONS.issubset(WATCH_CHECK.NON_PAUSE_MARKER_STATUSES))

        # 1) Pure non-instruction documentation fast-track
        doc_pol = json.loads(json.dumps(base_policy))
        doc_pol["merge_gate"]["auto_merge"]["fast_track_doc_pr"] = True
        doc_pol["merge_gate"]["auto_merge"]["protected_paths"] = [".github/workflows/", ".autopilot/policy.json"]
        ok_doc, reason_doc = MERGE_GATE.is_pure_doc_pr(
            [{"filename": "README.md"}, {"filename": "docs/gh-bot-workflow.md"}], doc_pol, reported_count=2
        )
        self.assertTrue(ok_doc, reason_doc)
        self.assertIn("pure doc PR", reason_doc)
        for blocked_files in (
            [{"filename": "AGENTS.md"}],
            [{"filename": "CLAUDE.md"}],
            [{"filename": "GEMINI.md"}],
            [{"filename": "docs/prompts/review.md"}],
            [{"filename": "docs/skills/intake.md"}],
            [{"filename": "skills/demo/SKILL.md"}],
            [{"filename": "docs/ok.md", "previous_filename": "AGENTS.md"}],
            [{"filename": "docs/ok.md", "previous_filename": ".github/workflows/ci.yml"}],
            [{"filename": "docs/ok.md"}, {"filename": "tools/golden_regression.py"}],
            [{"filename": "../README.md"}],
            [],
        ):
            self.assertFalse(MERGE_GATE.is_pure_doc_pr(blocked_files, doc_pol)[0], f"should reject {blocked_files}")
        self.assertFalse(MERGE_GATE.is_pure_doc_pr([{"filename": "docs/a.md"}], doc_pol, reported_count=2)[0])
        no_prot = json.loads(json.dumps(doc_pol))
        no_prot["merge_gate"]["auto_merge"]["protected_paths"] = []
        self.assertFalse(MERGE_GATE.is_pure_doc_pr([{"filename": "docs/a.md"}], no_prot, reported_count=1)[0])

        # 2) Pure version-pin sync fast-track
        vs_pol = json.loads(json.dumps(base_policy))
        vs_pol["merge_gate"]["auto_merge"]["fast_track_version_sync"] = {
            "enabled": True,
            "required_files": [".autopilot/kit-version.json", "KIT_VERSION"],
            "allowed_companion_files": ["README.md"],
        }
        self.assertTrue(
            MERGE_GATE.is_pure_version_sync_pr(
                [{"filename": ".autopilot/kit-version.json", "status": "modified"}], vs_pol, reported_count=1
            )[0]
        )
        self.assertTrue(
            MERGE_GATE.is_pure_version_sync_pr(
                [
                    {"filename": ".autopilot/KIT-VERSION.json", "status": "modified"},
                    {"filename": "README.md", "status": "modified"},
                ],
                vs_pol,
                reported_count=2,
            )[0]
        )
        self.assertTrue(
            MERGE_GATE.is_pure_version_sync_pr(
                [{"filename": "KIT_VERSION", "status": "added"}], vs_pol, reported_count=1
            )[0]
        )
        for bad_files in (
            [{"filename": "README.md", "status": "modified"}],
            [{"filename": ".autopilot/kit-version.json", "status": "removed"}],
            [{"filename": ".autopilot/kit-version.json", "status": "renamed", "previous_filename": "old.json"}],
            [{"filename": ".autopilot/kit-version.json", "previous_filename": "README.md"}],
            [{"filename": ".autopilot/kit-version.json"}, {"filename": "tools/fetch_autopilot_kit.py"}],
        ):
            self.assertFalse(MERGE_GATE.is_pure_version_sync_pr(bad_files, vs_pol)[0], f"should reject {bad_files}")
        self.assertFalse(
            MERGE_GATE.is_pure_version_sync_pr([{"filename": "KIT_VERSION"}], vs_pol, reported_count=2)[0]
        )
        for bad_req in (
            ["tools/fetch_autopilot_kit.py"],
            ["scripts/bump.sh"],
            [".github/workflows/ci.yml"],
            [".autopilot/policy.json"],
            [".autopilot/"],
            [".env"],
            [],
        ):
            cfg = json.loads(json.dumps(vs_pol))
            cfg["merge_gate"]["auto_merge"]["fast_track_version_sync"]["required_files"] = bad_req
            self.assertFalse(
                MERGE_GATE.is_pure_version_sync_pr([{"filename": bad_req[0]}] if bad_req else [{"filename": "KIT_VERSION"}], cfg)[0],
                f"should reject required_files={bad_req}",
            )
        for bad_comp in (["AGENTS.md"], ["tools/helper.py"], ["docs/prompts/p.md"]):
            cfg = json.loads(json.dumps(vs_pol))
            cfg["merge_gate"]["auto_merge"]["fast_track_version_sync"]["allowed_companion_files"] = bad_comp
            self.assertFalse(
                MERGE_GATE.is_pure_version_sync_pr([{"filename": "KIT_VERSION"}], cfg)[0],
                f"should reject allowed_companion_files={bad_comp}",
            )

        # 3) Precedence: release > version-sync > doc
        all_pol = json.loads(json.dumps(vs_pol))
        all_pol["merge_gate"]["auto_merge"]["fast_track_doc_pr"] = True
        self.assertEqual(
            MERGE_GATE.evaluate_fast_track([{"filename": "VERSION"}, {"filename": "README.md"}], all_pol, reported_count=2)[0],
            "release-fast-track",
        )
        self.assertEqual(
            MERGE_GATE.evaluate_fast_track(
                [{"filename": ".autopilot/kit-version.json"}, {"filename": "README.md"}], all_pol, reported_count=2
            )[0],
            "version-sync-fast-track",
        )
        self.assertEqual(
            MERGE_GATE.evaluate_fast_track([{"filename": "README.md"}], all_pol, reported_count=1)[0],
            "doc-fast-track",
        )

        # 4) run_autopilot skips AI review and posts the lane-specific marker for doc & version-sync fast-tracks
        sha = "b" * 40
        for expected_action, files_payload in (
            ("doc-fast-track", [{"filename": "docs/guide.md", "additions": 3, "deletions": 1, "status": "modified"}]),
            (
                "version-sync-fast-track",
                [
                    {"filename": ".autopilot/kit-version.json", "additions": 2, "deletions": 2, "status": "modified"},
                    {"filename": "README.md", "additions": 1, "deletions": 1, "status": "modified"},
                ],
            ),
        ):
            overview = {
                "number": 42,
                "title": "fast-track test",
                "url": "https://github.com/Anc9/pr-autopilot-kit/pull/42",
                "state": "OPEN",
                "isDraft": False,
                "headRefName": "chore/ft",
                "headRefOid": sha,
                "baseRefName": "main",
                "isCrossRepository": False,
                "author": {"login": "Anc9"},
                "labels": [],
                "changedFiles": len(files_payload),
                "reviews": [],
            }
            gate_payload = {
                **overview,
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [
                    {
                        "__typename": "CheckRun",
                        "workflowName": "PR Check",
                        "name": "PR Gate (pr-gate)",
                        "status": "COMPLETED",
                        "conclusion": "SUCCESS",
                    }
                ],
            }
            posted_statuses: list[str] = []
            with (
                mock.patch.object(PR_REV, "fetch_pr_overview", return_value=(overview, "")),
                mock.patch.object(PR_REV.merge_gate, "fetch_pr_files", return_value=(files_payload, "")),
                mock.patch.object(PR_REV, "_fetch_merge_gate_with_retry", return_value=(gate_payload, "")),
                mock.patch.object(
                    PR_REV,
                    "post_idempotent_comment",
                    side_effect=lambda _r, _p, _s, status, _b, **_kw: posted_statuses.append(status) or True,
                ),
                mock.patch.object(PR_REV.merge_gate, "execute_squash_merge", return_value=(True, "merged")),
                mock.patch.object(PR_REV, "extract_git_archive_safe", side_effect=AssertionError("snapshot must be skipped")),
                mock.patch.object(PR_REV, "run_agy_exec", side_effect=AssertionError("AI review must be skipped")),
            ):
                rc, res = PR_REV.run_autopilot(repo="Anc9/pr-autopilot-kit", policy=all_pol, pr_number=42)
            self.assertEqual(rc, 0, res)
            self.assertEqual(res["status"], "merged")
            self.assertEqual(res["review_action"], expected_action)
            self.assertEqual(posted_statuses, [expected_action])

            # 5) Status card round-trip & watch check non-pause treatment
            st = STATUS_CARD.make_initial_state(42, head_sha=sha)
            STATUS_CARD.apply_autopilot_end(st, {"status": "merged", "review_action": expected_action, "head_sha": sha})
            self.assertTrue(st["fast_track"])
            self.assertEqual(st["fast_track_kind"], expected_action)
            self.assertIn(STATUS_CARD.FAST_TRACK_COPY[expected_action][0], st["headline"])
            decoded = STATUS_CARD.decode_state(
                f"{STATUS_CARD.card_marker(42)}\n<!-- pr-loop-state:{STATUS_CARD.encode_state(st)} -->", 42
            )
            self.assertIsNotNone(decoded)
            self.assertEqual(decoded["fast_track_kind"], expected_action)

            st_ready = STATUS_CARD.make_initial_state(42, head_sha=sha)
            STATUS_CARD.apply_autopilot_end(
                st_ready,
                {"status": "ready-to-merge", "review_action": expected_action, "head_sha": sha, "blockers": ["auto_merge is disabled"]},
            )
            self.assertIn(STATUS_CARD.FAST_TRACK_COPY[expected_action][0], st_ready["stages"]["merge_gate"]["detail"])

            watch_res, _ = WATCH_CHECK.evaluate_pr(
                "Anc9/pr-autopilot-kit",
                {
                    **gate_payload,
                    "comments": [
                        {
                            "author": {"login": "pr-reviewer[bot]"},
                            "body": PR_REV.comment_marker(42, sha, expected_action),
                            "createdAt": "2026-12-09T12:00:00Z",
                        }
                    ],
                },
                {},
            )
            self.assertEqual(watch_res["action"], "noop", watch_res)

        # Legacy status card payload with fast_track=True and no fast_track_kind keeps release label
        legacy = STATUS_CARD.make_initial_state(42, head_sha=sha)
        legacy.pop("fast_track_kind")
        legacy["fast_track"] = True
        dec_legacy = STATUS_CARD.decode_state(
            f"{STATUS_CARD.card_marker(42)}\n<!-- pr-loop-state:{STATUS_CARD.encode_state(legacy)} -->", 42
        )
        self.assertIsNotNone(dec_legacy)
        self.assertEqual(STATUS_CARD._fast_track_label(dec_legacy), "纯发版快道")

    def test_in_progress_label_lifecycle_and_templates(self) -> None:
        from unittest import mock

        base_policy = json.loads((REPO_ROOT / ".autopilot/policy.json").read_text(encoding="utf-8"))
        self.assertEqual(MERGE_GATE.resolve_status_labels(base_policy), ("needs-human", "ready-to-merge", "autopilot-running"))
        self.assertEqual(STATUS_CARD._resolve_status_labels(base_policy)[:3], ("needs-human", "ready-to-merge", "autopilot-running"))

        pol_omitted = json.loads(json.dumps(base_policy))
        pol_omitted["merge_gate"]["auto_merge"].pop("in_progress_label")
        self.assertEqual(MERGE_GATE.resolve_status_labels(pol_omitted)[2], "autopilot-running")
        self.assertEqual(STATUS_CARD._resolve_status_labels(pol_omitted)[2], "autopilot-running")

        for raw_val, expected in (("ci-running", "ci-running"), ("", ""), (None, ""), ("hold", ""), ("needs-human", ""), ("ready-to-merge", "")):
            pol_v = json.loads(json.dumps(base_policy))
            pol_v["merge_gate"]["auto_merge"]["in_progress_label"] = raw_val
            self.assertEqual(MERGE_GATE.resolve_status_labels(pol_v)[2], expected, raw_val)
            self.assertEqual(STATUS_CARD._resolve_status_labels(pol_v)[2], expected, raw_val)

        sha1, sha2 = "1" * 40, "2" * 40

        def _make_pr_api(sha: str, labels: list[str], *, repo_full: str = "Acme/demo", state: str = "open", draft: bool = False, base_ref: str = "main") -> dict:
            return {
                "number": 100,
                "state": state,
                "draft": draft,
                "head": {"sha": sha, "ref": "feat/x", "repo": {"full_name": repo_full}},
                "base": {"ref": base_ref},
                "labels": [{"name": nm} for nm in labels],
            }

        def _run_card(stage: str, pr_api: dict | None, *, card_sha: str = "", delete_code: int = 204, **kw):
            calls: list[tuple[str, str, object]] = []
            comments = []
            if card_sha:
                st0 = STATUS_CARD.make_initial_state(100, head_sha=card_sha)
                comments = [{"id": 7, "user": {"login": "github-actions[bot]"}, "body": STATUS_CARD.render_card_markdown(st0)}]

            def _req(method: str, url: str, _token: str, payload):
                calls.append((method, url, payload))
                if method == "GET" and url.endswith("/pulls/100"):
                    return (200, pr_api, "") if pr_api is not None else (404, None, "not found")
                if method == "GET" and "/issues/100/comments" in url:
                    return 200, comments, ""
                if method == "DELETE" and "/issues/100/labels/" in url:
                    return delete_code, None, ("" if delete_code in (200, 204, 404) else f"HTTP {delete_code}")
                if method in ("POST", "PATCH"):
                    return 200, {}, ""
                return 404, None, "unexpected"

            rc, info = STATUS_CARD.execute_update(
                stage=stage,
                repo="Acme/demo",
                default_branch="main",
                max_rounds=2,
                review_model="gemini-4-carbon-medium",
                token="tok",
                pr_number=100,
                write_summary=False,
                requester=_req,
                **kw,
            )
            return rc, info, calls

        # pr-check-start swaps stale needs-human -> blue autopilot-running
        rc, info, calls = _run_card("pr-check-start", _make_pr_api(sha2, ["needs-human"]), head_sha=sha2)
        self.assertEqual((rc, info["updated_prs"]), (0, [100]), info)
        self.assertTrue(any(m == "DELETE" and u.endswith("/labels/needs-human") for m, u, _ in calls), calls)
        self.assertTrue(any(m == "POST" and u.endswith("/repos/Acme/demo/labels") and p["name"] == "autopilot-running" and p["color"] == "0969DA" for m, u, p in calls), calls)
        self.assertTrue(any(m == "POST" and u.endswith("/issues/100/labels") and p == {"labels": ["autopilot-running"]} for m, u, p in calls), calls)

        # pr-check-start guards: fork PR, superseded SHA, block label (drops running only), disabled running label, 403 DELETE, sync_labels=False
        _, _, c_fork = _run_card("pr-check-start", _make_pr_api(sha2, ["needs-human"], repo_full="Other/demo"), head_sha=sha2)
        self.assertFalse(any(m in ("DELETE", "POST") for m, _, _ in c_fork))
        _, _, c_sup = _run_card("pr-check-start", _make_pr_api(sha2, ["needs-human"]), head_sha=sha1)
        self.assertFalse(any(m in ("DELETE", "POST") for m, _, _ in c_sup))
        _, _, c_hold = _run_card("pr-check-start", _make_pr_api(sha2, ["hold", "needs-human", "autopilot-running"]), head_sha=sha2)
        self.assertEqual([u.rsplit("/", 1)[-1] for m, u, _ in c_hold if m == "DELETE"], ["autopilot-running"])
        self.assertFalse(any(m == "POST" for m, _, _ in c_hold))
        _, _, c_clear_only = _run_card("pr-check-start", _make_pr_api(sha2, ["needs-human"]), head_sha=sha2, in_progress_label="")
        self.assertTrue(any(m == "DELETE" and u.endswith("/labels/needs-human") for m, u, _ in c_clear_only))
        self.assertFalse(any(m == "POST" for m, _, _ in c_clear_only))
        rc_403, _, c_403 = _run_card("pr-check-start", _make_pr_api(sha2, ["needs-human"]), head_sha=sha2, delete_code=403)
        self.assertEqual(rc_403, 1)
        self.assertFalse(any(m == "POST" and u.endswith("/issues/100/labels") for m, u, _ in c_403))
        _, _, c_nosync = _run_card("pr-check-start", _make_pr_api(sha2, ["needs-human"]), head_sha=sha2, sync_labels=False)
        self.assertEqual(c_nosync, [])

        # pr-check stage transitions: new head swaps ready-to-merge; same-SHA pass preserves ready-to-merge but swaps needs-human; same-SHA fail preserves needs-human; cancelled removes running
        _, _, c_new = _run_card("pr-check", _make_pr_api(sha2, ["ready-to-merge"]), card_sha=sha1, head_sha=sha2, linux_result="failure")
        self.assertTrue(any(m == "DELETE" and u.endswith("/labels/ready-to-merge") for m, u, _ in c_new))
        self.assertTrue(any(m == "POST" and u.endswith("/issues/100/labels") and p == {"labels": ["autopilot-running"]} for m, u, p in c_new))
        _, _, c_keep_ready = _run_card("pr-check", _make_pr_api(sha1, ["ready-to-merge"]), card_sha=sha1, head_sha=sha1, linux_result="success")
        self.assertFalse(any(m == "DELETE" for m, _, _ in c_keep_ready))
        _, _, c_rerun_ok = _run_card("pr-check", _make_pr_api(sha1, ["needs-human"]), card_sha=sha1, head_sha=sha1, linux_result="success")
        self.assertTrue(any(m == "DELETE" and u.endswith("/labels/needs-human") for m, u, _ in c_rerun_ok))
        _, _, c_rerun_fail = _run_card("pr-check", _make_pr_api(sha1, ["needs-human"]), card_sha=sha1, head_sha=sha1, linux_result="failure")
        self.assertFalse(any(m == "DELETE" for m, _, _ in c_rerun_fail))
        _, _, c_cancel = _run_card("pr-check", _make_pr_api(sha2, ["autopilot-running"]), card_sha=sha2, head_sha=sha2, linux_result="cancelled")
        self.assertEqual([u.rsplit("/", 1)[-1] for m, u, _ in c_cancel if m == "DELETE"], ["autopilot-running"])

        # autopilot-start, autopilot-end (crash without JSON), and release-sync manual merge cleanup
        _, _, c_as = _run_card("autopilot-start", _make_pr_api(sha2, ["needs-human"]), head_sha=sha2)
        self.assertTrue(any(m == "DELETE" and u.endswith("/labels/needs-human") for m, u, _ in c_as))
        self.assertTrue(any(m == "POST" and u.endswith("/issues/100/labels") and p == {"labels": ["autopilot-running"]} for m, u, p in c_as))
        _, _, c_ae = _run_card("autopilot-end", _make_pr_api(sha2, ["autopilot-running"]), head_sha=sha2, result_data=None, exit_code=1)
        self.assertEqual([u.rsplit("/", 1)[-1] for m, u, _ in c_ae if m == "DELETE"], ["autopilot-running"])
        _, _, c_rs = _run_card("release-sync", _make_pr_api(sha2, ["autopilot-running"], state="closed"), result_data={"status": "noop"})
        self.assertEqual([u.rsplit("/", 1)[-1] for m, u, _ in c_rs if m == "DELETE"], ["autopilot-running"])

        # run_autopilot: swaps needs-human -> autopilot-running before AI review, then removes tracked running label on reviewer-error
        base_pr = {
            "number": 100,
            "title": "fix: demo",
            "url": "https://github.com/Acme/demo/pull/100",
            "state": "OPEN",
            "isDraft": False,
            "headRefName": "feat/x",
            "headRefOid": sha2,
            "baseRefName": "main",
            "isCrossRepository": False,
            "author": {"login": "Acme"},
            "labels": [{"name": "needs-human"}],
            "changedFiles": 1,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "reviews": [],
            "statusCheckRollup": [{"__typename": "CheckRun", "workflowName": "PR Check", "name": "PR Gate (pr-gate)", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        }
        cmds: list[list[str]] = []
        seen_during_review: list[list[str]] = []

        def _fake_runner(pr_snapshot: dict):
            def _run(cmd, **_kw):
                c = list(cmd)
                cmds.append(c)
                if c[:3] == ["gh", "pr", "view"]:
                    return subprocess.CompletedProcess(c, 0, json.dumps(pr_snapshot), "")
                if "issues/100/comments" in " ".join(c):
                    return subprocess.CompletedProcess(c, 0, "[]", "")
                return subprocess.CompletedProcess(c, 0, "", "")
            return _run

        def _fail_review(*_a, **_kw):
            seen_during_review.extend(cmds)
            return None, "boom"

        with mock.patch.object(PR_REV, "find_codex_executable", return_value="codex"), \
             mock.patch.object(PR_REV, "extract_git_archive_safe", return_value=(True, "")), \
             mock.patch.object(PR_REV, "compute_pr_diff_bundle", return_value=("stat", ["app/a.py"], "diff", False, "")), \
             mock.patch.object(PR_REV, "run_codex_exec", side_effect=_fail_review):
            rc_err, res_err = PR_REV.run_autopilot(repo="Acme/demo", policy=base_policy, repo_root=REPO_ROOT, pr_number=100, runner=_fake_runner(base_pr), sleep_fn=lambda _s: None)
        self.assertEqual((rc_err, res_err["status"]), (1, "reviewer-error"))
        self.assertTrue(any("--remove-label" in c and "needs-human" in c for c in seen_during_review), seen_during_review)
        self.assertTrue(any("--add-label" in c and "autopilot-running" in c for c in seen_during_review), seen_during_review)
        post_review = cmds[len(seen_during_review):]
        self.assertTrue(any("--remove-label" in c and "autopilot-running" in c for c in post_review), post_review)
        self.assertTrue(any("--add-label" in c and "needs-human" in c for c in post_review), post_review)

        # run_autopilot: merge clears autopilot-running even if refreshed guard_meta lags behind GraphQL write
        cmds.clear()
        approved_payload = {"verdict": "APPROVE", "summary": "ok", "blocking_findings": [], "advisory_notes": []}
        stale_gate_pr = {
            **base_pr,
            "labels": [{"name": "needs-human"}],
            "reviews": [{"author": {"login": base_policy["review"]["bot_login"]}, "state": "APPROVED", "commit": {"oid": sha2}, "submittedAt": "2026-12-09T12:00:00Z"}],
        }
        with mock.patch.object(PR_REV, "find_codex_executable", return_value="codex"), \
             mock.patch.object(PR_REV, "extract_git_archive_safe", return_value=(True, "")), \
             mock.patch.object(PR_REV, "compute_pr_diff_bundle", return_value=("stat", ["app/a.py"], "diff", False, "")), \
             mock.patch.object(PR_REV, "run_codex_exec", return_value=(approved_payload, "")), \
             mock.patch.object(PR_REV, "validate_review_payload", return_value=(approved_payload, [])), \
             mock.patch.object(PR_REV, "submit_bot_review", return_value=(True, False, "")), \
             mock.patch.object(PR_REV.merge_gate, "fetch_pr_data", return_value=(stale_gate_pr, "")), \
             mock.patch.object(PR_REV.merge_gate, "fetch_pr_files", return_value=([{"filename": "app/a.py", "additions": 1, "deletions": 0}], "")), \
             mock.patch.object(PR_REV.merge_gate, "execute_squash_merge", return_value=(True, "merged")):
            rc_ok, res_ok = PR_REV.run_autopilot(repo="Acme/demo", policy=base_policy, repo_root=REPO_ROOT, pr_number=100, runner=_fake_runner(base_pr), sleep_fn=lambda _s: None)
        self.assertEqual((rc_ok, res_ok["status"]), (0, "merged"), res_ok)
        self.assertTrue(any("--remove-label" in c and "autopilot-running" in c for c in cmds), cmds)

        # run_autopilot: autofix-pushed adds autopilot-running; draft/hold clear it; superseded keeps it; dry-run touches nothing
        cmds.clear()
        ev_fail = {"workflow_run": {"id": 9, "event": "pull_request", "head_sha": sha2, "conclusion": "failure", "pull_requests": [{"number": 100, "base": {"ref": "main"}}]}}
        with mock.patch.object(PR_REV.merge_gate, "fetch_pr_files", return_value=([{"filename": "app/a.py", "additions": 1, "deletions": 0}], "")), \
             mock.patch.object(PR_REV._pr_autofix, "fetch_failed_run_log", return_value=("err", "")), \
             mock.patch.object(PR_REV, "_invoke_autofix_safe", return_value=("pushed", {"round": 1, "fix_sha": "3" * 40, "trigger": "ci-failed"})):
            rc_af, res_af = PR_REV.run_autopilot(repo="Acme/demo", policy=base_policy, repo_root=REPO_ROOT, event_data=ev_fail, runner=_fake_runner({**base_pr, "labels": []}))
        self.assertEqual((rc_af, res_af["status"]), (0, "autofix-pushed"))
        self.assertTrue(any("--add-label" in c and "autopilot-running" in c for c in cmds), cmds)

        for skip_pr in (
            {**base_pr, "isDraft": True, "labels": [{"name": "autopilot-running"}, {"name": "needs-human"}]},
            {**base_pr, "labels": [{"name": "hold"}, {"name": "autopilot-running"}, {"name": "needs-human"}]},
        ):
            cmds.clear()
            rc_sk, res_sk = PR_REV.run_autopilot(repo="Acme/demo", policy=base_policy, repo_root=REPO_ROOT, pr_number=100, runner=_fake_runner(skip_pr))
            self.assertEqual((rc_sk, res_sk["status"]), (0, "skipped"))
            self.assertEqual([c[c.index("--remove-label") + 1] for c in cmds if "--remove-label" in c], ["autopilot-running"])

        cmds.clear()
        ev_sup = {"workflow_run": {"id": 8, "event": "pull_request", "head_sha": sha1, "conclusion": "success", "pull_requests": [{"number": 100, "base": {"ref": "main"}}]}}
        rc_sp, res_sp = PR_REV.run_autopilot(repo="Acme/demo", policy=base_policy, repo_root=REPO_ROOT, event_data=ev_sup, runner=_fake_runner({**base_pr, "labels": [{"name": "autopilot-running"}]}))
        self.assertEqual((rc_sp, res_sp["status"]), (0, "skipped"))
        self.assertFalse(any("--remove-label" in c or "--add-label" in c for c in cmds), cmds)

        cmds.clear()
        rc_dr, _ = PR_REV.run_autopilot(repo="Acme/demo", policy=base_policy, repo_root=REPO_ROOT, pr_number=100, dry_run_override=True, runner=_fake_runner({**base_pr, "isDraft": True, "labels": [{"name": "autopilot-running"}]}))
        self.assertEqual(rc_dr, 0)
        self.assertFalse(any("--remove-label" in c or "--add-label" in c for c in cmds), cmds)

        # Workflow templates wire early pr-check-start label sync from trusted main and guard dry_run dispatch
        pr_check_wf = (REPO_ROOT / "templates/.github/workflows/pr-check.yml").read_text(encoding="utf-8")
        self.assertIn("--stage pr-check-start", pr_check_wf)
        self.assertIn("github.event.action == 'synchronize'", pr_check_wf)
        self.assertIn("github.event.pull_request.head.repo.full_name == github.repository", pr_check_wf)
        pr_ap_wf = (REPO_ROOT / "templates/.github/workflows/pr-autopilot.yml").read_text(encoding="utf-8")
        self.assertIn("--no-label-sync", pr_ap_wf)

    def test_release_create_tags_disabled_skips_tag_check_and_push(self) -> None:
        import shutil
        import stat
        import time

        def _handle_remove_error(func, path, exc):
            err = exc if isinstance(exc, BaseException) else exc[1]
            for attempt in range(5):
                try:
                    os.chmod(path, stat.S_IWRITE)
                    func(path)
                    return
                except PermissionError as retry_err:
                    err = retry_err
                    if getattr(retry_err, "winerror", None) != 32 or attempt == 4:
                        raise err
                    time.sleep(0.05 * (attempt + 1))
            raise err

        td = tempfile.mkdtemp(prefix="autopilot_no_tags_")
        try:
            root = Path(td)
            src = root / "src"
            remote_bare = root / "origin.git"
            src.mkdir()

            def _git(cwd: Path, *args: str) -> str:
                proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", check=False)
                self.assertEqual(proc.returncode, 0, f"git {args} failed: {proc.stderr or proc.stdout}")
                return proc.stdout.strip()

            _git(src, "init", "-b", "main")
            _git(src, "config", "user.name", "Test Bot")
            _git(src, "config", "user.email", "test-bot@example.com")
            # Intentionally leave tag at v1.0.0 while VERSION is already 1.0.5 (tag gap)
            (src / "VERSION").write_bytes(b"1.0.5\n")
            (src / "README.md").write_bytes(b"# Demo\n\nVersion: [VERSION](VERSION) (`1.0.5`)\n")
            (src / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [Unreleased]\n\n## [1.0.5] - 2026-12-09\n\n### Added\n- init\n")
            (src / ".autopilot").mkdir()
            pol_path = src / ".autopilot" / "policy.json"
            pol_path.write_text(json.dumps({"repository": "Acme/demo", "default_branch": "main", "release": {"strategy": "per-pr", "create_tags": False, "verify_scripts": []}}, indent=2) + "\n", encoding="utf-8")
            _git(src, "add", ".")
            _git(src, "commit", "-m", "chore: init")
            _git(src, "tag", "v1.0.0")
            _git(root, "clone", "--bare", str(src), str(remote_bare))
            _git(src, "remote", "add", "origin", str(remote_bare))

            # Negative: explicit create_tags=True still rejects VERSION vs tag drift
            with self.assertRaises(RELEASE_SYNC.ReleaseSyncError):
                RELEASE_SYNC.inspect_baseline(src, create_tags=True)

            # Policy default & strict boolean validation
            self.assertFalse(RELEASE_SYNC.resolve_create_tags(src))
            bad_pol = root / "bad-policy.json"
            bad_pol.write_text('{"repository": "Acme/demo", "release": {"strategy": "per-pr", "create_tags": "false"}}\n', encoding="utf-8")
            with self.assertRaises(RELEASE_SYNC.ReleaseSyncError):
                RELEASE_SYNC.resolve_create_tags(src, policy_path=bad_pol)
            rc_bad, res_bad = AUTO_REL.run_auto_release(repo_root=src, policy_path=bad_pol, manual=True, explicit_prs_raw="10")
            self.assertEqual(rc_bad, 1)
            self.assertIn("invalid release.create_tags", res_bad.get("reason", ""))

            notes_file = root / "notes.json"
            notes_file.write_text(json.dumps({"Fixed": ["仅更新版本号与日志"]}), encoding="utf-8")

            # plan respects policy.release.create_tags=false and allows tag gap
            rc_pl, pay_pl = RELEASE_SYNC._run_cli_internal([
                "plan", "--repo-dir", str(src), "--pr", "10",
                "--title", "fix(release): skip git tag", "--notes-file", str(notes_file), "--date", "2026-12-09",
            ])
            self.assertEqual((rc_pl, pay_pl["ok"], pay_pl["create_tags"], pay_pl["final_version"], pay_pl["releases"][0]["tag"]), (0, True, False, "1.0.6", ""))

            # apply --push updates VERSION/README/CHANGELOG only, never calls _tag_creator, pushes branch only
            tag_calls: list[dict] = []
            pushed_cmds: list[list[str]] = []

            def _forbidden_tag_creator(*_a, **kw):
                tag_calls.append(kw)
                raise AssertionError("tag creator must not be called when create_tags=False")

            def _capture_push(cwd: Path, args):
                pushed_cmds.append(list(args))
                return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", check=False)

            rc_ap, pay_ap = RELEASE_SYNC._run_cli_internal(
                ["apply", "--repo-dir", str(src), "--push", "--pr", "10", "--title", "fix(release): skip git tag", "--notes-file", str(notes_file), "--date", "2026-12-09"],
                _tag_creator=_forbidden_tag_creator,
                _push_runner=_capture_push,
            )
            self.assertEqual((rc_ap, pay_ap["ok"], pay_ap["pushed"], pay_ap["create_tags"], pay_ap["version"], pay_ap["tag"], pay_ap["tag_sha"]), (0, True, True, False, "1.0.6", "", ""))
            self.assertEqual(tag_calls, [])
            self.assertEqual(len(pushed_cmds), 1)
            self.assertFalse(any("refs/tags/" in tok for tok in pushed_cmds[0]), pushed_cmds[0])
            self.assertTrue(any(tok.endswith(":refs/heads/main") for tok in pushed_cmds[0]), pushed_cmds[0])
            self.assertEqual((src / "VERSION").read_text(encoding="utf-8").strip(), "1.0.6")
            self.assertIn("Version: [VERSION](VERSION) (`1.0.6`)", (src / "README.md").read_text(encoding="utf-8"))
            self.assertIn("## [1.0.6] - 2026-12-09", (src / "CHANGELOG.md").read_text(encoding="utf-8"))
            self.assertEqual(_git(src, "log", "-1", "--pretty=%s"), "chore(release): v1.0.6")
            self.assertEqual(_git(src, "tag", "-l").splitlines(), ["v1.0.0"])
            self.assertEqual(_git(remote_bare, "tag", "-l").splitlines(), ["v1.0.0"])

            # auto_release_changelog passes --no-tags and renders clean step summary without empty tag backticks
            seen_cmd: list[str] = []

            def _fake_rel_runner(cmd, **_kw):
                seen_cmd.extend(cmd)
                out = {"ok": True, "noop": False, "version": "1.0.7", "tag": "", "pushed": True, "skipped_prs": [], "releases": [{"pr": 11, "version": "1.0.7", "tag": "", "date": "2026-12-09"}]}
                return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")

            ev = {"pull_request": {"number": 11, "title": "docs(kb): update", "body": "", "merged": True, "merged_at": "2026-12-09T14:00:00Z", "base": {"ref": "main"}, "labels": []}}
            rc_ar, res_ar = AUTO_REL.run_auto_release(repo_root=src, policy_path=pol_path, event_data=ev, push=True, runner=_fake_rel_runner)
            self.assertEqual((rc_ar, res_ar["ok"], res_ar["create_tags"], res_ar["version"], res_ar["tag"]), (0, True, False, "1.0.7", ""))
            self.assertIn("--no-tags", seen_cmd)

            summary_file = root / "summary.md"
            prev_sum = os.environ.get("GITHUB_STEP_SUMMARY")
            os.environ["GITHUB_STEP_SUMMARY"] = str(summary_file)
            try:
                AUTO_REL._write_step_summary(res_ar)
            finally:
                if prev_sum is None:
                    os.environ.pop("GITHUB_STEP_SUMMARY", None)
                else:
                    os.environ["GITHUB_STEP_SUMMARY"] = prev_sum
            summary_txt = summary_file.read_text(encoding="utf-8")
            self.assertIn("`1.0.7` (no tag)", summary_txt)
            self.assertIn("PR `#11` -> `v1.0.7`", summary_txt)

            # Status card preserves v-prefixed version label when tag is empty
            st = STATUS_CARD.make_initial_state(11, head_sha="a" * 40)
            STATUS_CARD.apply_release_sync(st, 11, res_ar, has_local_sync=False)
            self.assertEqual(st["stages"]["release_sync"]["node_sub"], "v1.0.7")
            self.assertIn("(v1.0.7)", st["headline"])
        finally:
            if sys.version_info >= (3, 12):
                shutil.rmtree(td, onexc=_handle_remove_error)
            else:
                shutil.rmtree(td, onerror=_handle_remove_error)

    def test_forbid_release_files_in_feature_pr(self) -> None:
        import shutil
        import stat
        import time

        base_policy = json.loads((REPO_ROOT / ".autopilot/policy.json").read_text(encoding="utf-8"))
        mixed = [
            {"filename": "app/main.py", "additions": 3, "deletions": 1},
            {"filename": "VERSION", "additions": 1, "deletions": 1},
            {"filename": "CHANGELOG.md", "additions": 2, "deletions": 0},
        ]
        # Disabled by default
        self.assertEqual(MERGE_GATE.evaluate_feature_pr_release_files(mixed, base_policy, reported_count=3), (True, [], []))
        omitted = json.loads(json.dumps(base_policy))
        omitted["release"].pop("forbid_in_feature_pr", None)
        self.assertEqual(MERGE_GATE.resolve_forbid_release_in_feature_pr(omitted), (False, ""))

        # Invalid non-bool config fails closed
        for bad_val in ("true", 1, None, []):
            bad_pol = json.loads(json.dumps(base_policy))
            bad_pol["release"]["forbid_in_feature_pr"] = bad_val
            ok_bad, _, bl_bad = MERGE_GATE.evaluate_feature_pr_release_files([{"filename": "app/main.py"}], bad_pol)
            self.assertFalse(ok_bad, f"bad_val={bad_val!r}")
            self.assertTrue(any("expected boolean" in b for b in bl_bad))

        pol = json.loads(json.dumps(base_policy))
        pol["release"]["forbid_in_feature_pr"] = True
        pol["merge_gate"]["auto_merge"]["fast_track_release_pr"] = False

        # Pure feature PR (incl. README.md) and standalone pure release PR are allowed
        self.assertTrue(
            MERGE_GATE.evaluate_feature_pr_release_files(
                [{"filename": "app/main.py"}, {"filename": "README.md"}], pol, reported_count=2
            )[0]
        )
        self.assertTrue(
            MERGE_GATE.evaluate_feature_pr_release_files(
                [{"filename": "VERSION"}, {"filename": "CHANGELOG.md"}, {"filename": "README.md"}], pol, reported_count=3
            )[0]
        )
        self.assertTrue(MERGE_GATE.evaluate_feature_pr_release_files([], pol, allow_empty=True)[0])

        # Mixed PRs (including case variation & rename endpoints) and truncated lists are hard-blocked
        ok_mix, hits_mix, bl_mix = MERGE_GATE.evaluate_feature_pr_release_files(mixed, pol, reported_count=3)
        self.assertFalse(ok_mix)
        self.assertEqual(hits_mix, ["CHANGELOG.md", "VERSION"])
        self.assertIn("git checkout origin/main -- CHANGELOG.md VERSION", bl_mix[0])
        for bad_files in (
            [{"filename": "app/main.py"}, {"filename": "version"}],
            [{"filename": "app/main.py"}, {"filename": "VERSION.bak", "previous_filename": "VERSION"}],
            [{"filename": "docs/a.md"}, {"filename": "CHANGELOG.md", "previous_filename": "notes.md"}],
        ):
            self.assertFalse(MERGE_GATE.evaluate_feature_pr_release_files(bad_files, pol)[0], bad_files)
        self.assertFalse(MERGE_GATE.evaluate_feature_pr_release_files([{"filename": "app/main.py"}], pol, reported_count=2)[0])

        # Guardrails mark violation as hard blocker (manual_merge_only=False)
        meta = {"baseRefName": "main", "isCrossRepository": False, "labels": [], "changedFiles": 3}
        gv = MERGE_GATE.evaluate_auto_merge_guardrails(meta, mixed, pol)
        self.assertFalse(gv["ok"])
        self.assertFalse(gv["manual_merge_only"])
        self.assertEqual(gv["release_file_hits"], ["CHANGELOG.md", "VERSION"])

        # run_autopilot short-circuits with guardrail-blocked BEFORE both AI review and ci-failed auto-fix
        sha = "c" * 40
        overview = {
            "number": 124,
            "title": "fix(demo): feature touching VERSION",
            "url": "https://github.com/Anc9/pr-autopilot-kit/pull/124",
            "state": "OPEN",
            "isDraft": False,
            "headRefName": "fix/demo",
            "headRefOid": sha,
            "baseRefName": "main",
            "isCrossRepository": False,
            "author": {"login": "Anc9"},
            "labels": [],
            "changedFiles": 3,
            "reviews": [],
        }
        for conclusion in ("SUCCESS", "FAILURE"):
            ev = {
                "workflow_run": {
                    "id": 999,
                    "event": "pull_request",
                    "head_sha": sha,
                    "conclusion": conclusion,
                    "html_url": "https://github.com/Anc9/pr-autopilot-kit/actions/runs/999",
                    "pull_requests": [{"number": 124, "base": {"ref": "main"}}],
                }
            }
            with (
                mock.patch.object(PR_REV, "fetch_pr_overview", return_value=(overview, "")),
                mock.patch.object(PR_REV.merge_gate, "fetch_pr_files", return_value=(mixed, "")),
                mock.patch.object(PR_REV, "escalate_needs_human"),
                mock.patch.object(PR_REV, "remove_label_if_present"),
                mock.patch.object(PR_REV, "_invoke_autofix_safe", side_effect=AssertionError("auto-fix must be skipped")),
                mock.patch.object(PR_REV, "extract_git_archive_safe", side_effect=AssertionError("snapshot must be skipped")),
                mock.patch.object(PR_REV, "run_agy_exec", side_effect=AssertionError("AI review must be skipped")),
            ):
                rc, res = PR_REV.run_autopilot(repo="Anc9/pr-autopilot-kit", policy=pol, event_data=ev)
            self.assertEqual(rc, 0, res)
            self.assertEqual(res["status"], "needs-human")
            self.assertEqual(res["reason"], "guardrail-blocked")
            self.assertEqual(res["release_file_hits"], ["CHANGELOG.md", "VERSION"])

        # Offline CLI --check-feature-release-files on a real temporary Git repository
        td = Path(tempfile.mkdtemp(prefix="kit-rel-guard-"))

        def _rm_err(func, path, exc_info):
            os.chmod(path, stat.S_IWRITE)
            for _ in range(4):
                try:
                    func(path)
                    return
                except PermissionError:
                    time.sleep(0.05)
            raise (exc_info if isinstance(exc_info, BaseException) else exc_info[1])

        def _git(*gargs: str) -> None:
            subprocess.run(["git", "-C", str(td), *gargs], check=True, capture_output=True, text=True, encoding="utf-8")

        try:
            _git("init", "-b", "main")
            _git("config", "user.email", "test@example.com")
            _git("config", "user.name", "Test")
            pol_file = td / "policy.json"
            pol_file.write_text(json.dumps(pol, ensure_ascii=False), encoding="utf-8", newline="\n")
            (td / "VERSION").write_text("1.0.0\n", encoding="utf-8", newline="\n")
            (td / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8", newline="\n")
            (td / "app.py").write_text("x = 1\n", encoding="utf-8", newline="\n")
            _git("add", ".")
            _git("commit", "-m", "init")

            # Clean feature branch passes
            _git("checkout", "-b", "feat/clean")
            (td / "app.py").write_text("x = 2\n", encoding="utf-8", newline="\n")
            _git("commit", "-am", "feat: clean")
            buf_ok = io.StringIO()
            with contextlib.redirect_stdout(buf_ok):
                rc_ok = MERGE_GATE.main(["--check-feature-release-files", "--policy", str(pol_file), "--base-ref", "main", "--repo-root", str(td), "--json"])
            self.assertEqual(rc_ok, 0, buf_ok.getvalue())
            self.assertTrue(json.loads(buf_ok.getvalue())["ok"])

            # Feature branch modifying VERSION fails with release_file_hits
            (td / "VERSION").write_text("0.9.0\n", encoding="utf-8", newline="\n")
            _git("commit", "-am", "oops: downgrade version")
            buf_bad = io.StringIO()
            with contextlib.redirect_stdout(buf_bad):
                rc_bad = MERGE_GATE.main(["--check-feature-release-files", "--policy", str(pol_file), "--base-ref", "main", "--repo-root", str(td), "--json"])
            self.assertEqual(rc_bad, 1, buf_bad.getvalue())
            self.assertEqual(json.loads(buf_bad.getvalue())["release_file_hits"], ["VERSION"])

            # Standalone pure release branch passes
            _git("checkout", "-b", "chore/rel", "main")
            (td / "VERSION").write_text("1.1.0\n", encoding="utf-8", newline="\n")
            _git("commit", "-am", "chore(release): 1.1.0")
            buf_rel = io.StringIO()
            with contextlib.redirect_stdout(buf_rel):
                rc_rel = MERGE_GATE.main(["--check-feature-release-files", "--policy", str(pol_file), "--base-ref", "main", "--repo-root", str(td), "--json"])
            self.assertEqual(rc_rel, 0, buf_rel.getvalue())

            # Missing base-ref fails closed
            buf_miss = io.StringIO()
            with contextlib.redirect_stdout(buf_miss):
                rc_miss = MERGE_GATE.main(["--check-feature-release-files", "--policy", str(pol_file), "--base-ref", "nonexistent-ref", "--repo-root", str(td), "--json"])
            self.assertEqual(rc_miss, 1)
        finally:
            if sys.version_info >= (3, 12):
                shutil.rmtree(td, onexc=_rm_err)
            else:
                shutil.rmtree(td, onerror=_rm_err)


    def test_evaluate_checks_allows_only_non_required_skipped_check_runs(self) -> None:
        sha = "b" * 40
        reviewers = MERGE_GATE.reviewer_logins_for("pr-reviewer[bot]")
        gate_ok = {
            "__typename": "CheckRun",
            "workflowName": "PR Check",
            "name": "PR Gate (pr-gate)",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
        }
        skipped_optional = {
            "__typename": "CheckRun",
            "workflowName": "PR Check",
            "name": "Mark Autopilot Running Label (linux-self-hosted)",
            "status": "COMPLETED",
            "conclusion": "SKIPPED",
        }

        def _make_pr(rollup: list[dict[str, str]]) -> dict[str, object]:
            return {
                "state": "OPEN",
                "isDraft": False,
                "headRefOid": sha,
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "reviews": [
                    {
                        "author": {"login": "pr-reviewer[bot]"},
                        "state": "APPROVED",
                        "commit": {"oid": sha},
                        "submittedAt": "2026-12-10T06:50:00Z",
                    }
                ],
                "statusCheckRollup": rollup,
            }

        # Conditional non-required CheckRun skipped by job-level if: passes when PR Gate succeeds
        res_ok = MERGE_GATE.evaluate_merge_gate(_make_pr([gate_ok, skipped_optional]), required_reviewers=reviewers)
        self.assertTrue(res_ok["ok"], res_ok)
        self.assertEqual((res_ok["checks_passed"], res_ok["checks_total"]), (2, 2))

        # Default required check PR Gate (pr-gate) must never pass via SKIPPED
        gate_skipped = {**gate_ok, "conclusion": "SKIPPED"}
        res_gate_skip = MERGE_GATE.evaluate_merge_gate(_make_pr([gate_skipped]), required_reviewers=reviewers)
        self.assertFalse(res_gate_skip["ok"])
        self.assertTrue(any("expected COMPLETED/SUCCESS)" in b for b in res_gate_skip["blockers"]), res_gate_skip)
        self.assertTrue(any("missing required CheckRun 'PR Gate (pr-gate)'" in b for b in res_gate_skip["blockers"]), res_gate_skip)

        # Extra caller-supplied required check must also reject SKIPPED (even with trailing whitespace)
        res_extra_req = MERGE_GATE.evaluate_merge_gate(
            _make_pr([gate_ok, {**skipped_optional, "name": "Extra Required "}]),
            required_reviewers=reviewers,
            required_checks=("Extra Required",),
        )
        self.assertFalse(res_extra_req["ok"])
        self.assertTrue(any("missing required CheckRun 'Extra Required'" in b for b in res_extra_req["blockers"]), res_extra_req)

        # All-SKIPPED rollup without PR Gate SUCCESS fails closed
        res_only_skip = MERGE_GATE.evaluate_merge_gate(_make_pr([skipped_optional]), required_reviewers=reviewers)
        self.assertFalse(res_only_skip["ok"])
        self.assertTrue(any("missing required CheckRun 'PR Gate (pr-gate)'" in b for b in res_only_skip["blockers"]), res_only_skip)

        # Non-required CheckRun with non-SUCCESS/non-SKIPPED conclusion remains blocked
        for bad_conc in ("FAILURE", "CANCELLED", "NEUTRAL", "TIMED_OUT"):
            bad_item = {**skipped_optional, "conclusion": bad_conc}
            res_bad = MERGE_GATE.evaluate_merge_gate(_make_pr([gate_ok, bad_item]), required_reviewers=reviewers)
            self.assertFalse(res_bad["ok"], f"expected {bad_conc} to fail")
            self.assertTrue(any(f"conclusion={bad_conc}" in b for b in res_bad["blockers"]), res_bad)

        # StatusContext without SUCCESS and unnamed SKIPPED CheckRun remain blocked
        res_ctx = MERGE_GATE.evaluate_merge_gate(
            _make_pr([gate_ok, {"__typename": "StatusContext", "context": "ext/check", "state": "SKIPPED"}]),
            required_reviewers=reviewers,
        )
        self.assertFalse(res_ctx["ok"])
        res_unnamed = MERGE_GATE.evaluate_merge_gate(
            _make_pr([gate_ok, {"__typename": "CheckRun", "name": "", "status": "COMPLETED", "conclusion": "SKIPPED"}]),
            required_reviewers=reviewers,
        )
        self.assertFalse(res_unnamed["ok"])

    def test_autofix_windows_cleanup_and_lf_normalization(self) -> None:
        import stat
        from unittest import mock

        # 1) _safe_rmtree removes read-only files (simulating .git/objects/pack/*.idx WinError 5)
        ro_dir = Path(tempfile.mkdtemp(prefix="kit-ro-test-"))
        ro_file = ro_dir / "pack.idx"
        ro_file.write_text("readonly\n", encoding="utf-8")
        os.chmod(ro_file, stat.S_IREAD)
        self.assertTrue(PR_AUTOFIX._safe_rmtree(ro_dir, max_retries=2, retry_delay=0.0))
        self.assertFalse(ro_dir.exists())

        # 2) _safe_rmtree(warn_only=True) absorbs persistent WinError 32 without clobbering caller return value
        locked_dir = Path(tempfile.mkdtemp(prefix="kit-lock-test-"))
        try:
            err_buf = io.StringIO()
            with mock.patch.object(PR_AUTOFIX.shutil, "rmtree", side_effect=PermissionError(32, "in use")), contextlib.redirect_stderr(err_buf):
                removed = PR_AUTOFIX._safe_rmtree(locked_dir, max_retries=2, retry_delay=0.0, warn_only=True)
            self.assertFalse(removed)
            self.assertIn("failed to remove temp dir", err_buf.getvalue())
        finally:
            PR_AUTOFIX._safe_rmtree(locked_dir, max_retries=2, retry_delay=0.0)

        # 3) normalize_fix_workspace_lf fixes BOM + CRLF on normal .py while leaving protected paths untouched for fail-closed rejection
        repo_dir = Path(tempfile.mkdtemp(prefix="kit-lf-repo-"))
        try:
            def _real_git(cmd, **kw):
                return subprocess.run(list(cmd), cwd=str(kw["cwd"]) if kw.get("cwd") else None, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)

            _real_git(["git", "init", "-b", "main", str(repo_dir)])
            _real_git(["git", "-C", str(repo_dir), "config", "user.name", "Tester"])
            _real_git(["git", "-C", str(repo_dir), "config", "user.email", "tester@example.com"])
            (repo_dir / "app").mkdir()
            (repo_dir / "app/main.py").write_bytes(b"x = 1\n")
            (repo_dir / "AGENTS.md").write_bytes(b"# rules\n")
            _real_git(["git", "-C", str(repo_dir), "add", "-A"])
            _real_git(["git", "-C", str(repo_dir), "commit", "-m", "init"])

            (repo_dir / "app/main.py").write_bytes(b"\xef\xbb\xbfx = 2\r\ny = 3\r\n")
            normed = PR_AUTOFIX.normalize_fix_workspace_lf(repo_dir, ["AGENTS.md"], runner=_real_git)
            self.assertEqual(normed, ["app/main.py"])
            self.assertEqual((repo_dir / "app/main.py").read_bytes(), b"x = 2\ny = 3\n")
            touched, errs = PR_AUTOFIX.inspect_fix_workspace(repo_dir, ["AGENTS.md"], runner=_real_git)
            self.assertEqual((touched, errs), (["app/main.py"], []))

            # Protected file with CRLF is NOT auto-normalized and still triggers fail-closed rejection
            (repo_dir / "AGENTS.md").write_bytes(b"# edited\r\n")
            normed2 = PR_AUTOFIX.normalize_fix_workspace_lf(repo_dir, ["AGENTS.md"], runner=_real_git)
            self.assertEqual(normed2, [])
            self.assertIn(b"\r\n", (repo_dir / "AGENTS.md").read_bytes())
            _, errs2 = PR_AUTOFIX.inspect_fix_workspace(repo_dir, ["AGENTS.md"], runner=_real_git)
            self.assertTrue(any("protected path" in e for e in errs2), errs2)
        finally:
            PR_AUTOFIX._safe_rmtree(repo_dir, warn_only=True)

    def test_autofix_fallback_chain_and_verify_self_repair(self) -> None:
        from unittest import mock

        # 1) resolve_autofix_candidates covers primary -> fallback_models -> codex & explicit disable
        cands, err = PR_AUTOFIX.resolve_autofix_candidates(
            {"engine": "agy", "model": "gemini-4-neon-medium", "effort": "medium"},
            agy_bin="agy",
            codex_bin="codex",
        )
        self.assertEqual(err, "")
        self.assertEqual(
            [(c["engine"], c["model"]) for c in cands],
            [
                ("agy", "gemini-4-neon-medium"),
                ("agy", "gemini-4-carbon-medium"),
                ("agy", "gemini-helium-medium"),
                ("codex", ""),
            ],
        )

        cands_min, _ = PR_AUTOFIX.resolve_autofix_candidates(
            {"engine": "agy", "model": "gemini-4-neon-medium", "fallback_models": [], "fallback_engine": ""},
            agy_bin="agy",
            codex_bin="codex",
        )
        self.assertEqual([(c["engine"], c["model"]) for c in cands_min], [("agy", "gemini-4-neon-medium")])

        cands_codex_only, err_co = PR_AUTOFIX.resolve_autofix_candidates(
            {"engine": "agy", "model": "gemini-4-neon-medium", "fallback_engine": "codex", "fallback_codex_model": "gpt-test"},
            agy_bin="",
            codex_bin="codex",
        )
        self.assertEqual(err_co, "")
        self.assertEqual([(c["engine"], c["model"]) for c in cands_codex_only], [("codex", "gpt-test")])

        cands_none, err_none = PR_AUTOFIX.resolve_autofix_candidates({"engine": "agy"}, agy_bin="", codex_bin="")
        self.assertEqual(cands_none, [])
        self.assertIn("not found", err_none)

        # 2) Full e2e attempt_bounded_autofix: agy 429 -> fallback agy soft-deny glitch -> codex CRLF edit ->
        #    auto LF normalize -> verify fail #1 -> codex in-sandbox self-repair -> verify pass #2 -> commit & push
        #    AND WinError 32 on temp cleanup does NOT mask "pushed"!
        src_repo = Path(tempfile.mkdtemp(prefix="kit-fb-src-"))
        try:
            def _git_real(cmd, cwd=None):
                return subprocess.run(list(cmd), cwd=str(cwd) if cwd else None, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)

            _git_real(["git", "init", "-b", "main", str(src_repo)])
            _git_real(["git", "-C", str(src_repo), "config", "user.name", "Tester"])
            _git_real(["git", "-C", str(src_repo), "config", "user.email", "tester@example.com"])
            (src_repo / "app").mkdir()
            (src_repo / "app/calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8", newline="\n")
            _git_real(["git", "-C", str(src_repo), "add", "-A"])
            _git_real(["git", "-C", str(src_repo), "commit", "-m", "base"])
            _git_real(["git", "-C", str(src_repo), "checkout", "-b", "fix/calc"])
            (src_repo / "app/calc.py").write_text("def add(a, b):\n    return a - b  # bug\n", encoding="utf-8", newline="\n")
            _git_real(["git", "-C", str(src_repo), "commit", "-am", "buggy"])
            head_sha = _git_real(["git", "-C", str(src_repo), "rev-parse", "HEAD"]).stdout.strip()
            _git_real(["git", "-C", str(src_repo), "update-ref", "refs/remotes/origin/fix/calc", head_sha])

            policy = json.loads((REPO_ROOT / ".autopilot/policy.json").read_text(encoding="utf-8"))
            policy["review"]["auto_fix"]["fallback_models"] = ["gemini-4-carbon-medium"]
            policy["review"]["auto_fix"]["fallback_engine"] = "codex"
            policy["review"]["auto_fix"]["max_verify_retries"] = 1
            policy["review"]["auto_fix"]["verify_command"] = ["{python}", "-c", "import app.calc as c; assert c.add(2, 3) == 5"]

            trace: list[str] = []
            posted_bodies: list[str] = []
            codex_calls = {"n": 0}
            verify_calls = {"n": 0}

            def _e2e_runner(cmd, **kw):
                c = list(cmd)
                s = " ".join(c)
                if c[0] == "git":
                    if " fetch " in s:
                        return subprocess.CompletedProcess(c, 0, "", "")
                    return _git_real(c, cwd=kw.get("cwd"))
                if c[0] == "gh" and "issues/55/comments" in s:
                    return subprocess.CompletedProcess(c, 0, "[]", "")
                if c[0] == "gh" and "git/ref/heads/" in s:
                    return subprocess.CompletedProcess(c, 0, json.dumps({"object": {"sha": head_sha}}), "")
                if c[0] == "agy":
                    mod = c[c.index("--model") + 1]
                    trace.append(f"agy:{mod}")
                    if mod == "gemini-4-neon-medium":
                        return subprocess.CompletedProcess(c, 3, "", "RESOURCE_EXHAUSTED (code 429)")
                    return subprocess.CompletedProcess(c, 0, json.dumps({"status": "SUCCESS", "num_turns": 1, "denied_actions": [{"action": "mcp", "display_name": "McpFast"}], "response": ""}), "")
                if c[0] == "codex":
                    codex_calls["n"] += 1
                    trace.append(f"codex:{codex_calls['n']}")
                    wd = Path(kw["cwd"])
                    out_p = Path(c[c.index("-o") + 1])
                    if codex_calls["n"] == 1:
                        # First pass writes BOM + CRLF and a still-incomplete fix so verify fails once
                        (wd / "app/calc.py").write_bytes(b"\xef\xbb\xbfdef add(a, b):\r\n    return a + b + 1\r\n")
                        out_p.write_text("applied initial edit", encoding="utf-8")
                    else:
                        # Second pass receives verify failure tail in prompt and fixes root cause cleanly
                        self.assertIn("Previous Local Verification Failure", kw.get("input_text", ""))
                        (wd / "app/calc.py").write_bytes(b"def add(a, b):\r\n    return a + b\r\n")
                        out_p.write_text("fixed off-by-one after verify feedback", encoding="utf-8")
                    return subprocess.CompletedProcess(c, 0, "", "")
                if "gh_bot.py" in s:
                    if " commit " in s:
                        wd = Path(c[c.index("--repo") + 1])
                        return _git_real(["git", "-C", str(wd), "-c", "user.name=Tester", "-c", "user.email=tester@example.com", "commit", "-m", c[c.index("-m") + 1]])
                    if " pr-comment " in s:
                        posted_bodies.append(Path(c[c.index("--body-file") + 1]).read_text(encoding="utf-8"))
                        return subprocess.CompletedProcess(c, 0, "", "")
                    if " push " in s:
                        trace.append("push")
                        return subprocess.CompletedProcess(c, 0, "", "")
                if len(c) >= 3 and c[1] == "-c" and "app.calc" in c[2]:
                    verify_calls["n"] += 1
                    return _git_real(c, cwd=kw.get("cwd"))
                raise AssertionError(f"unexpected command: {c}")

            orig_rmtree = PR_AUTOFIX._safe_rmtree
            created_tds: list[Path] = []

            def _simulate_locked_rmtree(path: Path, **kw):
                if path.name.startswith("pr-autopilot-fix-"):
                    created_tds.append(path)
                    return False  # simulate WinError 32 warn_only=True
                return orig_rmtree(path, **kw)

            with mock.patch.object(PR_AUTOFIX, "_safe_rmtree", side_effect=_simulate_locked_rmtree), contextlib.redirect_stderr(io.StringIO()):
                outcome, info = PR_AUTOFIX.attempt_bounded_autofix(
                    repo="Acme/demo",
                    pr_number=55,
                    pr_meta={"baseRefName": "main", "headRefName": "fix/calc", "headRefOid": head_sha, "isCrossRepository": False, "labels": [], "changedFiles": 1, "title": "fix(calc): add"},
                    pr_files=[{"filename": "app/calc.py", "additions": 1, "deletions": 1}],
                    head_sha=head_sha,
                    trigger="ci-failed",
                    failure_context="AssertionError: add(2, 3) != 5",
                    policy=policy,
                    repo_root=src_repo,
                    agy_bin="agy",
                    codex_bin="codex",
                    gh_bot_path=REPO_ROOT / "scripts/gh_bot.py",
                    run_url="https://github.com/Acme/demo/actions/runs/99999",
                    runner=_e2e_runner,
                )
            for td in created_tds:
                orig_rmtree(td, warn_only=True)

            self.assertEqual(outcome, "pushed", info)
            self.assertEqual(info["engine"], "codex")
            self.assertTrue(info["fallback_used"])
            self.assertEqual(info["verify_retries_used"], 1)
            self.assertEqual(verify_calls["n"], 2)
            self.assertIn("agy:gemini-4-neon-medium", trace)
            self.assertIn("agy:gemini-4-carbon-medium", trace)
            self.assertIn("codex:1", trace)
            self.assertIn("codex:2", trace)
            self.assertIn("push", trace)
            self.assertEqual(len(posted_bodies), 1)
            for needle in ("`codex`", "已降级", "含 1 次沙盒自纠", "https://github.com/Acme/demo/actions/runs/99999"):
                self.assertIn(needle, posted_bodies[0])

            # 3) Negative: verify self-repair touching protected path is rejected fail-closed (no push)
            def _prot_repair_runner(cmd, **kw):
                c = list(cmd)
                s = " ".join(c)
                if c[0] == "codex":
                    wd = Path(kw["cwd"])
                    out_p = Path(c[c.index("-o") + 1])
                    if "Previous Local Verification Failure" in kw.get("input_text", ""):
                        (wd / "AGENTS.md").write_text("# forbidden edit\n", encoding="utf-8")
                    else:
                        (wd / "app/calc.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
                    out_p.write_text("edited", encoding="utf-8")
                    return subprocess.CompletedProcess(c, 0, "", "")
                return _e2e_runner(c, **kw)

            policy_codex = json.loads(json.dumps(policy))
            policy_codex["review"]["auto_fix"]["engine"] = "codex"
            policy_codex["review"]["auto_fix"]["fallback_models"] = []
            policy_codex["review"]["auto_fix"]["fallback_engine"] = ""
            with contextlib.redirect_stderr(io.StringIO()):
                bad_out, bad_info = PR_AUTOFIX.attempt_bounded_autofix(
                    repo="Acme/demo",
                    pr_number=55,
                    pr_meta={"baseRefName": "main", "headRefName": "fix/calc", "headRefOid": head_sha, "isCrossRepository": False, "labels": [], "changedFiles": 1, "title": "fix(calc): add"},
                    pr_files=[{"filename": "app/calc.py", "additions": 1, "deletions": 1}],
                    head_sha=head_sha,
                    trigger="ci-failed",
                    failure_context="AssertionError: add(2, 3) != 5",
                    policy=policy_codex,
                    repo_root=src_repo,
                    codex_bin="codex",
                    gh_bot_path=REPO_ROOT / "scripts/gh_bot.py",
                    runner=_prot_repair_runner,
                )
            self.assertEqual((bad_out, bad_info["reason"]), ("escalate", "autofix-rejected"))
            self.assertTrue(any("protected path" in b for b in bad_info["blockers"]), bad_info)
        finally:
            PR_AUTOFIX._safe_rmtree(src_repo, warn_only=True)

    def test_codex_review_retry_and_autopilot_run_url(self) -> None:
        from unittest import mock

        schema = {"type": "object"}
        verdict = {"verdict": "APPROVE", "summary": "无阻塞问题", "blocking_findings": [], "advisory_notes": []}

        snap = Path(tempfile.mkdtemp(prefix="kit-codex-rev-"))
        try:
            (snap / "demo.py").write_text("x = 1\n", encoding="utf-8")

            # 1) Retries once on transient non-zero rc within wall-clock budget and succeeds
            calls = {"n": 0}
            ticks = iter([100.0, 220.0])

            def _flaky_codex(cmd, **_kw):
                calls["n"] += 1
                if calls["n"] == 1:
                    return subprocess.CompletedProcess(cmd, 1, "", "transient gateway 502")
                out_p = Path(cmd[cmd.index("-o") + 1])
                out_p.write_text(json.dumps(verdict, ensure_ascii=False), encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with contextlib.redirect_stderr(io.StringIO()):
                parsed, err = PR_REV.run_codex_exec("codex", "review", snapshot_dir=snap, schema=schema, model="m", effort="medium", timeout_sec=600, runner=_flaky_codex, clock_fn=lambda: next(ticks))
            self.assertEqual((parsed, err), (verdict, ""))
            self.assertEqual(calls["n"], 2)

            # 2) Never retries on read-only snapshot mutation or FileNotFoundError
            calls["n"] = 0

            def _mutating_codex(cmd, **_kw):
                calls["n"] += 1
                (snap / "demo.py").write_text("x = 999\n", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 1, "", "err")

            out_m, err_m = PR_REV.run_codex_exec("codex", "review", snapshot_dir=snap, schema=schema, model="m", effort="medium", timeout_sec=600, runner=_mutating_codex)
            self.assertIsNone(out_m)
            self.assertIn("read-only integrity violation", err_m)
            self.assertEqual(calls["n"], 1)

            calls["n"] = 0

            def _missing_bin(cmd, **_kw):
                calls["n"] += 1
                raise FileNotFoundError("codex not found")

            out_fnf, err_fnf = PR_REV.run_codex_exec("codex", "review", snapshot_dir=snap, schema=schema, model="m", effort="medium", timeout_sec=600, runner=_missing_bin)
            self.assertIsNone(out_fnf)
            self.assertIn("codex not found", err_fnf)
            self.assertEqual(calls["n"], 1)
        finally:
            PR_AUTOFIX._safe_rmtree(snap, warn_only=True)

        # 3) _resolve_current_run_url prefers current PR Autopilot GITHUB_RUN_ID over upstream PR Check URL
        with mock.patch.dict(os.environ, {"GITHUB_RUN_ID": "55555", "GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": "Acme/demo"}, clear=False):
            self.assertEqual(
                PR_REV._resolve_current_run_url("Acme/demo", "https://github.com/Acme/demo/actions/runs/11111"),
                "https://github.com/Acme/demo/actions/runs/55555",
            )
        with mock.patch.dict(os.environ, {"GITHUB_RUN_ID": ""}, clear=False):
            self.assertEqual(
                PR_REV._resolve_current_run_url("Acme/demo", "https://github.com/Acme/demo/actions/runs/11111"),
                "https://github.com/Acme/demo/actions/runs/11111",
            )

    def _init_temp_git_repo(self, files: dict[str, str], *, branch: str = "fix/sample") -> tuple[Path, str, object]:
        repo_dir = Path(tempfile.mkdtemp(prefix="kit-p01-repo-"))

        def _git(cmd, cwd=None):
            return subprocess.run(
                list(cmd),
                cwd=str(cwd) if cwd else None,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )

        _git(["git", "init", "-b", "main", str(repo_dir)])
        _git(["git", "-C", str(repo_dir), "config", "user.name", "Tester"])
        _git(["git", "-C", str(repo_dir), "config", "user.email", "tester@example.com"])
        for rel, content in files.items():
            fp = repo_dir / Path(*rel.split("/"))
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8", newline="\n")
        _git(["git", "-C", str(repo_dir), "add", "-A"])
        _git(["git", "-C", str(repo_dir), "commit", "-m", "base"])
        _git(["git", "-C", str(repo_dir), "checkout", "-b", branch])
        head_sha = _git(["git", "-C", str(repo_dir), "rev-parse", "HEAD"]).stdout.strip()
        _git(["git", "-C", str(repo_dir), "update-ref", f"refs/remotes/origin/{branch}", head_sha])
        return repo_dir, head_sha, _git

    def test_autofix_p0_review_whitelist_and_out_of_scope_rejection(self) -> None:
        src_repo, _, _git = self._init_temp_git_repo({
            "app/calc.py": "def add(a, b):\n    return a - b\n",
            "app/caller.py": "from app.calc import add\n\ndef compute():\n    return add(2, None)\n",
            "app/unrelated.py": "VALUE = 1\n",
            "tests/test_unrelated.py": "def test_unrelated():\n    assert True\n",
            "AGENTS.md": "# protected\n",
        })
        try:
            (src_repo / "app/calc.py").write_text("def add(a, b):\n    return a - b  # pr edit\n", encoding="utf-8", newline="\n")
            _git(["git", "-C", str(src_repo), "commit", "-am", "pr edit"])
            head_sha = _git(["git", "-C", str(src_repo), "rev-parse", "HEAD"]).stdout.strip()
            _git(["git", "-C", str(src_repo), "update-ref", "refs/remotes/origin/fix/sample", head_sha])

            policy = json.loads((REPO_ROOT / ".autopilot/policy.json").read_text(encoding="utf-8"))
            policy["review"]["auto_fix"]["engine"] = "codex"
            policy["review"]["auto_fix"]["fallback_models"] = []
            policy["review"]["auto_fix"]["fallback_engine"] = ""
            policy["review"]["auto_fix"]["run_verify"] = False

            review_md = PR_REV.render_review_markdown(
                {
                    "verdict": "REQUEST_CHANGES",
                    "summary": "调用方传入 None 触发 TypeError",
                    "blocking_findings": [
                        {
                            "severity": "P0",
                            "category": "runtime_crash",
                            "path": "app/caller.py",
                            "line": 4,
                            "in_diff": False,
                            "title": "调用方未传有效整数导致崩溃",
                            "evidence": "参考 `app/unrelated.py:1` 无关引用不应误放行",
                            "repro_input": "compute()",
                            "minimal_fix": "传入整数并补单测",
                        }
                    ],
                    "advisory_notes": [],
                },
                head_sha=head_sha,
                model="codex/gpt-6.3-astra",
                effort="medium",
            )

            posted: list[str] = []
            mode = {"case": "valid"}

            def _runner(cmd, **kw):
                c = list(cmd)
                s = " ".join(c)
                if c[0] == "git":
                    if " fetch " in s:
                        return subprocess.CompletedProcess(c, 0, "", "")
                    return _git(c, cwd=kw.get("cwd"))
                if c[0] == "gh" and "issues/61/comments" in s:
                    return subprocess.CompletedProcess(c, 0, "[]", "")
                if c[0] == "gh" and "git/ref/heads/" in s:
                    return subprocess.CompletedProcess(c, 0, json.dumps({"object": {"sha": head_sha}}), "")
                if c[0] == "codex":
                    wd = Path(kw["cwd"])
                    out_p = Path(c[c.index("-o") + 1])
                    if mode["case"] == "valid":
                        (wd / "app/calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8", newline="\n")
                        (wd / "app/caller.py").write_text("from app.calc import add\n\ndef compute():\n    return add(2, 3)\n", encoding="utf-8", newline="\n")
                        (wd / "tests/test_caller.py").write_text("from app.caller import compute\n\ndef test_compute():\n    assert compute() == 5\n", encoding="utf-8", newline="\n")
                        (wd / "devtools/tests").mkdir(parents=True, exist_ok=True)
                        (wd / "devtools/tests/test_calc.py").write_text("from app.calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8", newline="\n")
                    elif mode["case"] == "out_of_scope_prod":
                        (wd / "app/calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8", newline="\n")
                        (wd / "app/unrelated.py").write_text("VALUE = 2\n", encoding="utf-8", newline="\n")
                    elif mode["case"] == "unrelated_test":
                        (wd / "app/calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8", newline="\n")
                        (wd / "tests/test_unrelated.py").write_text("def test_unrelated():\n    assert False\n", encoding="utf-8", newline="\n")
                    elif mode["case"] == "delete_test":
                        (wd / "app/calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8", newline="\n")
                        (wd / "tests/test_unrelated.py").unlink()
                    out_p.write_text("applied edit", encoding="utf-8")
                    return subprocess.CompletedProcess(c, 0, "", "")
                if "gh_bot.py" in s:
                    if " commit " in s:
                        wd = Path(c[c.index("--repo") + 1])
                        return _git(["git", "-C", str(wd), "-c", "user.name=Tester", "-c", "user.email=tester@example.com", "commit", "-m", c[c.index("-m") + 1]])
                    if " pr-comment " in s:
                        posted.append(Path(c[c.index("--body-file") + 1]).read_text(encoding="utf-8"))
                        return subprocess.CompletedProcess(c, 0, "", "")
                    if " push " in s:
                        return subprocess.CompletedProcess(c, 0, "", "")
                raise AssertionError(f"unexpected command: {c}")

            pr_meta = {"baseRefName": "main", "headRefName": "fix/sample", "headRefOid": head_sha, "isCrossRepository": False, "labels": [], "changedFiles": 1, "title": "fix(calc): add"}
            pr_files = [{"filename": "app/calc.py", "additions": 1, "deletions": 1}]

            # 1) Valid: PR changed_files + P0 finding target file + deterministic companion tests allowed
            out_ok, info_ok = PR_AUTOFIX.attempt_bounded_autofix(
                repo="Acme/demo", pr_number=61, pr_meta=pr_meta, pr_files=pr_files, head_sha=head_sha,
                trigger="p0-review", failure_context=review_md, policy=policy, repo_root=src_repo,
                codex_bin="codex", gh_bot_path=REPO_ROOT / "scripts/gh_bot.py", runner=_runner,
            )
            self.assertEqual(out_ok, "pushed", info_ok)
            self.assertEqual(info_ok["changed_files"], ["app/calc.py", "app/caller.py", "devtools/tests/test_calc.py", "tests/test_caller.py"])
            self.assertEqual(info_ok["finding_ids"], ["P0:runtime_crash:app/caller.py:4"])
            self.assertEqual(len(posted), 1)
            self.assertIn("<!-- pr-autopilot-autofix-meta:", posted[0])

            # 2) Out-of-scope production file (even when mentioned inside finding prose) -> autofix-rejected
            for bad_case, expected_substr in (
                ("out_of_scope_prod", "out-of-scope file modified for p0-review: app/unrelated.py"),
                ("unrelated_test", "out-of-scope file modified for p0-review: tests/test_unrelated.py"),
                ("delete_test", "forbidden from deleting test file: tests/test_unrelated.py"),
            ):
                mode["case"] = bad_case
                out_bad, info_bad = PR_AUTOFIX.attempt_bounded_autofix(
                    repo="Acme/demo", pr_number=61, pr_meta=pr_meta, pr_files=pr_files, head_sha=head_sha,
                    trigger="p0-review", failure_context=review_md, policy=policy, repo_root=src_repo,
                    codex_bin="codex", gh_bot_path=REPO_ROOT / "scripts/gh_bot.py", runner=_runner,
                )
                self.assertEqual((out_bad, info_bad["reason"]), ("escalate", "autofix-rejected"), (bad_case, info_bad))
                self.assertTrue(any(expected_substr in b for b in info_bad["blockers"]), (bad_case, info_bad["blockers"]))
        finally:
            PR_AUTOFIX._safe_rmtree(src_repo, warn_only=True)

    def test_autofix_ci_failed_log_evidence_cap_and_whitelist(self) -> None:
        src_repo, _, _git = self._init_temp_git_repo({
            "app/calc.py": "def add(a, b):\n    return a + b\n",
            "pkg/caller1.py": "X1 = 1\n",
            "pkg/caller2.py": "X2 = 2\n",
            "pkg/caller3.py": "X3 = 3\n",
            "pkg/caller4.py": "X4 = 4\n",
            "other_pkg/caller1.py": "OTHER = 1\n",
            "main.py": "TOP = 1\n",
            "AGENTS.md": "# protected\n",
        })
        try:
            (src_repo / "app/calc.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8", newline="\n")
            _git(["git", "-C", str(src_repo), "commit", "-am", "edit calc"])
            head_sha = _git(["git", "-C", str(src_repo), "rev-parse", "HEAD"]).stdout.strip()
            _git(["git", "-C", str(src_repo), "update-ref", "refs/remotes/origin/fix/sample", head_sha])

            policy = json.loads((REPO_ROOT / ".autopilot/policy.json").read_text(encoding="utf-8"))
            policy["review"]["auto_fix"]["engine"] = "codex"
            policy["review"]["auto_fix"]["fallback_models"] = []
            policy["review"]["auto_fix"]["fallback_engine"] = ""
            policy["review"]["auto_fix"]["run_verify"] = False

            ci_log_3 = (
                'Traceback (most recent call last):\n'
                '  File "/usr/lib/python3.12/unittest/main.py", line 101, in runTests\n'
                '  File "/home/runner/work/demo/demo/pkg/caller1.py", line 10, in run\n'
                'D:/actions-runner/_work/demo/demo/pkg/caller2.py:25:5: TypeError\n'
                'Error in `pkg/caller3.py:8`: mismatch\n'
            )
            mode = {"case": "ok_3"}

            def _runner(cmd, **kw):
                c = list(cmd)
                s = " ".join(c)
                if c[0] == "git":
                    if " fetch " in s:
                        return subprocess.CompletedProcess(c, 0, "", "")
                    return _git(c, cwd=kw.get("cwd"))
                if c[0] == "gh" and "issues/62/comments" in s:
                    return subprocess.CompletedProcess(c, 0, "[]", "")
                if c[0] == "gh" and "git/ref/heads/" in s:
                    return subprocess.CompletedProcess(c, 0, json.dumps({"object": {"sha": head_sha}}), "")
                if c[0] == "codex":
                    wd = Path(kw["cwd"])
                    out_p = Path(c[c.index("-o") + 1])
                    if mode["case"] == "ok_3":
                        for rel in ("app/calc.py", "pkg/caller1.py", "pkg/caller2.py", "pkg/caller3.py"):
                            (wd / rel).write_text("# fixed\n", encoding="utf-8", newline="\n")
                        (wd / "tests").mkdir(exist_ok=True)
                        (wd / "tests/test_calc.py").write_text("def test_calc():\n    assert True\n", encoding="utf-8", newline="\n")
                    elif mode["case"] == "over_cap_4":
                        for rel in ("pkg/caller1.py", "pkg/caller2.py", "pkg/caller3.py", "pkg/caller4.py"):
                            (wd / rel).write_text("# fixed\n", encoding="utf-8", newline="\n")
                    elif mode["case"] == "stdlib_main_collision":
                        (wd / "main.py").write_text("TOP = 2\n", encoding="utf-8", newline="\n")
                    elif mode["case"] == "substring_collision":
                        (wd / "pkg/caller1.py").write_text("X1 = 99\n", encoding="utf-8", newline="\n")
                    elif mode["case"] == "untracked_non_test":
                        (wd / "pkg/new_rogue.py").write_text("ROGUE = 1\n", encoding="utf-8", newline="\n")
                    out_p.write_text("edited", encoding="utf-8")
                    return subprocess.CompletedProcess(c, 0, "", "")
                if "gh_bot.py" in s:
                    if " commit " in s:
                        wd = Path(c[c.index("--repo") + 1])
                        return _git(["git", "-C", str(wd), "-c", "user.name=Tester", "-c", "user.email=tester@example.com", "commit", "-m", c[c.index("-m") + 1]])
                    if " pr-comment " in s or " push " in s:
                        return subprocess.CompletedProcess(c, 0, "", "")
                raise AssertionError(f"unexpected command: {c}")

            pr_meta = {"baseRefName": "main", "headRefName": "fix/sample", "headRefOid": head_sha, "isCrossRepository": False, "labels": [], "changedFiles": 1, "title": "fix(calc): ci"}
            pr_files = [{"filename": "app/calc.py", "additions": 1, "deletions": 1}]

            # 1) <= 3 CI-log-cited in-repo files + companion test file passes cleanly
            out_ok, info_ok = PR_AUTOFIX.attempt_bounded_autofix(
                repo="Acme/demo", pr_number=62, pr_meta=pr_meta, pr_files=pr_files, head_sha=head_sha,
                trigger="ci-failed", failure_context=ci_log_3, policy=policy, repo_root=src_repo,
                codex_bin="codex", gh_bot_path=REPO_ROOT / "scripts/gh_bot.py", runner=_runner,
            )
            self.assertEqual(out_ok, "pushed", info_ok)
            self.assertEqual(info_ok["changed_files"], ["app/calc.py", "pkg/caller1.py", "pkg/caller2.py", "pkg/caller3.py", "tests/test_calc.py"])

            # 2) 4 extra CI-log files (> 3 cap) -> autofix-rejected
            mode["case"] = "over_cap_4"
            out_4, info_4 = PR_AUTOFIX.attempt_bounded_autofix(
                repo="Acme/demo", pr_number=62, pr_meta=pr_meta, pr_files=pr_files, head_sha=head_sha,
                trigger="ci-failed", failure_context=ci_log_3 + "\npkg/caller4.py:12: error\n",
                policy=policy, repo_root=src_repo, codex_bin="codex", gh_bot_path=REPO_ROOT / "scripts/gh_bot.py", runner=_runner,
            )
            self.assertEqual((out_4, info_4["reason"]), ("escalate", "autofix-rejected"))
            self.assertTrue(any("modified 4 extra CI-referenced files (max 3 allowed)" in b for b in info_4["blockers"]), info_4)

            # 3) Stdlib `/usr/lib/.../unittest/main.py` does NOT authorize repo top-level `main.py`
            mode["case"] = "stdlib_main_collision"
            out_sm, info_sm = PR_AUTOFIX.attempt_bounded_autofix(
                repo="Acme/demo", pr_number=62, pr_meta=pr_meta, pr_files=pr_files, head_sha=head_sha,
                trigger="ci-failed", failure_context=ci_log_3, policy=policy, repo_root=src_repo,
                codex_bin="codex", gh_bot_path=REPO_ROOT / "scripts/gh_bot.py", runner=_runner,
            )
            self.assertEqual((out_sm, info_sm["reason"]), ("escalate", "autofix-rejected"))
            self.assertTrue(any("without CI failure log evidence: main.py" in b for b in info_sm["blockers"]), info_sm)

            # 4) `other_pkg/caller1.py` in log does NOT authorize `pkg/caller1.py` via suffix collision
            mode["case"] = "substring_collision"
            out_sub, info_sub = PR_AUTOFIX.attempt_bounded_autofix(
                repo="Acme/demo", pr_number=62, pr_meta=pr_meta, pr_files=pr_files, head_sha=head_sha,
                trigger="ci-failed", failure_context="FAIL in other_pkg/caller1.py:4\n", policy=policy, repo_root=src_repo,
                codex_bin="codex", gh_bot_path=REPO_ROOT / "scripts/gh_bot.py", runner=_runner,
            )
            self.assertEqual((out_sub, info_sub["reason"]), ("escalate", "autofix-rejected"))
            self.assertTrue(any("without CI failure log evidence: pkg/caller1.py" in b for b in info_sub["blockers"]), info_sub)

            # 5) Brand-new untracked non-test file is rejected even if its string appears in log
            mode["case"] = "untracked_non_test"
            out_new, info_new = PR_AUTOFIX.attempt_bounded_autofix(
                repo="Acme/demo", pr_number=62, pr_meta=pr_meta, pr_files=pr_files, head_sha=head_sha,
                trigger="ci-failed", failure_context="missing pkg/new_rogue.py\n", policy=policy, repo_root=src_repo,
                codex_bin="codex", gh_bot_path=REPO_ROOT / "scripts/gh_bot.py", runner=_runner,
            )
            self.assertEqual((out_new, info_new["reason"]), ("escalate", "autofix-rejected"))
        finally:
            PR_AUTOFIX._safe_rmtree(src_repo, warn_only=True)

    def test_autofix_r2_context_injection_and_legacy_marker_compat(self) -> None:
        src_repo, _, _git = self._init_temp_git_repo({
            "app/calc.py": "def add(a, b):\n    return a - b\n\ndef mul(a, b):\n    return a + b\n",
        })
        try:
            (src_repo / "app/calc.py").write_text(
                "def add(a, b):\n    return a - b  # bug1\n\ndef mul(a, b):\n    return a + b  # bug2\n",
                encoding="utf-8",
                newline="\n",
            )
            _git(["git", "-C", str(src_repo), "commit", "-am", "introduce 2 bugs"])
            sha1 = _git(["git", "-C", str(src_repo), "rev-parse", "HEAD"]).stdout.strip()
            _git(["git", "-C", str(src_repo), "update-ref", "refs/remotes/origin/fix/sample", sha1])

            policy = json.loads((REPO_ROOT / ".autopilot/policy.json").read_text(encoding="utf-8"))
            policy["review"]["auto_fix"]["engine"] = "codex"
            policy["review"]["auto_fix"]["fallback_models"] = []
            policy["review"]["auto_fix"]["fallback_engine"] = ""
            policy["review"]["auto_fix"]["verify_command"] = ["{python}", "-c", "import app.calc"]

            r1_findings = [
                {"severity": "P0", "category": "runtime_crash", "path": "app/calc.py", "line": 2, "title": "add 减法错误", "evidence": "e", "repro_input": "r", "minimal_fix": "m"},
                {"severity": "P0", "category": "logic_or_protocol_error", "path": "app/calc.py", "line": 5, "title": "mul 加法错误", "evidence": "e", "repro_input": "r", "minimal_fix": "m"},
            ]
            r1_md = PR_REV.render_review_markdown({"verdict": "REQUEST_CHANGES", "summary": "两处错误", "blocking_findings": r1_findings, "advisory_notes": []}, head_sha=sha1, model="m", effort="medium")

            comments_db: list[dict[str, object]] = []
            captured_prompts: list[str] = []
            live_tip = {"sha": sha1}

            def _runner(cmd, **kw):
                c = list(cmd)
                s = " ".join(c)
                if c[0] == "git":
                    if " fetch " in s:
                        return subprocess.CompletedProcess(c, 0, "", "")
                    return _git(c, cwd=kw.get("cwd"))
                if c[0] == "gh" and "issues/63/comments" in s:
                    return subprocess.CompletedProcess(c, 0, json.dumps(comments_db), "")
                if c[0] == "gh" and "git/ref/heads/" in s:
                    return subprocess.CompletedProcess(c, 0, json.dumps({"object": {"sha": live_tip["sha"]}}), "")
                if c[0] == "codex":
                    captured_prompts.append(str(kw.get("input_text") or ""))
                    wd = Path(kw["cwd"])
                    out_p = Path(c[c.index("-o") + 1])
                    if len(captured_prompts) == 1:
                        # Round 1 fixes add() and shifts line count by 1, leaving mul() unclosed
                        (wd / "app/calc.py").write_text(
                            "# r1 fix header\ndef add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a + b  # bug2\n",
                            encoding="utf-8",
                            newline="\n",
                        )
                    else:
                        (wd / "app/calc.py").write_text(
                            "# r1 fix header\ndef add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n",
                            encoding="utf-8",
                            newline="\n",
                        )
                    out_p.write_text("fixed", encoding="utf-8")
                    return subprocess.CompletedProcess(c, 0, "", "")
                if "gh_bot.py" in s:
                    if " commit " in s:
                        wd = Path(c[c.index("--repo") + 1])
                        proc = _git(["git", "-C", str(wd), "-c", "user.name=Tester", "-c", "user.email=tester@example.com", "commit", "-m", c[c.index("-m") + 1]])
                        new_oid = _git(["git", "-C", str(wd), "rev-parse", "HEAD"]).stdout.strip()
                        # Mirror committed object back to src_repo so R2 clone sees R1 commit history
                        _git(["git", "-C", str(src_repo), "fetch", "--no-tags", str(wd), f"{new_oid}:refs/remotes/origin/fix/sample"])
                        return proc
                    if " pr-comment " in s:
                        body = Path(c[c.index("--body-file") + 1]).read_text(encoding="utf-8")
                        comments_db.append({"user": {"login": "pr-coder[bot]"}, "body": body})
                        return subprocess.CompletedProcess(c, 0, "", "")
                    if " push " in s:
                        wd = Path(c[c.index("--repo") + 1])
                        live_tip["sha"] = _git(["git", "-C", str(wd), "rev-parse", "HEAD"]).stdout.strip()
                        return subprocess.CompletedProcess(c, 0, "", "")
                if len(c) >= 3 and c[1] == "-c" and "import app.calc" in c[2]:
                    return _git(c, cwd=kw.get("cwd"))
                raise AssertionError(f"unexpected command: {c}")

            pr_files = [{"filename": "app/calc.py", "additions": 2, "deletions": 2}]
            out1, info1 = PR_AUTOFIX.attempt_bounded_autofix(
                repo="Acme/demo", pr_number=63,
                pr_meta={"baseRefName": "main", "headRefName": "fix/sample", "headRefOid": sha1, "isCrossRepository": False, "labels": [], "changedFiles": 1, "title": "fix(calc): ops"},
                pr_files=pr_files, head_sha=sha1, trigger="p0-review", failure_context=r1_md, review_findings=r1_findings,
                policy=policy, repo_root=src_repo, codex_bin="codex", gh_bot_path=REPO_ROOT / "scripts/gh_bot.py", runner=_runner,
            )
            self.assertEqual(out1, "pushed", info1)
            sha2 = info1["fix_sha"]
            self.assertNotEqual(sha1, sha2)

            # Verify structured round metadata + legacy marker compatibility (no double count)
            trusted = PR_AUTOFIX.trusted_marker_authors("Acme/demo")
            used_cnt, seen_set = PR_AUTOFIX.parse_autofix_markers_from_comments(comments_db, 63, trusted_authors=trusted)
            self.assertEqual((used_cnt, seen_set), (1, {sha1}))
            parsed_rounds = PR_AUTOFIX.parse_autofix_rounds_from_comments(comments_db, 63, trusted_authors=trusted)
            self.assertEqual(len(parsed_rounds), 1)
            self.assertEqual(parsed_rounds[0]["fix_sha"], sha2)
            self.assertEqual(parsed_rounds[0]["verify_result"], "passed")
            self.assertEqual(len(parsed_rounds[0]["finding_ids"]), 2)

            # Legacy-only marker comment also parses cleanly
            legacy_only = [{
                "user": {"login": "pr-coder[bot]"},
                "body": f"{PR_AUTOFIX.autofix_marker(99, 1, 'e' * 40, 'ci-failed')}\n- **基准 SHA**：`eeeeeeeeeeee` → **修复 SHA**：`ffffffffffff`\n",
            }]
            leg_rounds = PR_AUTOFIX.parse_autofix_rounds_from_comments(legacy_only, 99, trusted_authors=trusted)
            self.assertEqual((leg_rounds[0]["round"], leg_rounds[0]["fix_sha"], leg_rounds[0]["verify_result"]), (1, "ffffffffffff", "unknown"))

            # Round 2: first finding closed, second finding shifted to line 6 -> fingerprint differs, R2 runs with full R1 summary
            r2_findings = [
                {"severity": "P0", "category": "logic_or_protocol_error", "path": "app/calc.py", "line": 6, "title": "mul 加法错误", "evidence": "e", "repro_input": "r", "minimal_fix": "m"},
            ]
            r2_md = PR_REV.render_review_markdown({"verdict": "REQUEST_CHANGES", "summary": "剩 1 处错误", "blocking_findings": r2_findings, "advisory_notes": []}, head_sha=sha2, model="m", effort="medium")
            out2, info2 = PR_AUTOFIX.attempt_bounded_autofix(
                repo="Acme/demo", pr_number=63,
                pr_meta={"baseRefName": "main", "headRefName": "fix/sample", "headRefOid": sha2, "isCrossRepository": False, "labels": [], "changedFiles": 1, "title": "fix(calc): ops"},
                pr_files=pr_files, head_sha=sha2, trigger="p0-review", failure_context=r2_md, review_findings=r2_findings,
                policy=policy, repo_root=src_repo, codex_bin="codex", gh_bot_path=REPO_ROOT / "scripts/gh_bot.py", runner=_runner,
            )
            self.assertEqual(out2, "pushed", info2)
            self.assertEqual(info2["round"], 2)
            self.assertEqual(info2["round_meta"]["supersedes"], sha2)
            self.assertEqual(len(captured_prompts), 2)
            r2_prompt = captured_prompts[1]
            for expected_in_r2 in (
                "## Prior Auto-Fix Round Summary (Round 1)",
                f"`{sha1[:12]}..{sha2[:12]}`",
                "**Prior Trigger**: `p0-review`",
                "**Prior Local Verification**: `passed`",
                "**Carry-Over Unclosed Findings**: `P0:logic_or_protocol_error:app/calc.py:6`",
                "+# r1 fix header",
                "+    return a + b",
            ):
                self.assertIn(expected_in_r2, r2_prompt)
        finally:
            PR_AUTOFIX._safe_rmtree(src_repo, warn_only=True)

    def test_autofix_same_fingerprint_circuit_breaker_escalates_needs_human(self) -> None:
        # 1) Normalized fingerprint invariance under timestamp / SHA / line-number drift & sensitivity to distinct bugs
        log_r1 = (
            "2026-12-24T10:00:01.111Z Run #1001 commit aaaaaaaaaaaa\n"
            "FAIL: test_add (tests.test_calc.CalcTests.test_add)\n"
            '  File "/home/runner/work/demo/demo/app/calc.py", line 12, in add\n'
            "AssertionError: 5 != 6\n"
            "Process completed with exit code 1.\n"
        )
        log_r2_same = (
            "2026-12-24T10:08:55.999Z Run #1002 commit bbbbbbbbbbbb\n"
            "FAIL: test_add (tests.test_calc.CalcTests.test_add)\n"
            '  File "/home/runner/work/demo/demo/app/calc.py", line 16, in add\n'
            "AssertionError: 5 != 6\n"
            "Process completed with exit code 1.\n"
        )
        log_r2_diff = log_r2_same.replace("AssertionError", "ZeroDivisionError")
        fp1 = PR_AUTOFIX.compute_failure_fingerprint("ci-failed", log_r1)
        fp2 = PR_AUTOFIX.compute_failure_fingerprint("ci-failed", log_r2_same)
        fp_diff = PR_AUTOFIX.compute_failure_fingerprint("ci-failed", log_r2_diff)
        self.assertEqual(fp1, fp2)
        self.assertNotEqual(fp1, fp_diff)

        p0_f1 = [{"severity": "P0", "category": "runtime_crash", "path": "app/calc.py", "line": 12, "title": "空输入未判空"}]
        p0_f2_shifted = [{"severity": "P0", "category": "runtime_crash", "path": "app/calc.py", "line": 18, "title": "空输入未判空"}]
        self.assertEqual(
            PR_AUTOFIX.compute_failure_fingerprint("p0-review", "", review_findings=p0_f1),
            PR_AUTOFIX.compute_failure_fingerprint("p0-review", "", review_findings=p0_f2_shifted),
        )

        # 2) End-to-end run_autopilot on Round 2 trips circuit breaker -> needs-human WITHOUT cloning or calling LLM
        policy = json.loads((REPO_ROOT / ".autopilot/policy.json").read_text(encoding="utf-8"))
        sha1, sha2 = "1" * 40, "2" * 40
        r1_meta = PR_AUTOFIX.build_round_metadata(
            pr_number=64, round_num=1, base_sha=sha1, fix_sha=sha2, trigger="ci-failed",
            finding_ids=["step:test_add", "err:AssertionError", "file:app/calc.py"],
            changed_files=["app/calc.py"], verify_result="passed", failure_fingerprint=fp1,
        )
        r1_comment = {
            "user": {"login": "pr-coder[bot]"},
            "body": f"{PR_AUTOFIX.autofix_marker(64, 1, sha1, 'ci-failed')}\n{PR_AUTOFIX.autofix_round_meta_marker(r1_meta)}\n",
        }
        overview = {
            "number": 64, "title": "fix(calc): add", "url": "https://github.com/Acme/demo/pull/64",
            "state": "OPEN", "isDraft": False, "headRefName": "fix/calc", "headRefOid": sha2,
            "baseRefName": "main", "isCrossRepository": False, "author": {"login": "Anc9"},
            "labels": [], "changedFiles": 1, "reviews": [],
        }
        ev = {
            "workflow_run": {
                "id": 2002, "event": "pull_request", "head_sha": sha2, "conclusion": "failure",
                "html_url": "https://github.com/Acme/demo/actions/runs/2002",
                "pull_requests": [{"number": 64, "base": {"ref": "main"}}],
            }
        }
        escalated: list[tuple[str, list[str]]] = []

        def _cb_runner(cmd, **_kw):
            c = list(cmd)
            s = " ".join(c)
            if "issues/64/comments" in s:
                return subprocess.CompletedProcess(c, 0, json.dumps([r1_comment]), "")
            if "--log-failed" in s:
                return subprocess.CompletedProcess(c, 0, log_r2_same, "")
            if c[0] in ("git", "agy", "codex"):
                raise AssertionError(f"circuit breaker must trip before git clone or LLM execution: {c}")
            return subprocess.CompletedProcess(c, 0, "", "")

        with (
            mock.patch.object(PR_REV, "fetch_pr_overview", return_value=(overview, "")),
            mock.patch.object(PR_REV.merge_gate, "fetch_pr_files", return_value=([{"filename": "app/calc.py", "additions": 1, "deletions": 1}], "")),
            mock.patch.object(PR_REV, "escalate_needs_human", side_effect=lambda _r, _p, _s, st, bl, **_k: escalated.append((st, list(bl)))),
        ):
            rc, res = PR_REV.run_autopilot(repo="Acme/demo", policy=policy, event_data=ev, codex_bin_override="agy", runner=_cb_runner)

        self.assertEqual(rc, 0, res)
        self.assertEqual(res["status"], "needs-human")
        self.assertEqual(res["reason"], "autofix-circuit-breaker")
        self.assertEqual(res["failure_fingerprint"], fp2)
        self.assertEqual(res["rounds_used"], 1)
        self.assertEqual(len(escalated), 1)
        self.assertEqual(escalated[0][0], "autofix-circuit-breaker")
        self.assertTrue(any("identical normalized failure fingerprint" in b for b in escalated[0][1]))

    def test_autofix_stale_head_and_base_sha_round_idempotency(self) -> None:
        src_repo, _, _git = self._init_temp_git_repo({"app/calc.py": "def add(a, b):\n    return a - b\n"})
        try:
            (src_repo / "app/calc.py").write_text("def add(a, b):\n    return a - b  # bug\n", encoding="utf-8", newline="\n")
            _git(["git", "-C", str(src_repo), "commit", "-am", "bug"])
            sha1 = _git(["git", "-C", str(src_repo), "rev-parse", "HEAD"]).stdout.strip()
            _git(["git", "-C", str(src_repo), "update-ref", "refs/remotes/origin/fix/sample", sha1])
            sha2, sha3 = "b" * 40, "c" * 40

            policy = json.loads((REPO_ROOT / ".autopilot/policy.json").read_text(encoding="utf-8"))
            policy["review"]["auto_fix"]["engine"] = "codex"
            policy["review"]["auto_fix"]["fallback_models"] = []
            policy["review"]["auto_fix"]["fallback_engine"] = ""
            policy["review"]["auto_fix"]["run_verify"] = False
            pr_meta = {"baseRefName": "main", "headRefName": "fix/sample", "headRefOid": sha1, "isCrossRepository": False, "labels": [], "changedFiles": 1, "title": "fix: idemp"}
            pr_files = [{"filename": "app/calc.py", "additions": 1, "deletions": 1}]

            # 1) Existing base_sha+round claim (even on round 2 == max_rounds) returns superseded without invoking git/LLM
            r1_cm = {"user": {"login": "pr-coder[bot]"}, "body": PR_AUTOFIX.autofix_marker(65, 1, sha1, "ci-failed")}
            r2_cm = {"user": {"login": "pr-coder[bot]"}, "body": PR_AUTOFIX.autofix_marker(65, 2, sha2, "ci-failed")}

            def _preclaimed_runner(comments_list):
                def _run(cmd, **_kw):
                    if "issues/65/comments" in " ".join(cmd):
                        return subprocess.CompletedProcess(cmd, 0, json.dumps(comments_list), "")
                    raise AssertionError(f"must short-circuit idempotently before git/LLM: {cmd}")
                return _run

            out_dup1, info_dup1 = PR_AUTOFIX.attempt_bounded_autofix(
                repo="Acme/demo", pr_number=65, pr_meta=pr_meta, pr_files=pr_files, head_sha=sha1,
                trigger="ci-failed", failure_context="FAIL 1", policy=policy, repo_root=src_repo,
                codex_bin="codex", gh_bot_path=REPO_ROOT / "scripts/gh_bot.py", runner=_preclaimed_runner([r1_cm]),
            )
            self.assertEqual(out_dup1, "superseded", info_dup1)
            self.assertEqual(info_dup1["round"], 1)

            out_dup2, info_dup2 = PR_AUTOFIX.attempt_bounded_autofix(
                repo="Acme/demo", pr_number=65, pr_meta={**pr_meta, "headRefOid": sha2}, pr_files=pr_files, head_sha=sha2,
                trigger="ci-failed", failure_context="FAIL 2", policy=policy, repo_root=src_repo,
                codex_bin="codex", gh_bot_path=REPO_ROOT / "scripts/gh_bot.py", runner=_preclaimed_runner([r1_cm, r2_cm]),
            )
            self.assertEqual(out_dup2, "superseded", info_dup2)
            self.assertEqual(info_dup2["round"], 2)

            # Whereas genuinely unfixed post-R2 head sha3 still triggers autofix-exhausted -> needs-human
            out_exh, info_exh = PR_AUTOFIX.attempt_bounded_autofix(
                repo="Acme/demo", pr_number=65, pr_meta={**pr_meta, "headRefOid": sha3}, pr_files=pr_files, head_sha=sha3,
                trigger="ci-failed", failure_context="FAIL 3", policy=policy, repo_root=src_repo,
                codex_bin="codex", gh_bot_path=REPO_ROOT / "scripts/gh_bot.py", runner=_preclaimed_runner([r1_cm, r2_cm]),
            )
            self.assertEqual((out_exh, info_exh["reason"]), ("escalate", "autofix-exhausted"))

            # 2) Concurrent runner claims (sha1, round=1) while local codex edit is running -> pre-push re-check returns superseded (0 duplicate comments/pushes)
            comment_queries = {"n": 0}

            def _concurrent_claim_runner(cmd, **kw):
                c = list(cmd)
                s = " ".join(c)
                if c[0] == "git":
                    if " fetch " in s:
                        return subprocess.CompletedProcess(c, 0, "", "")
                    return _git(c, cwd=kw.get("cwd"))
                if c[0] == "gh" and "issues/65/comments" in s:
                    comment_queries["n"] += 1
                    payload = [] if comment_queries["n"] == 1 else [r1_cm]
                    return subprocess.CompletedProcess(c, 0, json.dumps(payload), "")
                if c[0] == "gh" and "git/ref/heads/" in s:
                    return subprocess.CompletedProcess(c, 0, json.dumps({"object": {"sha": sha1}}), "")
                if c[0] == "codex":
                    wd = Path(kw["cwd"])
                    (wd / "app/calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8", newline="\n")
                    Path(c[c.index("-o") + 1]).write_text("fixed", encoding="utf-8")
                    return subprocess.CompletedProcess(c, 0, "", "")
                if "gh_bot.py" in s:
                    raise AssertionError(f"must not commit/comment/push after concurrent round claim: {c}")
                raise AssertionError(f"unexpected command: {c}")

            out_race, info_race = PR_AUTOFIX.attempt_bounded_autofix(
                repo="Acme/demo", pr_number=65, pr_meta=pr_meta, pr_files=pr_files, head_sha=sha1,
                trigger="ci-failed", failure_context="FAIL", policy=policy, repo_root=src_repo,
                codex_bin="codex", gh_bot_path=REPO_ROOT / "scripts/gh_bot.py", runner=_concurrent_claim_runner,
            )
            self.assertEqual(out_race, "superseded", info_race)
            self.assertIn("concurrent auto-fix claim", info_race["reason"])
            self.assertEqual(comment_queries["n"], 2)

            # 3) Stale remote head before push -> returns superseded without committing or pushing
            def _stale_tip_runner(cmd, **kw):
                c = list(cmd)
                s = " ".join(c)
                if c[0] == "gh" and "git/ref/heads/" in s:
                    return subprocess.CompletedProcess(c, 0, json.dumps({"object": {"sha": sha2}}), "")
                if c[0] == "gh" and "issues/65/comments" in s:
                    return subprocess.CompletedProcess(c, 0, "[]", "")
                return _concurrent_claim_runner(c, **kw)

            out_stale, info_stale = PR_AUTOFIX.attempt_bounded_autofix(
                repo="Acme/demo", pr_number=65, pr_meta=pr_meta, pr_files=pr_files, head_sha=sha1,
                trigger="ci-failed", failure_context="FAIL", policy=policy, repo_root=src_repo,
                codex_bin="codex", gh_bot_path=REPO_ROOT / "scripts/gh_bot.py", runner=_stale_tip_runner,
            )
            self.assertEqual(out_stale, "superseded", info_stale)
            self.assertIn("PR head moved before push", info_stale["reason"])
        finally:
            PR_AUTOFIX._safe_rmtree(src_repo, warn_only=True)

    def test_p0_fix_requires_exact_head_rereview_before_merge_gate(self) -> None:
        policy = json.loads((REPO_ROOT / ".autopilot/policy.json").read_text(encoding="utf-8"))
        policy["merge_gate"]["auto_merge"]["fast_track_doc_pr"] = True
        sha0, sha1, sha2 = "0" * 40, "1" * 40, "2" * 40
        reviewers = MERGE_GATE.reviewer_logins_for("pr-reviewer[bot]")
        green_rollup = [{"__typename": "CheckRun", "workflowName": "PR Check", "name": "PR Gate (pr-gate)", "status": "COMPLETED", "conclusion": "SUCCESS"}]

        # 1) evaluate_merge_gate(require_review=False) STILL blocks new head sha2 when prior CHANGES_REQUESTED (or dismissed REQUEST_CHANGES) exists
        for prior_rev in (
            {"author": {"login": "pr-reviewer[bot]"}, "state": "CHANGES_REQUESTED", "commit": {"oid": sha1}, "submittedAt": "2026-12-24T01:00:00Z"},
            {"author": {"login": "pr-reviewer[bot]"}, "state": "DISMISSED", "body": "### 自动只读审阅：请求修改 · `REQUEST_CHANGES`", "commit": {"oid": sha1}, "submittedAt": "2026-12-24T01:00:00Z"},
        ):
            pr_unreviewed_new_head = {
                "state": "OPEN", "isDraft": False, "headRefOid": sha2, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
                "reviews": [
                    {"author": {"login": "pr-reviewer[bot]"}, "state": "APPROVED", "commit": {"oid": sha0}, "submittedAt": "2026-12-24T00:10:00Z"},
                    prior_rev,
                ],
                "statusCheckRollup": green_rollup,
            }
            verdict_blocked = MERGE_GATE.evaluate_merge_gate(pr_unreviewed_new_head, required_reviewers=reviewers, require_review=False)
            self.assertFalse(verdict_blocked["ok"], verdict_blocked)
            self.assertTrue(any("exact-head re-review required after prior CHANGES_REQUESTED" in b for b in verdict_blocked["blockers"]), verdict_blocked)

        # Adding exact-head APPROVED on sha2 satisfies the gate
        pr_approved_new_head = {
            "state": "OPEN", "isDraft": False, "headRefOid": sha2, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
            "reviews": [
                {"author": {"login": "pr-reviewer[bot]"}, "state": "CHANGES_REQUESTED", "commit": {"oid": sha1}, "submittedAt": "2026-12-24T01:00:00Z"},
                {"author": {"login": "pr-reviewer[bot]"}, "state": "APPROVED", "commit": {"oid": sha2}, "submittedAt": "2026-12-24T02:00:00Z"},
            ],
            "statusCheckRollup": green_rollup,
        }
        self.assertTrue(MERGE_GATE.evaluate_merge_gate(pr_approved_new_head, required_reviewers=reviewers, require_review=True)["ok"])

        # 2) run_autopilot suppresses doc-fast-track AND blocks --skip-review on sha2 after prior P0 CHANGES_REQUESTED
        doc_only_files = [{"filename": "docs/guide.md", "additions": 2, "deletions": 0}]
        overview_sha2 = {
            "number": 66, "title": "docs(guide): update after p0 revert", "url": "https://github.com/Anc9/pr-autopilot-kit/pull/66",
            "state": "OPEN", "isDraft": False, "headRefName": "docs/p0", "headRefOid": sha2, "baseRefName": "main",
            "isCrossRepository": False, "author": {"login": "Anc9"}, "labels": [], "changedFiles": 1,
            "reviews": [{"author": {"login": "pr-reviewer[bot]"}, "state": "CHANGES_REQUESTED", "commit": {"oid": sha1}, "submittedAt": "2026-12-24T01:00:00Z", "body": "P0 issue"}],
        }
        with (
            mock.patch.object(PR_REV, "fetch_pr_overview", return_value=(overview_sha2, "")),
            mock.patch.object(PR_REV.merge_gate, "fetch_pr_files", return_value=(doc_only_files, "")),
            mock.patch.object(PR_REV, "escalate_needs_human"),
            mock.patch.object(PR_REV.merge_gate, "execute_squash_merge", side_effect=AssertionError("must never merge without exact-head re-review")),
        ):
            rc_skip, res_skip = PR_REV.run_autopilot(repo="Anc9/pr-autopilot-kit", policy=policy, pr_number=66, skip_review=True, runner=lambda c, **_k: subprocess.CompletedProcess(c, 0, "", ""))
        self.assertEqual((rc_skip, res_skip["status"], res_skip["reason"]), (0, "needs-human", "merge-blocked"), res_skip)
        self.assertTrue(any("exact-head re-review approval" in b for b in res_skip["blockers"]), res_skip)

        # Without skip_review, doc-fast-track is NOT taken — AI review runs on sha2 and merges only after exact-head APPROVE
        review_ran = {"called": False}
        approved_gate = {**pr_approved_new_head, "baseRefName": "main", "isCrossRepository": False, "labels": [], "changedFiles": 1}
        with (
            mock.patch.object(PR_REV, "fetch_pr_overview", return_value=(overview_sha2, "")),
            mock.patch.object(PR_REV.merge_gate, "fetch_pr_files", return_value=(doc_only_files, "")),
            mock.patch.object(PR_REV, "find_codex_executable", return_value="codex"),
            mock.patch.object(PR_REV, "extract_git_archive_safe", return_value=(True, "")),
            mock.patch.object(PR_REV, "compute_pr_diff_bundle", return_value=("1 file", ["docs/guide.md"], "+ok", False, "")),
            mock.patch.object(PR_REV, "compute_incremental_diff", return_value=("+ok", False, True)),
            mock.patch.object(PR_REV, "run_codex_exec", side_effect=lambda *_a, **_k: (review_ran.__setitem__("called", True) or {"verdict": "APPROVE", "summary": "前序 P0 已关闭", "blocking_findings": [], "advisory_notes": []}, "")),
            mock.patch.object(PR_REV, "submit_bot_review", return_value=(True, False, "")),
            mock.patch.object(PR_REV, "_fetch_merge_gate_with_retry", return_value=(approved_gate, "")),
            mock.patch.object(PR_REV.merge_gate, "execute_squash_merge", return_value=(True, "merged")),
        ):
            rc_ft, res_ft = PR_REV.run_autopilot(repo="Anc9/pr-autopilot-kit", policy=policy, pr_number=66, runner=lambda c, **_k: subprocess.CompletedProcess(c, 0, "", ""))
        self.assertTrue(review_ran["called"])
        self.assertEqual((rc_ft, res_ft["status"], res_ft["review_action"]), (0, "merged", "submitted"), res_ft)

    def test_fetch_failed_run_log_transient_retry_and_non_transient_fail_fast(self) -> None:
        sleeps: list[float] = []
        calls = {"n": 0}

        def _flaky_log_runner(cmd, **_kw):
            calls["n"] += 1
            if calls["n"] <= 2:
                return subprocess.CompletedProcess(cmd, 1, "", "log not found: 162257405773\n")
            return subprocess.CompletedProcess(cmd, 0, "\x1b[31mFAILED (failures=1)\x1b[0m\n", "")

        txt, err = PR_AUTOFIX.fetch_failed_run_log(
            "Anc9/Bms-Agent",
            162257405773,
            retry_delays=(0.5, 1.0, 2.0),
            sleep_fn=sleeps.append,
            runner=_flaky_log_runner,
        )
        self.assertEqual(err, "")
        self.assertEqual(txt, "FAILED (failures=1)")
        self.assertEqual(calls["n"], 3)
        self.assertEqual(sleeps, [0.5, 1.0])

        # Exhausting all transient retries fails closed
        sleeps_exh: list[float] = []
        txt_e, err_e = PR_AUTOFIX.fetch_failed_run_log(
            "Anc9/Bms-Agent",
            162257405773,
            retry_delays=(0.25, 0.5),
            sleep_fn=sleeps_exh.append,
            runner=lambda c, **_k: subprocess.CompletedProcess(c, 1, "", "HTTP 404: log not found"),
        )
        self.assertEqual(txt_e, "")
        self.assertIn("log not found", err_e)
        self.assertEqual(sleeps_exh, [0.25, 0.5])

        # Non-transient error (e.g. HTTP 403 / auth error) fails immediately with 0 retries
        sleeps_perm: list[float] = []
        perm_calls = {"n": 0}

        def _perm_runner(cmd, **_kw):
            perm_calls["n"] += 1
            return subprocess.CompletedProcess(cmd, 1, "", "HTTP 403: Resource not accessible by integration")

        txt_p, err_p = PR_AUTOFIX.fetch_failed_run_log(
            "Anc9/Bms-Agent",
            162257405773,
            retry_delays=(1.0, 2.0),
            sleep_fn=sleeps_perm.append,
            runner=_perm_runner,
        )
        self.assertEqual(txt_p, "")
        self.assertIn("HTTP 403", err_p)
        self.assertEqual(perm_calls["n"], 1)
        self.assertEqual(sleeps_perm, [])

    def test_autofix_missing_origin_and_broken_repo_root_remote_clone_fallback_and_posix_rmtree(self) -> None:
        # 1) _safe_rmtree must not invoke non-unlink callbacks like os.open(path) without flags
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "sub"
            d.mkdir()
            open_called = {"bad": False}

            def _fake_os_open(p, flags):  # requires 2 positional args like POSIX os.open
                open_called["bad"] = True
                return 0

            def _fake_rmtree(_p, onexc=None, onerror=None):
                cb = onexc or onerror
                assert cb is not None
                if onexc is not None:
                    cb(_fake_os_open, str(d), PermissionError(13, "Permission denied"))
                else:
                    cb(_fake_os_open, str(d), (PermissionError, PermissionError(13, "Permission denied"), None))

            with mock.patch.object(PR_AUTOFIX.shutil, "rmtree", side_effect=_fake_rmtree):
                ok = PR_AUTOFIX._safe_rmtree(d, max_retries=2, retry_delay=0.0, warn_only=True)
            self.assertFalse(ok)
            self.assertFalse(open_called["bad"])

        # 2) Real git end-to-end test: missing `origin` on repo_root AND completely non-git repo_root
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            remote_bare = base / "remote.git"
            seed = base / "seed"
            subprocess.run(["git", "init", "--bare", str(remote_bare)], check=True, capture_output=True)
            subprocess.run(["git", "init", "-b", "main", str(seed)], check=True, capture_output=True)
            for k, v in (("user.name", "Tester"), ("user.email", "t@example.com")):
                subprocess.run(["git", "-C", str(seed), "config", k, v], check=True, capture_output=True)
            (seed / "app").mkdir()
            (seed / "app/calc.py").write_text("VALUE = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(seed), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(seed), "commit", "-m", "init main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(seed), "remote", "add", "origin", str(remote_bare)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(seed), "push", "-u", "origin", "main"], check=True, capture_output=True)

            subprocess.run(["git", "-C", str(seed), "checkout", "-b", "feat/no-origin"], check=True, capture_output=True)
            (seed / "app/calc.py").write_text("VALUE = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(seed), "commit", "-am", "pr change"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(seed), "push", "-u", "origin", "feat/no-origin"], check=True, capture_output=True)
            head_sha = subprocess.run(
                ["git", "-C", str(seed), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
            ).stdout.strip()

            # Case A: repo_root is a git repo on detached HEAD without local `main` and `origin` removed
            local_no_origin = base / "runner_no_origin"
            subprocess.run(["git", "clone", "--branch", "main", str(remote_bare), str(local_no_origin)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(local_no_origin), "checkout", "--detach", "HEAD"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(local_no_origin), "branch", "-D", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(local_no_origin), "remote", "remove", "origin"], check=True, capture_output=True)

            # Case B: repo_root is not a git repo at all (broken/empty checkout directory)
            broken_root = base / "broken_non_git_root"
            broken_root.mkdir()

            policy = json.loads((REPO_ROOT / ".autopilot/policy.json").read_text(encoding="utf-8"))
            policy["review"]["auto_fix"]["verify_command"] = [
                "{python}", "-c",
                "import subprocess; subprocess.run(['git', 'rev-parse', '--verify', 'origin/main'], check=True)",
            ]
            pr_meta = {
                "baseRefName": "main",
                "headRefName": "feat/no-origin",
                "headRefOid": head_sha,
                "isCrossRepository": False,
                "isDraft": False,
                "labels": [],
                "changedFiles": 1,
                "title": "fix(app): adjust value",
            }
            pr_files = [{"filename": "app/calc.py", "additions": 1, "deletions": 1}]

            for label, candidate_root in (("missing-origin", local_no_origin), ("non-git-root", broken_root)):
                pushed = {"count": 0}

                def _hybrid_runner(cmd, cwd=None, timeout=None, **_kw):
                    prog = Path(cmd[0]).name.lower()
                    s = " ".join(str(x) for x in cmd)
                    if prog.startswith("gh"):
                        if "issues/210/comments" in s and "--body-file" not in s:
                            return subprocess.CompletedProcess(cmd, 0, "[]", "")
                        if "git/ref/heads/feat/no-origin" in s:
                            return subprocess.CompletedProcess(cmd, 0, json.dumps({"object": {"sha": head_sha}}), "")
                        if "pr comment" in s:
                            return subprocess.CompletedProcess(cmd, 0, "", "")
                    if "gh_bot.py" in s:
                        if " commit " in s:
                            idx = cmd.index("--repo")
                            fdir = cmd[idx + 1]
                            for k, v in (("user.name", "Bot"), ("user.email", "bot@example.com")):
                                subprocess.run(["git", "-C", fdir, "config", k, v], check=True, capture_output=True)
                            subprocess.run(["git", "-C", fdir, "commit", "-m", "autofix"], check=True, capture_output=True)
                            return subprocess.CompletedProcess(cmd, 0, "", "")
                        if " pr-comment " in s:
                            return subprocess.CompletedProcess(cmd, 0, "", "")
                        if " push " in s:
                            pushed["count"] += 1
                            return subprocess.CompletedProcess(cmd, 0, "", "")
                    if cmd[0] == "agy":
                        assert cwd is not None
                        (Path(cwd) / "app/calc.py").write_text("VALUE = 3\n", encoding="utf-8")
                        return subprocess.CompletedProcess(cmd, 0, '{"result":"fixed"}', "")
                    return subprocess.run(cmd, cwd=cwd, timeout=timeout, capture_output=True, text=True, encoding="utf-8")

                with mock.patch.object(PR_AUTOFIX, "_github_https_remote_url", return_value=remote_bare.as_uri()):
                    outcome, info = PR_AUTOFIX.attempt_bounded_autofix(
                        repo="Anc9/Bms-Agent",
                        pr_number=210,
                        pr_meta=pr_meta,
                        pr_files=pr_files,
                        head_sha=head_sha,
                        trigger="p0-review",
                        failure_context="1. **[P0][logic_or_protocol_error] bad value** — `app/calc.py:1`",
                        policy=policy,
                        repo_root=candidate_root,
                        agy_bin="agy",
                        gh_bot_path=REPO_ROOT / "scripts/gh_bot.py",
                        runner=_hybrid_runner,
                    )
                self.assertEqual(outcome, "pushed", f"{label} failed: {info}")
                self.assertEqual(pushed["count"], 1, label)


if __name__ == "__main__":
    unittest.main()
