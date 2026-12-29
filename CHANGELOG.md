# Changelog

所有面向仓库协作与自动化流水线的版本变更记录均按 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 与 [SemVer](https://semver.org/lang/zh-CN/) 维护。

## [Unreleased]

## [1.10.0] - 2026-12-24

> **PR #1**（`feat(autofix)`）：收紧自动修复文件半径并补齐跨轮记忆与指纹熔断

### Added（新增）
- 为 `scripts/_pr_autofix.py` 落地触发器分级文件白名单（`p0-review` / `ci-failed`）与测试文件禁删保护，越界一律返回 `autofix-rejected`。（#1）
- 新增 `autofix-round/1` 结构化跨轮元数据持久化评论、首检与推前二次 `base_sha + round` 幂等核对，以及第 2 轮起自动注入上轮 `base_sha..fix_sha` diff 摘要与未关闭 finding 的跨轮记忆机制。（#1）
- 新增纯函数归一化失败指纹 `compute_failure_fingerprint`，连续两轮命中相同失败指纹直接熔断转人工（`autofix-circuit-breaker`）；同步在 `scripts/merge_gate.py` 与 `scripts/pr_auto_review.py` 封堵 P0 打回后绕过 exact-head 复审的路径，并补齐 6 项合同单测。（#1）

## [1.9.1] - 2026-12-22

### Fixed
- 修复 `tests/test_autopilot_kit.py` 中 `test_autofix_fallback_chain_and_verify_self_repair` 的模拟提交命令未显式传入 `-c user.name` / `-c user.email`，在无全局 Git 身份配置的 `ubuntu-latest` CI 环境中触发 `empty ident name` 失败的问题。

## [1.9.0] - 2026-12-22

### Features
- 为 `scripts/_pr_autofix.py` 新增**多级引擎/模型降级链**与**同沙盒本地门禁自纠**：
  - 新增 `resolve_autofix_candidates()` 与 `run_codex_fix()`（`codex exec -s workspace-write -c approval_policy=never --ephemeral`），当主模型遭遇 `429 / RESOURCE_EXHAUSTED` 配额耗尽、非零退出或软拒空回复时，依次自动降级至 `fallback_models`（默认 `gemini-4-carbon-medium`、`gemini-helium-medium`）并最终降级至 `fallback_engine`（默认 `codex` CLI）；对深思后主动说明原因并零改动的拒修不盲目切换。
  - 新增 `normalize_fix_workspace_lf()`，在 `inspect_fix_workspace()` 前自动将非受保护修改文本文件归一化为 UTF-8 无 BOM + 纯 LF（受保护路径与符号链接仍保持 fail-closed 拦截）。
  - 本地 `verify_command` 首次失败时，支持在同沙盒内将失败尾日志回灌当前引擎自纠 `max_verify_retries` 次（默认 `1`，上限 `2`）后再验证推送。
- 将 `scripts/pr_watch_check.py` 改为**默认纯被动监听模式**：`PR Check` 失败且 Runner 自动修复未暂停时返回 `action: "noop"` + `waiting_for_autofix: true`（不拉取失败日志、不触发会话内抢修），仅在 `MERGED` / `CLOSED` / `ready-to-merge` / `needs-human` 终态提醒并取消定时巡检（保留 `--notify-check-failures` 兼容旧模式）。
- 同步将 `.autopilot/policy.json`、`config/policy.example.json`、`scripts/pr_auto_review.py` 及 `scripts/ci/pr_status_card.py` 的默认审阅模型更新为 `codex/gpt-6.3-astra`（`medium`），并在状态卡中展示实际执行修复的引擎/模型。

### Fixed
- 修复无头 `agy` 自动修复（`scripts/_pr_autofix.py`）在 Turn 1 调用 `agy-fast` MCP 工具触发软拒而零改动退出的问题：将 `agy-settings.json` 拒绝规则补齐为 `["command(*)", "mcp(*)", "read_url(*)", "execute_url(*)", "download_url(*)"]`，收紧 prompt 明确禁调 MCP/Web/Shell 工具，并在预算内对软拒/空回复自动重试 1 次。
- 修复 Windows 自托管 Runner 上 `agy` 共享语言服务残留孤儿进程及 `.git/objects/pack/*.idx` 只读文件导致 `TemporaryDirectory.__exit__` 抛出 `WinError 32` / `WinError 5` 覆盖真实修复结果的问题：`_build_agy_cmd()` 默认附加 `--no-server`，所有临时工作区统一切换为 `mkdtemp` + `_safe_rmtree()`（只读 `chmod` + 有界重试 + `warn_only=True` 非致命告警）。
- 修复 `scripts/pr_auto_review.py` 的两个稳定性问题：`run_codex_exec()` 增加预算内 1 次瞬时故障重试（只读快照篡改与二进制缺失不重试）；新增 `_resolve_current_run_url()`，暂停/就绪/修复评论优先链接当前 `PR Autopilot` 运行日志（`GITHUB_RUN_ID`）而非上游 `PR Check` 日志。

## [1.8.1] - 2026-12-10

### Fixed
- 修复 `scripts/merge_gate.py` 中 `_evaluate_checks()` 将条件作业（如首次 `opened` PR 上因作业级 `if:` 跳过的 `sync-label` / `Mark Autopilot Running Label`）上报的 `COMPLETED / SKIPPED` 误判为阻塞项导致门禁失败（`guardrail-blocked`）的问题：仅对**非必过且具名**的 `CheckRun` 放行 `COMPLETED / SKIPPED`（不计入 `passed_required`）；`PR Gate (pr-gate)`、显式 `required_checks`（含首尾空白规范化匹配）及无名条目仍严格要求 `COMPLETED / SUCCESS`，`StatusContext` 仍严格要求 `SUCCESS`，`FAILURE` / `CANCELLED` / `NEUTRAL` / `TIMED_OUT` 与全 `SKIPPED` 汇总均保持 fail-closed 拦截。在 `tests/test_autopilot_kit.py` 新增 `test_evaluate_checks_allows_only_non_required_skipped_check_runs` 覆盖上述正负向场景。

## [1.8.0] - 2026-12-10

### Features
- 新增可选且默认关闭（fail-closed）的普通 PR 版本文件防夹带开关 **`release.forbid_in_feature_pr`**，防止启用合入后自动发版的仓库因旧基线覆盖或手工改动在非纯发版 PR 中夹带 `VERSION` / `CHANGELOG.md`：
  - `scripts/merge_gate.py` 抽离 `_release_allowed_set()` 并新增 `resolve_forbid_release_in_feature_pr()`、`evaluate_feature_pr_release_files()` 与离线 CLI 模式 `--check-feature-release-files`（支持 `--policy`、`--base-ref`、`--repo-root`、`--json`，解析 `git -c core.quotepath=false diff --name-status -z <base-ref>...HEAD` 含重命名/复制记录）；非纯发版 PR 触及 `VERSION` / `CHANGELOG.md`（大小写无关、覆盖 `previous_filename` 双端点与截断列表）时返回硬阻塞及 `git checkout origin/<default_branch> -- ...` 恢复提示，并在 `evaluate_auto_merge_guardrails()` 中以 `manual_merge_only=False` 输出 `release_file_hits`；普通 PR 单独修改 `README.md` 及仅改 `release.allowed_files` 的纯发版 PR 正常放行。
  - `scripts/pr_auto_review.py` 在 `ci-failed` 自动修复与 AI 只读审阅之前前置校验 `evaluate_feature_pr_release_files()`，命中即暂停并返回 `guardrail-blocked`，避免浪费自动修复或审阅额度。
  - `templates/.github/workflows/pr-check.yml` 补充 `Guard against release files in feature PRs` 步骤，`.autopilot/policy.json`、`config/policy.example.json` 与 `README.md` 同步补充字段及说明，`tests/test_autopilot_kit.py` 新增 `test_forbid_release_files_in_feature_pr` 覆盖正负向策略、Autopilot 短路与真实临时 Git 仓库 CLI 检查。

## [1.7.2] - 2026-12-10

### Fixed
- 修复 `scripts/pr_auto_review.py` 无头只读 `agy` 审阅在遇到疑似分支分叉/版本回退 diff 时，尝试调用 `read_file("<snapshot>/.git/logs/HEAD")` 触发 `print` 模式 `soft-deny`（`denied=[read_file:ReadFile]`），进而取消同批并行调用并以空 `response` / 缺失 `structured_output` 提前退出（`reviewer-error`）的问题：新增 `_build_headless_review_settings(snapshot_dir)`，将 `--settings` 显式拒绝规则扩展为 `command(*)`、`write_file(*)`、`read_url(*)`、`execute_url(*)`、`download_url(*)`、`mcp(*)` 及快照 `.git` 绝对/相对路径 `read_file(...)`；同时在 `run_agy_exec()` 首轮 prompt 与重试提示中明确声明工作区为 `git archive` 导出的无 `.git` 纯源码快照，禁止读取 `.git/` 及快照外路径，并同步更新 `tests/test_autopilot_kit.py` 断言。

## [1.7.1] - 2026-12-10

### Fixed
- 修复 Windows 下 `agy.exe` 虽已启用 `CREATE_NO_WINDOW + SW_HIDE`，但其内部每 15 分钟派生的后台自更新子进程（`auto_updater.go:372`）仍向当前桌面弹出可见 `ConsoleWindowClass` 空黑框的问题：`scripts/pr_auto_review.py` 新增 `_is_agy_cmd()` 与 Windows 专用纯标准库 `ctypes` 封装 `_run_win_hidden_desktop()`，在 `_default_run()` 中仅对 `agy` CLI 调用（同时覆盖只读审阅与 `scripts/_pr_autofix.py` 自动修复）经 `CreateDesktopW("pr-autopilot-hidden", ..., 0x000F00CF, None)` 与 `STARTUPINFOW.lpDesktop` 复用单个不切屏的隐藏桌面（叠加 `CREATE_NO_WINDOW` + `SW_HIDE`、`CreatePipe` 仅继承子端句柄、锁保护句柄生命周期与 `CancelIoEx` 超时/退出后最多 `10s` 管道排空，不强杀后台自更新，`finally` 释放桌面句柄）；若 `CreateDesktopW` 打开失败则自动回退至原有 `CREATE_NO_WINDOW + SW_HIDE`。在 `tests/test_autopilot_kit.py` 扩展 `test_default_run_uses_create_no_window_only_for_agy`，实证覆盖路由、回退、UTF-8 管道/退出码、`CREATE_NEW_CONSOLE` 孙进程隐藏桌面继承（调用方桌面新增可见控制台为 `0`）与超时中断。

## [1.7.0] - 2026-12-09

### Features
- 新增可配置的自动发版打标开关 **`release.create_tags`（默认 `true`，向后兼容）**，支持下游仓库在自动归档 PR 时仅原子更新 `VERSION`、`CHANGELOG.md` 与 `README.md` 头部版本徽标而不创建/推送 Git Tag：
  - `scripts/release_sync.py` 新增 `resolve_create_tags()`（按 `policy_path` → `AUTOPILOT_POLICY_PATH` → `.autopilot/policy.json` 读取，默认 `True`，非布尔值或损坏策略 JSON fail-closed 报错）以及 `plan` / `apply` 子命令的 `--no-tags` 参数；关闭后跳过 `VERSION` 与最新 Git Tag 的漂移/祖先链校验与远端 Tag 冲突检测，不调用 annotated tag 创建逻辑，`git push --atomic` 仅推送 `refs/heads/<branch>` 并在推后执行 `git fetch --no-tags` 同步（commit 信息仍保留 `chore(release): vX.Y.Z`）。
  - `scripts/ci/auto_release_changelog.py` 对 `release.create_tags` 做严格布尔校验，为 `false` 时向 `release_sync.py apply` 显式透传 `--no-tags`，返回 JSON 附带 `create_tags`，并在无 Tag 时将 Step Summary 渲染为 `(no tag)` 与 `v<version>`。
  - `scripts/ci/pr_status_card.py` 在 `rel.tag` 为空时按 `v<version>` 回退，保留顶部状态摘要中的 `(vX.Y.Z)` 版本展示。
  - `.autopilot/policy.json`（保持 `true` 以供下游钉选 Tag 拉取）、`config/policy.example.json` 与 `README.md` 同步补充字段与说明；`tests/test_autopilot_kit.py` 新增 `test_release_create_tags_disabled_skips_tag_check_and_push` 回归单测。

## [1.6.0] - 2026-12-09

### Features
- 新增可配置的进行中状态标签 **`in_progress_label`（默认蓝色 `autopilot-running`，`#0969DA`）**，在重新推送或重跑流水线期间及时替换遗留的 `needs-human` / `ready-to-merge` 标签，并在终态、跳过或合入后自动清除：
  - `scripts/merge_gate.py` 新增 `resolve_status_labels()` 并在 `evaluate_auto_merge_guardrails()` 中返回 `in_progress_label`；省略该键时默认 `autopilot-running`，显式设为 `""` / `null` 或与 `escalation_label` / `ready_to_merge_label` / `block_labels` 冲突时仅清除旧标签而不追加新标签。
  - `scripts/ci/pr_status_card.py` 新增 `--stage pr-check-start`（同仓活跃 PR 立即替换过期终态标签，删除失败时不追加防双标并存）与 `--no-label-sync`（同时对 `merge_gate.auto_merge.dry_run=true` 静默跳过写标签）；在 `pr-check`、`autopilot-start` 同步切换标签，在 `autopilot-end` 无 JSON 回执崩溃与 `release-sync`（覆盖运行中人工直接合入）兜底移除残留 `autopilot-running`，并保留 `hold` / `do-not-merge` / `wip` 等急停标签与过期 `head_sha` 防误覆盖守卫。
  - `scripts/pr_auto_review.py` 在进入只读 AI 审阅或 `_run_autofix()` 前（非 `dry-run`）兜底切换 `autopilot-running` 并在内存中追踪当前标签状态与 `added_in_progress` 标记；`autofix-pushed` 后统一挂上 `autopilot-running`；到达 `merged` / `ready-to-merge` / `needs-human`（含 `main()` 未捕获异常兜底）及 `non-OPEN` / 非目标基线 / Draft / `block_labels` / 未被取代的 `CANCELLED` 跳过分支时自动清除，`superseded` 时保留交由新运行接管。
  - `templates/.github/workflows/pr-check.yml` 新增与 `verify` 并行的受信任 `main` 基线 `sync-label` job（仅针对同仓 `synchronize` / `reopened` 事件调用 `--stage pr-check-start`）；`templates/.github/workflows/pr-autopilot.yml` 在 `workflow_dispatch` 开启 `dry_run=true` 时透传 `--no-label-sync`。
  - `.autopilot/policy.json`、`config/policy.example.json`、`README.md` 与 `docs/gh-bot-workflow.md` 同步补充 `in_progress_label` 配置与说明；`tests/test_autopilot_kit.py` 新增 `test_in_progress_label_lifecycle_and_templates` 全链路回归单测。

## [1.5.0] - 2026-12-09

### Features
- 新增可选且默认关闭（fail-closed）的**纯说明文档快道（`doc-fast-track`）**与**纯版本文件同步快道（`version-sync-fast-track`）**：
  - `scripts/merge_gate.py` 新增 `FAST_TRACK_ACTIONS`、`is_pure_doc_pr()`、`is_pure_version_sync_pr()` 与统一入口 `evaluate_fast_track()`（优先级 `release-fast-track` > `version-sync-fast-track` > `doc-fast-track`），并抽离 `_collect_pr_file_endpoints()` 复用空列表与 `changedFiles` 截断拦截；`is_pure_doc_pr()` 强制拒绝受保护路径（含重命名 `previous_filename`）及 Agent 指令/提示词/技能文档（`AGENTS.md`、`CLAUDE.md`、`GEMINI.md`、`SKILL.md`、`copilot-instructions.md` 与 `skills`/`prompts`/`.agents`/`.claude`/`.gemini`/`.codex` 目录段）；`is_pure_version_sync_pr()` 强制 `required_files` 为非受保护、非 `.github/`、非 `.env*` 的精确纯数据版本文件（拒绝 `.py`/`.sh`/`.yml` 等脚本误配）、`allowed_companion_files` 仅允许非指令纯说明文档，并禁止 `removed`/`renamed` 与仅改伴随文档的 PR。
  - `scripts/pr_auto_review.py` 接入 `evaluate_fast_track()`，命中后跳过快照隔离与 AI 审阅并写入对应快道 marker；`scripts/ci/pr_status_card.py` 新增 `FAST_TRACK_COPY` 与兼容旧卡片的可选字段 `fast_track_kind`；`scripts/pr_watch_check.py` 将新快道状态纳入 `NON_PAUSE_MARKER_STATUSES` 防止误报 `notify_needs_human`。
  - `.autopilot/policy.json`、`config/policy.example.json` 与 `README.md` 补充 `fast_track_doc_pr` 和 `fast_track_version_sync` 配置项及说明，`tests/test_autopilot_kit.py` 新增 `test_doc_and_version_sync_fast_tracks_fail_closed` 覆盖正负向契约与端到端快道合入。

## [1.4.1] - 2026-12-09

### Fixed
- 修复 `scripts/pr_auto_review.py` 的只读审阅 `run_agy_exec()` 偶发返回 `agy print response missing dict structured_output (status=SUCCESS, turns=1)` 的问题：对齐 `run_agy_fix()` 注入会话级临时 `--settings` 显式拒绝 `command(*)`（保留 `--mode plan --sandbox`）并收紧 prompt 禁止调用任何终端命令；支持从带前导说明文字的 fenced JSON 块中提取含 `verdict` 的对象（仍经 `validate_review_payload()` 严格校验）；复用 `_pr_autofix._summarize_agy_output()` 透出 `cid`、`denied_actions`、`response` 与 `stderr` 诊断摘要；并在剩余总超时预算 `>= 60s` 且快照未被改动时，对 `empty stdout` / 缺失 `structured_output` 执行 1 次自动只读重试。

### Changed
- 将工作流与模板中的 `actions/checkout` 与 `actions/setup-python` 统一升级至 `v7`（`bfd621e`）。

## [1.4.0] - 2026-12-09

### Features
- 新增纯标准库只读单 PR 会话巡检脚本 `scripts/pr_watch_check.py`（`76e2ca9`）：单次 `gh pr view` 返回紧凑 JSON `action`（`done_merged` / `done_closed` / `notify_ready` / `notify_pr_check_failed` / `notify_needs_human` / `noop` / `error`），支持按 `PR + head_sha` 落盘去重、附带非 `pr-gate` 失败日志尾行及按 SHA / 时间戳过滤旧标签与旧暂停标记，并复用 `pr_status_card` 与 `pr_auto_review` 真实输出补充回归单测。
- 新增通用下游发版通知工作流 `.github/workflows/notify-downstream.yml`：推送 `v*.*.*` 标签（内联严格稳定 SemVer 正则校验，跳过预发布标签）或手动 `workflow_dispatch` 时，以 `permissions: {}` 从加密 Secrets `DOWNSTREAM_DISPATCH_REPOS` 与 `DOWNSTREAM_DISPATCH_TOKEN` 读取配置（逐项 `::add-mask::`，日志仅输出序号与 HTTP 状态码，未配置时自动跳过），向下游发送 `repository_dispatch` 事件 `autopilot-kit-released`，并在 `tests/test_autopilot_kit.py` 补充安全与语法契约单测。

## [1.3.3] - 2026-12-09

### Fixed
- 修复 `scripts/ci/pr_status_card.py` 在 PR 推送新 `head_sha` 后遗留旧提交 `Auto-Fix` 节点状态（如 `0/2 ❌ 修复失败`）的问题：`apply_pr_check()` 与 `apply_autopilot_start()` 检测到 `head_sha` 变更时通过 `_reset_for_new_head()` / `_reset_stale_autofix()` 将非 `已推送` 等待重跑的旧 `autofix` 状态复位为 `wait`（`未触发`）并清空旧 `run_id` / `run_url`（保留 `autofix_round / autofix_max` 与 `history`）；同时在 `merged`、`ready-to-merge`、`dry-run-ready` 收口时通过 `_settle_autofix_on_pass()` 清理 `autofix_round == 0` 下残留的非 `wait` 状态，并在 `tests/test_autopilot_kit.py` 补充对应离线回归单测。

## [1.3.2] - 2026-12-09

### Fixed
- `scripts/gh_bot.py` 的 `cmd_push()` 新增 `_extraheader_reset_args()`，推送时同步清除继承自 `.git/config` 或全局配置的 `http.extraheader` 与目标源站 `http.<origin>/.extraheader`（`http.<origin>.extraheader`），避免在共享 `actions/checkout` 配置的 worktree / 工作区内推送时被只读 `GITHUB_TOKEN` 请求头抢占 `core.askPass` 导致 `403 Write access to repository not granted`；在 `tests/test_autopilot_kit.py` 补充对应离线回归单测。

## [1.3.1] - 2026-12-09

### Fixed
- Windows 下在 `scripts/pr_auto_review.py` 的 `_default_run()` 中新增 `_win_spawn_kwargs()`，仅对 `agy` / `agy.exe` / `agy.cmd` / `agy.bat` 子进程（同时覆盖 AI 审阅与有界自动修复）启用 `creationflags=subprocess.CREATE_NO_WINDOW`（保留 `SW_HIDE`；非 Windows 平台保持零额外参数），避免仅靠 `SW_HIDE` 复用父进程控制台时弹出 `agy` 控制台窗口，同时保持 `git` / `python` / `gh` 等高频调用的 `SW_HIDE` 低冷启动开销；在 `tests/test_autopilot_kit.py` 补充对应离线回归单测。

## [1.3.0] - 2026-12-09

### Features
- 区分「异常需排查（`needs-human`）」与「全部通过待点合入（`ready-to-merge`）」：
  - `scripts/merge_gate.py` 的 `evaluate_auto_merge_guardrails()` 新增 `manual_merge_only` 与可选配置项 `merge_gate.auto_merge.ready_to_merge_label`（默认 `ready-to-merge`），仅当护栏命中受保护元路径、改动规模阈值或 `auto_merge.enabled=false` 且无任何 fail-closed / Fork / 急停标签阻断时置为 `True`。
  - `scripts/pr_auto_review.py` 在 `gate_v["ok"]` 与 `guard_v["manual_merge_only"]` 同时满足时返回 `status="ready-to-merge"`（`reason="protected-path-confirm"` / `"manual-merge-required"`），自动打绿色 `ready-to-merge`（`#0E8A16`）标签、移除遗留 `needs-human` 标签并发送「已就绪待合入」评论；反之若门禁未过或发生异常，仍打红色 `needs-human` 并清除遗留 `ready-to-merge` 标签。
  - `scripts/ci/pr_status_card.py` 新增 `ready` 状态（青绿色 `#0f766e` 节点、`✅ 待点合入`、`审阅与门禁已通过，等待点击合入`、`待确认项` 提示行），并在手动合入后由 `apply_release_sync()` 平滑收敛至 `已合入`。

## [1.2.3] - 2026-12-09

### Fixed
- `scripts/_pr_autofix.py` 在 `agy` 以 `rc=0` 退出时保留结构化诊断摘要（`status`、`num_turns`、`duration_seconds`、`conversation_id`、`denied_actions`、`response` 首尾摘录 700 字符及 `stderr` 尾部 200 字符；兼容非 JSON 与空输出），当触发 `auto-fix produced no file changes` 时输出到 `stderr` 并附加到暂停 `blockers`，避免静默吞掉无改动原因。
- `scripts/_pr_autofix.py` 的 `_build_agy_cmd()` 支持可选 `--settings`，`run_agy_fix()` 注入会话级临时配置显式拒绝 `command(*)`（严格保留 `--mode accept-edits --sandbox`，不放宽权限），并同步收紧 prompt 约束明确禁止调用任何终端命令（含只读命令），避免 headless 模式下触发交互权限软拒绝而以 `rc=0` 空回复中止；在 `tests/test_autopilot_kit.py` 补充对应离线回归单测。

## [1.2.2] - 2026-12-09

### Changed
- 将模板 `templates/.github/workflows/pr-autopilot.yml` 的 `concurrency` 下沉至 `jobs.autopilot`，`group` 改为按 PR 号 / 分支名隔离（保留 `cancel-in-progress: false` 与 `queue: max`），并在 `if` 中跳过 `cancelled` / `skipped` 的 `PR Check` 回调，支持多 Runner 场景下不同 PR 并行审阅与合入、同一 PR 严格串行不丢单。

### Fixed
- 为 `scripts/merge_gate.py` 的 `execute_squash_merge` 增加 GitHub 瞬时竞态错误 `base branch was modified` 的有限退避重试（默认最多 3 次，保留 `--match-head-commit`，真实冲突或 `head` 漂移立即失败），降低多 PR 并行同秒合入时误报 `needs-human` 的概率。

## [1.2.1] - 2026-12-09

### Fixed
- Windows 下为 `scripts/` 全部 23 处 `subprocess.run` 调用统一透传 `STARTUPINFO(STARTF_USESHOWWINDOW, SW_HIDE)`（非 Windows 平台保持零额外参数），避免自托管 Runner 以无控制台方式托管时调用 `agy.exe` / `git` / `gh` / `openssl` 弹出黑色命令行窗口。

## [1.2.0] - 2026-12-09

### Fixed
- 修复 3 处 P0 缺陷：`pr_auto_review.py` 升级告警统一透传 `reviewer_role` 避免 `@owner` 通知被静默过滤；`merge_gate.py` 改为先加载策略并校验仓库与审阅 Bot 登录名；`release_sync.py` 返回隔离工作树实跑 `checks_run` 并防御 `repo_root=None`。
- 加固边界与准确度：审阅行号上界校验、UTF-8 换行边界截断 diff、提交审阅后 GraphQL 同步重试、超时兜底、`+` refspec 兼容 force-push 分支、`cleanup_merged_branches.py` 解耦 `--sync-local` 与分支删除开关，以及 `pr_status_card.py` 单 Job 兼容与 `external-golden-drift` / `blocked-by-label` 状态收口。

### Changed
- 合并 `gh pr view` 单次 GraphQL 查询（`GH_PR_FULL_FIELDS`）、提前拦截 `block_labels`、`_snapshot_tree` 改用 `os.scandir`、`git rev-parse --git-dir` 单次查询并剪枝 `__pycache__` 清理。
- 原地精简四大核心脚本（`release_sync.py`、`pr_status_card.py`、`pr_auto_review.py`、`_pr_autofix.py`），净减约 4,560 行（移除 `--bare-cache`，保留原 CLI、安全门禁与隔离工作树原子发版契约）。
- 补强策略模板 `protected_paths`、`README.md` 双模式接入指南与 `templates/.github/workflows/` 细节（含 `pr-autopilot.yml` `concurrency.queue: max`），并补充对应离线回归单测。

## [1.1.0] - 2026-12-09

### Features
- 全面支持**仓外运行模式（方案 B）**：`scripts/pr_auto_review.py autopilot` 新增 `--repo-root` 参数并在仓外调用时自动推断目标仓库根路径；`scripts/release_sync.py` 支持通过 `AUTOPILOT_POLICY_PATH` / `policy_path` 从任意自定义策略路径读取 `release.verify_scripts`；`scripts/ci/auto_release_changelog.py` 默认策略改为 `.autopilot/policy.json` 并自动向 `release_sync.py` 透传绝对策略路径；`scripts/gh_bot.py` 在传入 `--repo` 时同时校验凭据与 `.pem` 私钥均位于目标仓库外部。

## [1.0.0] - 2026-12-09

### Features
- 初始化 `pr-autopilot-kit` 通用无人值守 GitHub Actions PR 闭环套件，支持多 Bot GitHub App 身份隔离（`scripts/gh_bot.py`）、Fail-Closed 合并门禁（`scripts/merge_gate.py`）、受信任 `main` 只读 AI 审阅与有界 2 轮沙盒自动修复（`scripts/pr_auto_review.py` + `scripts/_pr_autofix.py`）、实时原地刷新 Mermaid 闭环状态卡（`scripts/ci/pr_status_card.py`）、原子 SemVer 自动发版归档（`scripts/release_sync.py` + `scripts/ci/auto_release_changelog.py`）与合入后本地 `ff-only-safe` 同步及分支清理（`scripts/sync_local.py` + `scripts/ci/cleanup_merged_branches.py`）。
- 全面参数化仓库名、审阅/提交 Bot 身份、受保护路径、本地校验命令（`auto_fix.verify_command` / `release.verify_scripts`）与 `RUNNER_TEMP` 同盘克隆隔离，内置超时兜底通知与仓外基线漂移跳过修复保护。
