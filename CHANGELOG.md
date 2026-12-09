# Changelog

所有面向仓库协作与自动化流水线的版本变更记录均按 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 与 [SemVer](https://semver.org/lang/zh-CN/) 维护。

## [Unreleased]

## [1.1.0] - 2026-12-09

### Features
- 全面支持**仓外运行模式（方案 B）**：`scripts/pr_auto_review.py autopilot` 新增 `--repo-root` 参数并在仓外调用时自动推断目标仓库根路径；`scripts/release_sync.py` 支持通过 `AUTOPILOT_POLICY_PATH` / `policy_path` 从任意自定义策略路径读取 `release.verify_scripts`；`scripts/ci/auto_release_changelog.py` 默认策略改为 `.autopilot/policy.json` 并自动向 `release_sync.py` 透传绝对策略路径；`scripts/gh_bot.py` 在传入 `--repo` 时同时校验凭据与 `.pem` 私钥均位于目标仓库外部。

## [1.0.0] - 2026-12-09

### Features
- 初始化 `pr-autopilot-kit` 通用无人值守 GitHub Actions PR 闭环套件，支持多 Bot GitHub App 身份隔离（`scripts/gh_bot.py`）、Fail-Closed 合并门禁（`scripts/merge_gate.py`）、受信任 `main` 只读 AI 审阅与有界 2 轮沙盒自动修复（`scripts/pr_auto_review.py` + `scripts/_pr_autofix.py`）、实时原地刷新 Mermaid 闭环状态卡（`scripts/ci/pr_status_card.py`）、原子 SemVer 自动发版归档（`scripts/release_sync.py` + `scripts/ci/auto_release_changelog.py`）与合入后本地 `ff-only-safe` 同步及分支清理（`scripts/sync_local.py` + `scripts/ci/cleanup_merged_branches.py`）。
- 全面参数化仓库名、审阅/提交 Bot 身份、受保护路径、本地校验命令（`auto_fix.verify_command` / `release.verify_scripts`）与 `RUNNER_TEMP` 同盘克隆隔离，内置超时兜底通知与仓外基线漂移跳过修复保护。
