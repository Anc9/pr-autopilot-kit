# pr-autopilot-kit

> 当前版本：[VERSION](VERSION) `1.1.0` · 查看变更日志：[CHANGELOG.md](CHANGELOG.md)

面向多 Agent GitHub 协作的**通用、Fail-Closed 无人值守 PR 审阅、有界自动修复、安全合入、SemVer 自动发版与状态卡套件**（除 `gh_bot.py` 签发 RS256 JWT 需要 `cryptography` 外，其余脚本全量纯 Python 标准库）。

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

| 组件 | 路径 | 核心职责与 Fail-Closed 护栏 |
| :--- | :--- | :--- |
| 多 Bot 凭据隔离 | `scripts/gh_bot.py` | 现签 1 小时单仓 GitHub App Token，**严禁私钥/配置入仓**，刻意**不提供 `merge` 子命令**，推送时强制隔离 `core.hooksPath` |
| 合入门禁引擎 | `scripts/merge_gate.py` | 强制核验 `OPEN`、非 Draft、`MERGEABLE`、审阅 Bot 对**精确 `headRefOid`** 最新有效 `APPROVED`、`PR Gate` 全绿及 `protected_paths` / Fork / `hold` 护栏 |
| 无人值守闭环 | `scripts/pr_auto_review.py` | 始终从受信任 `main` 运行，支持纯发版 PR 快道、增量复审、JSON Schema + 真实行号证据校验、异常兜底必发 `needs-human` 通知 |
| 有界自动修复 | `scripts/_pr_autofix.py` | 最多 `max_auto_fix_rounds` 轮（默认 2 轮），同盘 `RUNNER_TEMP` 隔离克隆、`--sandbox` 沙盒、可配置 `verify_command` 本地门禁、先登记防重放标记再推送、仓外基线漂移跳过修复防误回滚 |
| 实时闭环状态卡 | `scripts/ci/pr_status_card.py` | 单评论原地刷新 Mermaid 流程图与阶段耗时表，单调状态合并防并发回退，自动脱敏本机盘符与非 GitHub URL |
| 原子自动发版 | `scripts/release_sync.py`<br/>`scripts/ci/auto_release_changelog.py` | 按 Conventional Commits 自动计算 SemVer、归档 `CHANGELOG.md`、精确单行更新 `README.md` 版本徽标，3 文件白名单 + 隔离工作树校验 + 原子快进推送 |
| 合入后分支同步 | `scripts/sync_local.py`<br/>`scripts/ci/cleanup_merged_branches.py` | 删除已合入同仓远端分支；可选在自托管机执行 `ff-only-safe` 快进主仓（绝不 `stash`/`reset`/`--force`）并仅清理无未推提交的干净 worktree |

## 快速接入目标仓库（5 步）

1. **拷贝引擎与模板**：
   - 将 `scripts/` 拷贝到目标仓库根目录（保持 `scripts/` 或调整 workflow 内路径）。
   - 将 `config/policy.example.json` 拷贝为 `.autopilot/policy.json`，修改 `repository`、`review.bot_login`、`review.auto_fix.coder_login`、`review.auto_fix.verify_command`（如 `["{python}", "-m", "pytest", "-q"]`、`["npm", "test"]`、`["go", "test", "./..."]`）与 `merge_gate.auto_merge.protected_paths`。
   - 将 `templates/.github/workflows/{pr-check.yml,pr-autopilot.yml,release-sync.yml}` 拷贝到目标仓库 `.github/workflows/`，按需调整 `pr-check.yml` 的校验命令与 `runs-on` 自托管标签。
2. **在仓库外配置 GitHub App 凭据**（严禁放入 Git 仓库）：
   - 参考 `config/gh-apps.config.example.json`，在自托管 Runner 机创建 `~/.config/pr-autopilot/gh-apps/config.json`（或通过环境变量 `PR_AUTOPILOT_GH_APPS_CONFIG` 指定路径）与对应的 `.pem` 私钥。
   - 最小权限推荐：
     - **Coder Bot**：`Contents: write`、`Pull requests: write`、`Metadata: read`
     - **Reviewer Bot**：`Contents: read`、`Pull requests: write`、`Metadata: read`
3. **验证凭据与演练模式（Dry-Run）**：
   - 本机运行 `python -X utf8 -B scripts/gh_bot.py check` 验证双 Bot App 签名与安装权限。
   - 首次接入保持 `.autopilot/policy.json` 中 `merge_gate.auto_merge.dry_run: true`，跑通首个测试 PR 的 `PR Check → 只读审阅 → 状态卡` 后，再改为 `false` 启用自动合入。
4. **配置可选仓库变量**：
   - `AUTOPILOT_LOCAL_REPO_ROOT`：若希望 PR 合入发版后自动在自托管机快进本地 `main` 并清理已合入 worktree，可在 GitHub 仓库 `Settings → Secrets and variables → Actions → Variables` 中设置该路径；未设置时自动跳过本地同步阶段。
   - 建议在仓库 `Settings → General → Pull Requests` 开启 **Allow squash merging**、**Automatically delete head branches** 与 **Always suggest updating pull request branches**。
5. **本地运行本套件自检**：
   ```bash
   python -X utf8 -B tests/run_tests.py
   ```

## 目录结构

```text
pr-autopilot-kit/
├── .autopilot/policy.json                  # 本仓策略 SSOT（亦用于单测契约验证）
├── .github/workflows/ci.yml                # 本仓自身离线测试 CI（ubuntu-latest）
├── config/
│   ├── policy.example.json                 # 目标仓库接入策略模板（默认 dry_run=true）
│   └── gh-apps.config.example.json         # 仓外多 Bot GitHub App 配置模板
├── docs/gh-bot-workflow.md                 # 多 Agent PR 审阅协作与凭据隔离手册
├── scripts/                                # 核心脚本引擎
│   ├── gh_bot.py
│   ├── merge_gate.py
│   ├── pr_auto_review.py
│   ├── _pr_autofix.py
│   ├── release_sync.py
│   ├── sync_local.py
│   └── ci/
│       ├── pr_status_card.py
│       ├── auto_release_changelog.py
│       └── cleanup_merged_branches.py
├── templates/.github/workflows/            # 目标仓库开箱即用的 3 套 Workflow 模板
│   ├── pr-check.yml
│   ├── pr-autopilot.yml
│   └── release-sync.yml
└── tests/
    ├── run_tests.py                        # 本地一键校验（单测 + LF + 策略 + 脱敏扫描）
    └── test_autopilot_kit.py               # 覆盖全部核心脚本的离线单测套件
```

详细协作模型、权限分工与排障说明见 [docs/gh-bot-workflow.md](docs/gh-bot-workflow.md)。
