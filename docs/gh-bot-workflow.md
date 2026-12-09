# 多 Agent GitHub App PR 无人值守协作手册

本文档定义 `pr-autopilot-kit` 的**多 Bot 身份隔离、受信任 `main` 只读审阅、有界自动修复、安全合入门禁与自动发版闭环**。

## 1. 分权协作模型

| 角色 / 身份 | 权限来源 | 允许动作 | 禁止动作 |
| :--- | :--- | :--- | :--- |
| Coder Bot（如 `your-coder[bot]`） | GitHub App：`Contents: write`、`Pull requests: write`、`Metadata: read` | 在非 `main` 分支 `commit`、`push`、`pr-create`、`pr-comment`、`pr-view` | 禁止自审、禁止直推 `main`、**禁止 `merge`** |
| Reviewer Bot（如 `your-reviewer[bot]`） | GitHub App：`Contents: read`、`Pull requests: write`、`Metadata: read` | `pr-view`、`pr-review`（`--approve` / `--request-changes` / `--comment`，强绑定 `--commit-id <HEAD_SHA>`）、`pr-comment` | 禁止 `commit`/`push`/`pr-create`、**禁止 `merge`** |
| 仓库主人（Human Owner） | Repository Owner | 随时审阅/合入、批准触及 `protected_paths` 的 PR、维护 `.autopilot/policy.json` | — |
| `PR Autopilot`（`.github/workflows/pr-autopilot.yml`） | 受信任 `main` 基线 `workflow_run` + 自托管机 `gh` 门禁 | 纯发版 PR 快道合入；普通 PR 只读 AI 审阅（仅 `P0` 阻塞）；`ci-failed`/`p0-review` 最多 2 轮沙盒修复；满足全量硬门禁与安全护栏后执行 `gh pr merge --squash --delete-branch --match-head-commit <HEAD_SHA>` | 严禁越过门禁、严禁修改 `protected_paths`、严禁超过 2 轮、严禁 `--force` |

## 2. 仓外凭据隔离规范

- GitHub App 配置文件与 `.pem` 私钥**严禁放进任何 Git 仓库**；`scripts/gh_bot.py` 在加载前硬拦截仓库内路径。
- 默认配置路径：`~/.config/pr-autopilot/gh-apps/config.json`，可通过 `PR_AUTOPILOT_GH_APPS_CONFIG`（或 `--config`）覆盖。
- 每次调用现签 1 小时有效、单仓作用域 Installation Token，不写入 `.git/config`、不打印明文；`push` 子进程隔离 `core.hooksPath` 到临时空目录并附加 `--no-verify`，防止仓库 hook 接触令牌。

## 3. 核心命令速查

```bash
# 1) 验证双 Bot App 配置与签名
python -X utf8 -B scripts/gh_bot.py check

# 2) 以 Coder Bot 身份在特性分支提交、推送并建 PR（Windows PowerShell 5.1 推荐 UTF-8 无 BOM 文件传参）
python -X utf8 -B scripts/gh_bot.py commit --as coder --repo <worktree> -a --message-file msg.txt
python -X utf8 -B scripts/gh_bot.py push --as coder --repo <worktree> --branch feat/demo
python -X utf8 -B scripts/gh_bot.py pr-create --as coder --repo <worktree> --head feat/demo --base main --title "feat(demo): 新增功能" --body-file body.md

# 3) 只读检查合入门禁
python -X utf8 -B scripts/merge_gate.py --repo owner/repo --pr 12 --policy .autopilot/policy.json --json

# 4) 本地 dry-run 演练 PR Autopilot
python -X utf8 -B scripts/pr_auto_review.py autopilot --policy .autopilot/policy.json --pr 12 --dry-run --json
```

## 4. 关键防踩坑约定

1. **受保护元路径绝不自动合入**：修改 `.github/workflows/`、`.autopilot/policy.json`、`scripts/gh_bot.py`、`scripts/merge_gate.py`、`scripts/pr_auto_review.py`、`scripts/_pr_autofix.py` 的 PR 当 CI、AI 审阅与合入门禁已全绿时，会打绿色 `ready-to-merge` 标签并在状态卡显示「待点合入」且 `@owner` 等待直接点击合入（若存在 CI 失败、P0 打回、冲突或其他异常，仍保持红色 `needs-human`）。重新推送新提交或触发重跑时，遗留的 `needs-human` / `ready-to-merge` 会切换为蓝色 `autopilot-running`（`merge_gate.auto_merge.in_progress_label`，显式置空可改为仅清除），保留 `hold` / `do-not-merge` / `wip` 等急停标签，到达终态、跳过或合入时再清除/替换。
2. **同盘临时目录避免跨盘克隆超时**：自托管 Windows Runner 下 `_pr_autofix.py` 与 `pr_auto_review.py` 自动优先使用 `RUNNER_TEMP`（与工作区同盘，走 NTFS 硬链接），并对所有 git/校验子进程捕获 `TimeoutExpired`/`OSError`，确保失败必发 `needs-human` 通知。
3. **纯 LF 与 UTF-8 无 BOM**：所有 `.py`、`.md`、`.json`、`.yml` 文件统一保持 UTF-8 无 BOM 与纯 LF（`\n`）换行。
4. **多 PR 与仓外回归基线提示**：若目标仓库 CI 依赖仓外共享回归目录，建议将脱敏后的预期计数随 Git 分支版本化，避免多 PR 并发时互相漂移；当 CI 仅在仓外 `golden_drift_compare` 失败时，`_pr_autofix.py` 会直接升级 `external-golden-drift` 交人工核对，防止自动修复误回滚。
