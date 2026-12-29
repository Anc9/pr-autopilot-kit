<div align="center">

# pr-autopilot-kit

**面向多 Agent 协作的通用、Fail-Closed 无人值守 GitHub PR 闭环套件**

当前版本：[VERSION](VERSION)（`1.10.0`）｜ [变更日志](CHANGELOG.md) ｜ [协作手册](docs/gh-bot-workflow.md) ｜ [策略模板](config/policy.example.json)

[![CI](https://github.com/Anc9/pr-autopilot-kit/actions/workflows/ci.yml/badge.svg)](https://github.com/Anc9/pr-autopilot-kit/actions/workflows/ci.yml)
![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![Stdlib First](https://img.shields.io/badge/Deps-Stdlib%20%2B%20cryptography%20(JWT)-0F766E?style=flat-square)
![Security](https://img.shields.io/badge/Design-Fail--Closed-1D4ED8?style=flat-square)
![Integration](https://img.shields.io/badge/Mode-SHA--Pinned%20%7C%20In--Tree-7C3AED?style=flat-square)
![Visibility](https://img.shields.io/badge/Repo-Public-16A34A?style=flat-square)

围绕**受信任 `main` 基线**与**最小权限多 GitHub App 隔离**，串联 PR 检查、纯发版快道、只读 AI 审阅、有界 2 轮沙盒自动修复、精确 SHA 合入门禁、Mermaid 实时状态卡、SemVer 原子发版与本地安全快进同步。

[闭环全景](#闭环全景) · [核心能力](#核心能力与安全边界) · [安全不变量](#安全不变量fail-closed) · [接入模式选型](#接入模式选型) · [快速接入指南](#快速接入指南) · [常用 CLI 速查](#常用-cli-速查) · [目录结构](#目录结构) · [本地自检](#本地自检与开发约定)

</div>

> [!IMPORTANT]
> **核心安全原则**：除 `scripts/gh_bot.py` 签发 RS256 JWT 优先使用 `cryptography`（缺失时自动回退至 `openssl` CLI）外，其余全部脚本为**纯 Python 标准库**。自动化门禁与审阅逻辑始终从**受信任的 `main` 基线**执行，`gh_bot.py` 刻意**不提供 `merge` 子命令**，未受信任的 PR 无法通过修改自身分支脚本或策略文件自降门禁。推荐采用**方案 B（SHA 锁定外置拉取）**以零引擎代码侵入的方式接入业务仓库。

## 闭环全景

```mermaid
flowchart LR
    PR["PR 创建 / 推送"] --> PC["PR Check<br/>单测 + 契约 + PR Gate"]
    PC -->|"失败 (非受保护路径)"| AF["有界自动修复<br/>最多 2 轮 · 隔离克隆 + 本地校验"]
    AF -->|"推送新提交"| PC
    PC -->|"全绿"| RV{"纯发版 PR?"}
    RV -->|"是 (仅 VERSION/CHANGELOG/README)"| MG["Merge Gate<br/>Squash + --match-head-commit"]
    RV -->|"否"| AI["受信任 main 只读 AI 审阅<br/>仅 P0 阻塞 · 强制源码证据"]
    AI -->|"P0 REQUEST_CHANGES"| AF
    AI -->|"APPROVED (0 P0)"| MG
    MG -->|"超 2 轮 / 受保护路径 / 冲突 / 异常"| NH["needs-human<br/>贴标签 + @owner 提醒"]
    MG -->|"全绿 + MERGEABLE"| RS["Auto Release & Changelog Sync<br/>SemVer 归档 + Tag + 删除远端分支"]
    RS --> LS["Local Sync (可选)<br/>ff-only-safe 快进 + 清理已合入分支"]
```

## 核心能力与安全边界

| 组件 | 脚本路径 | 核心职责与 Fail-Closed 护栏 |
| :--- | :--- | :--- |
| **多 Bot 凭据隔离** | `scripts/gh_bot.py` | 现签 1 小时单仓 GitHub App Installation Token；硬拦截仓内私钥/配置路径（支持跨仓 `--repo` 双重检查）；**刻意不提供 `merge` 子命令**；`push` 隔离 `core.hooksPath` 并附加 `--no-verify` |
| **合入门禁引擎** | `scripts/merge_gate.py` | 核验 PR 为 `OPEN`、非 Draft、`MERGEABLE`、审阅 Bot 对**精确 `headRefOid`** 最新有效 `APPROVED`、全部 `PR Check`（含 `PR Gate`）通过，以及 `protected_paths` / Fork / 急停标签护栏 |
| **无人值守闭环** | `scripts/pr_auto_review.py` | 支持 `--repo-root` 仓外运行与 `--policy` 自定义策略路径；内置纯发版 PR 快道、按 `headRefOid` 幂等去重、增量复审、严格 JSON Schema + 源码行号证据校验，异常兜底必发 `needs-human` |
| **有界自动修复** | `scripts/_pr_autofix.py` | 最多 `max_auto_fix_rounds` 轮（默认 2 轮）；优先同盘 `RUNNER_TEMP` 隔离克隆与 Windows 安全清理；`agy` 无头 `--no-server --sandbox` 显式拒绝 shell/MCP/web 工具防软拒，支持主模型 → 备用 `agy` 模型 → `codex` CLI 多级降级、LF/BOM 自动归一、同沙盒本地门禁失败自纠 1 次与防重放 HTML marker；仓外 `golden_drift_compare` 漂移自动跳过修复防误回滚 |
| **实时闭环状态卡** | `scripts/ci/pr_status_card.py` | 单条 PR 评论原地刷新 Mermaid 流程图与阶段耗时表；单调状态合并防并发回退；自动脱敏本机盘符与非 GitHub URL |
| **原子自动发版** | `scripts/release_sync.py`<br/>`scripts/ci/auto_release_changelog.py` | 按 Conventional Commits 自动计算 SemVer、归档 `CHANGELOG.md`、精确单行更新 `README.md` 前 10 行版本徽标；支持 `AUTOPILOT_POLICY_PATH` 与 `release.verify_scripts`；3 文件白名单 + 隔离工作树校验 + 原子非强制推送 |
| **合入后分支同步** | `scripts/sync_local.py`<br/>`scripts/ci/cleanup_merged_branches.py` | 兜底删除已合入同仓远端分支；可选在自托管机执行 `ff-only-safe` 快进主仓（绝不 `stash`/`reset`/`--force`）并仅清理无未推提交、无 `.gitignore` 残留产物的干净 worktree |

## 安全不变量（Fail-Closed）

1. **凭据零入仓**：GitHub App `config.json` 与 `.pem` 私钥必须位于仓库根目录之外，令牌仅存活于单次调用内存，绝不写入 `.git/config` 或日志。
2. **受保护元路径禁自动修复/合入**：修改 `.github/workflows/`、策略文件或拉取/门禁脚本的 PR（含重命名双端点与大小写无关匹配），CI 或审阅未通过时会打红色 `needs-human`；若 CI、AI 审阅与合入门禁已全部通过、仅需人工点击合入，则打绿色 `ready-to-merge` 并 `@owner` 等待确认合入；新提交推送或重新进入流水线时，遗留的 `needs-human` / `ready-to-merge` 会自动切换为蓝色 `autopilot-running`（`merge_gate.auto_merge.in_progress_label`，到达终态或跳过时清除，显式置空 `""` 则仅清除旧标签）。
3. **仅 `P0` 阻塞与有界循环**：默认仅必现崩溃、核心逻辑/协议错误、数据丢失、安全红线或 CI 失败（`P0`）阻塞合入；`P1`/`P2` 记入 `advisory_notes`；自动修复受持久化 HTML marker 硬上限约束，默认最多 2 轮。
4. **精确提交绑定防竞态**：审阅 `APPROVE`/`REQUEST_CHANGES` 强绑定 `--commit-id <HEAD_SHA>`，合入强绑定 `gh pr merge --squash --delete-branch --match-head-commit <HEAD_SHA>`，新推送立即令旧批准失效。
5. **纯发版直推最小白名单**：自动发版严格校验仅变更 `{VERSION, CHANGELOG.md, README.md 头部单行}` 且为纯 LF，禁止 `--force`；单独改 `README.md` 不会命中纯发版 PR 快道。
6. **子进程异常必告警**：所有外部 `git` / 校验命令统一捕获 `TimeoutExpired` 与 `OSError`，任何未知异常均 fail-closed 停车并由 Bot 评论 `@owner` + 自动指派 Assignee（避免主号自评被 GitHub 静默过滤）。

## 接入模式选型

自 **`v1.1.0`** 起，全部核心脚本均支持仓外运行（`--repo-root`、`--policy`、`AUTOPILOT_POLICY_PATH` 与 `verify_command` / `verify_scripts` 参数化），可按需选择以下两种方式：

| 对比维度 | 方案 B：运行时 SHA 锁定外置拉取（推荐） | 方案 A：直接拷贝脚本入仓 |
| :--- | :--- | :--- |
| **业务仓侵入度** | **极低**（业务仓仅保留策略 JSON、3 个 workflow、拉取器与 `gh_bot.py` 薄转发壳） | 中等（需拷贝 `scripts/` 下 9 个脚本） |
| **多仓维护与升级** | 只需修改拉取器中固定的 `KIT_REF` + 40 位 `KIT_SHA` 即可批量升级 | 逐仓手工同步脚本差异 |
| **供应链安全** | 按 40 位 Commit SHA 强校验检出至 `$RUNNER_TEMP`，零污染工作树；拉取器列入 `protected_paths` | 完全本地锁定在业务仓 Git 历史中 |
| **适用场景** | **大多数可访问 GitHub 的公/私有业务仓（含多仓复用）** | 完全断网离线环境，或需深度定制引擎内部逻辑 |

## 快速接入指南

### Step 1 · 选择接入方式

#### 方案 B（推荐）：SHA 锁定外置拉取

1. 在目标仓库放置策略文件（如 `.autopilot/policy.json`，或任意自定义路径如 `.ci/policy.json`）。
2. 在目标仓库新增一个纯标准库拉取脚本，在 CI 启动时将 `Anc9/pr-autopilot-kit` 检出到 `$RUNNER_TEMP/autopilot-kit-<short_sha>`（**注意**：`actions/checkout@v4` 不支持检出到 `GITHUB_WORKSPACE` 之外，因此推荐用 `git` 浅克隆 + `rev-parse HEAD` 核对完整 40 位 SHA）。
   - `Anc9/pr-autopilot-kit` 为公开仓，支持直接**匿名拉取**；若你在私有 Fork 中托管，可配置只读 Fine-Grained PAT（`Contents: Read-only`）经临时 `GIT_ASKPASS` 传入（如 Secret `AUTOPILOT_KIT_TOKEN`）。
3. 在 workflow 中将环境变量指向外部检出目录（如 `KIT_DIR`），以仓外模式调用：

```bash
# 只读审阅 + 有界修复 + 自动合入（运行在受信任 main 基线）
python -X utf8 -B "$KIT_DIR/scripts/pr_auto_review.py" autopilot \
  --repo-root "$GITHUB_WORKSPACE" \
  --policy "$GITHUB_WORKSPACE/.autopilot/policy.json" \
  --event-path "$GITHUB_EVENT_PATH" --json

# 合入后自动 SemVer 归档发版（内部自动透传 AUTOPILOT_POLICY_PATH）
python -X utf8 -B "$KIT_DIR/scripts/ci/auto_release_changelog.py" \
  --repo-root "$GITHUB_WORKSPACE" \
  --policy "$GITHUB_WORKSPACE/.autopilot/policy.json" \
  --event-path "$GITHUB_EVENT_PATH" --push
```

4. （可选）在目标仓库保留一个极简 `gh_bot.py` 薄转发壳，自动解析 `AUTOPILOT_KIT_DIR`、同级 `../pr-autopilot-kit` 或 `$RUNNER_TEMP` 缓存并转发 CLI 参数，同时把拉取脚本与转发壳加入 `merge_gate.auto_merge.protected_paths`。

#### 方案 A：直接拷贝入仓

1. 将本仓 `scripts/` 拷贝到目标仓库根目录。
2. 将 [config/policy.example.json](config/policy.example.json) 拷贝为 `.autopilot/policy.json`。
3. 将 `templates/.github/workflows/{pr-check.yml,pr-autopilot.yml,release-sync.yml}` 拷贝到目标仓库 `.github/workflows/`，按需调整 `pr-check.yml` 校验命令与 `runs-on` 标签。

### Step 2 · 配置策略 SSOT（`policy.json`）

| 策略键 | 默认示例 | 说明 |
| :--- | :--- | :--- |
| `repository` | `"YOUR_OWNER/YOUR_REPO"` | 目标 GitHub 仓库（`owner/repo`） |
| `review.bot_login` | `"your-reviewer[bot]"` | 只读审阅 GitHub App 登录名（强校验精确 `headRefOid` 批准） |
| `review.auto_fix.coder_login` | `"your-coder[bot]"` | 编码 / 自动修复 GitHub App 登录名 |
| `review.auto_fix.verify_command` | `["{python}", "-m", "pytest", "-q"]` | 自动修复推送前必须通过的本地验证命令（如 `pytest` / `npm test` / `go test`） |
| `review.auto_fix.fallback_models` | `["gemini-4-carbon-medium", "gemini-helium-medium"]` | 主修复模型遇到 429 配额耗尽或失败时依次切换的同引擎备用模型列表（设为 `[]` 可关闭） |
| `review.auto_fix.fallback_engine` | `"codex"` | 同引擎备用模型仍失败时的跨引擎降级目标（如 `"codex"`，配合可选 `fallback_codex_model` / `fallback_codex_effort`；设为 `""` 可关闭） |
| `review.auto_fix.max_verify_retries` | `1` | 本地 `verify_command` 失败时在同沙盒内将失败尾日志回灌自动修复引擎的自纠次数（默认 `1`，上限 `2`） |
| `review.max_auto_fix_rounds` | `2` | 同一 PR `ci-failed` + `p0-review` 合计最大自动修复轮数 |
| `review.block_on_severities` | `["P0"]` | 阻塞合入的严重级别列表（建议保持仅 `P0`） |
| `merge_gate.auto_merge.dry_run` | `true` | **首次接入建议保持 `true`**，验证首条测试 PR 后再改为 `false` |
| `merge_gate.auto_merge.in_progress_label` | `"autopilot-running"` | 新提交推送或重跑时用于替换遗留 `needs-human` / `ready-to-merge` 的蓝色进行中标签（`#0969DA`）；到达终态、跳过或合入时自动清除，显式设为 `""` / `null` 则仅清除旧标签而不新增 |
| `merge_gate.auto_merge.fast_track_doc_pr` | `false` | 显式开启后，仅修改非受保护、非 Agent 指令/提示词说明文档（如 `docs/**`、`README.md`）的 PR 可在 CI 全绿后走 `doc-fast-track` 跳过 AI 审阅 |
| `merge_gate.auto_merge.fast_track_version_sync` | `{"enabled": false, "required_files": [], "allowed_companion_files": ["README.md"]}` | 显式开启后，仅更新声明的纯数据版本钉选文件（如 `.autopilot/kit-version.json`、`KIT_VERSION`，拒绝脚本/workflow/受保护路径与删除重命名）及可选纯文档伴随文件时，走 `version-sync-fast-track` 跳过 AI 审阅 |
| `merge_gate.auto_merge.protected_paths` | `[".github/workflows/", ...]` | 触及后禁止自动修复与自动合入的受保护路径前缀 |
| `release.verify_scripts` | `[]` | 自动发版推送前在隔离工作树中执行的校验脚本列表 |
| `release.forbid_in_feature_pr` | `false` | 显式开启后，禁止非纯发版 PR 夹带修改 `VERSION` / `CHANGELOG.md`（交由合入后 `release-sync.yml` 自动更新）；同时在 `PR Autopilot` 调 AI/自动修复前、`merge_gate` 护栏及离线 `--check-feature-release-files` 中拦截 |
| `release.create_tags` | `true` | 是否在自动归档发版时校验、创建并推送 `vX.Y.Z` annotated Git Tag；设为 `false` 时仅原子更新 `VERSION`、`CHANGELOG.md` 与 `README.md` 头部版本徽标 |

### Step 3 · 在仓外配置双 GitHub App 凭据

参考 [config/gh-apps.config.example.json](config/gh-apps.config.example.json)，在自托管 Runner 机创建 `~/.config/pr-autopilot/gh-apps/config.json`（或经 `PR_AUTOPILOT_GH_APPS_CONFIG` / `--config` 指定）并妥善存放对应 `.pem` 私钥（**严禁放入任何 Git 仓库**）。

| 角色 | 推荐命名示例 | GitHub App 最小权限 |
| :--- | :--- | :--- |
| **Coder Bot**（推 PR / 自动修复） | `<owner>-pr-shipper`（`<owner>-pr-shipper[bot]`） | `Contents: write`、`Pull requests: write`、`Metadata: read`（若需改 workflow 再加 `Workflows: write`） |
| **Reviewer Bot**（独立只读审阅） | `<owner>-pr-reviewer`（`<owner>-pr-reviewer[bot]`） | `Contents: read`、`Pull requests: write`、`Metadata: read` |

> **提示**：GitHub App 改名后 `app_id` 与 `installation_id` 不变，只需同步更新仓外 `config.json` 的 `slug`/`login` 与策略文件中的 `bot_login`/`coder_login`，CLI 角色键（`--as <role>`）可保持不变以维持向后兼容。

### Step 4 · 凭据体检与 Dry-Run 演练

```bash
# 1) 验证双 Bot App 配置、私钥与安装令牌签发
python -X utf8 -B scripts/gh_bot.py check

# 2) 保持 policy.json 中 dry_run: true，演练单个 PR 的门禁与只读审阅
python -X utf8 -B scripts/pr_auto_review.py autopilot \
  --policy .autopilot/policy.json --pr <PR号> --dry-run --json
```

确认首条测试 PR 的 `PR Check → 只读审阅 → 状态卡` 符合预期后，再将 `merge_gate.auto_merge.dry_run` 改为 `false` 启用自动合入。

### Step 5 · 可选仓库变量与 PR 设置

- **仓库 Variables**（`Settings → Secrets and variables → Actions → Variables`）：
  - `AUTOPILOT_LOCAL_REPO_ROOT`：若希望发版后在自托管机自动快进本地 `main` 并清理已合入 worktree，填入本地仓库根目录；未设置时自动跳过。
- **仓库 Secrets**（仅方案 B 拉取私有 Fork 时需要）：
  - `AUTOPILOT_KIT_TOKEN`：仅对套件仓库授予 `Contents: Read-only` 的 Fine-Grained PAT。
- **Pull Requests 建议选项**（`Settings → General → Pull Requests`）：
  - 开启 **Allow squash merging**
  - 开启 **Automatically delete head branches**
  - 开启 **Always suggest updating pull request branches**

## 常用 CLI 速查

```bash
# 多 Bot 身份提交 / 推送 / 建 PR / 审阅 / 查看（PowerShell 5.1 推荐 UTF-8 无 BOM 文件传参）
python -X utf8 -B scripts/gh_bot.py commit --as coder --repo <worktree> -a --message-file msg.txt
python -X utf8 -B scripts/gh_bot.py push --as coder --repo <worktree> --branch feat/demo
python -X utf8 -B scripts/gh_bot.py pr-create --as coder --repo <worktree> --head feat/demo --base main --title "feat(demo): 新增能力" --body-file body.md
python -X utf8 -B scripts/gh_bot.py pr-review --as reviewer --pr <PR号> --approve --commit-id <HEAD_SHA> --body "审阅通过"
python -X utf8 -B scripts/gh_bot.py pr-view --pr <PR号>

# 只读检查合入门禁
python -X utf8 -B scripts/merge_gate.py --repo owner/repo --pr <PR号> --policy .autopilot/policy.json --json

# 刷新 PR 闭环 Mermaid 状态卡
python -X utf8 -B scripts/ci/pr_status_card.py update --stage pr-check --policy .autopilot/policy.json --pr <PR号>

# 零写入预演 SemVer 发版计划（支持通过 AUTOPILOT_POLICY_PATH 指定自定义策略路径）
python -X utf8 -B scripts/release_sync.py plan --repo-dir <repo> --pr <PR号> --title "feat(demo): 新增能力"

# 本地主仓安全快进与已合入分支/worktree 清理（清理校验需提供 GITHUB_TOKEN；可先加 --dry-run）
python -X utf8 -B scripts/sync_local.py --repo <repo> --json
python -X utf8 -B scripts/ci/cleanup_merged_branches.py --policy .autopilot/policy.json --local-repo <repo> --dry-run
```

## 目录结构

```text
pr-autopilot-kit/
├── .autopilot/policy.json                  # 本仓策略 SSOT（亦用于离线契约测试）
├── .github/workflows/ci.yml                # 本仓自身离线测试 CI（ubuntu-latest, Python 3.12）
├── config/
│   ├── policy.example.json                 # 目标仓库接入策略模板（默认 dry_run=true）
│   └── gh-apps.config.example.json         # 仓外多 Bot GitHub App 配置模板
├── docs/gh-bot-workflow.md                 # 多 Agent PR 审阅协作与凭据隔离手册
├── scripts/                                # 核心脚本引擎
│   ├── gh_bot.py                           # GitHub App 短时令牌签发与分权 CLI（无 merge）
│   ├── merge_gate.py                       # Fail-Closed 精确 SHA 合入门禁
│   ├── pr_auto_review.py                   # 受信任 main 无人值守审阅与闭环协调器
│   ├── _pr_autofix.py                      # 有界沙盒自动修复（同盘克隆 + 多级降级 + 自纠 + 防重放标记）
│   ├── pr_watch_check.py                   # 会话内只读被动 PR 监听探针（仅在终态提醒，避免与 Runner 抢修）
│   ├── release_sync.py                     # 确定性 SemVer 归档与 3 文件白名单原子发版
│   ├── sync_local.py                       # 本地主仓 ff-only-safe 无损快进工具
│   └── ci/
│       ├── pr_status_card.py               # 单评论原地刷新 Mermaid 状态卡
│       ├── auto_release_changelog.py       # GitHub Actions 自动发版包装器
│       └── cleanup_merged_branches.py      # 远端/本地已合入分支与干净 worktree 清理
├── templates/.github/workflows/            # 目标仓库开箱即用的 3 套 Workflow 模板
│   ├── pr-check.yml
│   ├── pr-autopilot.yml
│   └── release-sync.yml
├── tests/
│   ├── run_tests.py                        # 一键自检（UTF-8/LF + JSON + 脱敏扫描 + 单测）
│   └── test_autopilot_kit.py               # 覆盖全部核心脚本的离线单测套件
├── VERSION                                 # 当前 SemVer 主版本号
└── CHANGELOG.md                            # 变更日志
```

## 本地自检与开发约定

```bash
python -X utf8 -B tests/run_tests.py
```

- **编码与换行**：全部 `.py`、`.md`、`.json`、`.yml` 文件及 `VERSION` 强制 **UTF-8 无 BOM + 纯 LF（`\n`）**。
- **README 版本徽标约定**：`scripts/release_sync.py` 会校验 `README.md` **前 10 行内**精确命中 1 次 `[VERSION](VERSION)...\`X.Y.Z\``，发版时仅替换该单行。
- **脱敏门禁**：`tests/run_tests.py` 自动扫描私钥头、GitHub Token 模式、本机绝对路径与内网 IP；向公开仓库提交前严禁混入私有业务名或工作站路径。
- **Windows 自托管 Runner**：优先通过 `RUNNER_TEMP` 保证隔离克隆与工作区同盘（NTFS 硬链接）；PowerShell 5.1 传中文提交说明/正文时务必使用 UTF-8 无 BOM `--message-file` / `--body-file`。

> **延伸阅读**：[多 Agent 协作与凭据隔离手册](docs/gh-bot-workflow.md) · [变更日志](CHANGELOG.md) · [策略配置模板](config/policy.example.json) · [GitHub App 配置模板](config/gh-apps.config.example.json)
