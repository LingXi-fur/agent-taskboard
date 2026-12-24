# agent-taskboard (`atb`)

[![CI](https://github.com/LingXi-fur/agent-taskboard/actions/workflows/ci.yml/badge.svg)](https://github.com/LingXi-fur/agent-taskboard/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue.svg)](https://www.python.org/)
[![零第三方依赖](https://img.shields.io/badge/dependencies-0%20(stdlib%20only)-30D158.svg)](https://github.com/LingXi-fur/agent-taskboard/blob/main/pyproject.toml)
[![MCP Ready](https://img.shields.io/badge/MCP-stdio%20server-0A84FF.svg)](#零依赖原生-mcp-服务atb-mcp)
[![License: MIT](https://img.shields.io/badge/license-MIT-informational.svg)](https://github.com/LingXi-fur/agent-taskboard/blob/main/LICENSE)

> [English](https://github.com/LingXi-fur/agent-taskboard/blob/main/README.md) · [多 Agent 实战菜谱 (Cookbook)](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/recipes.zh-CN.md) · [协作指南](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/guide.zh-CN.md) · [JSON API 与契约](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/api.md) · [示例与 CI 模板](https://github.com/LingXi-fur/agent-taskboard/blob/main/examples/README.md) · [控制台设计](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/design/console.zh-CN.md)

**多个 AI 编程 Agent（Claude Code、Codex、Cursor、Windsurf、Cline/Roo Code、OpenCode、Gemini CLI、Antigravity 等）并行协作时的工程化任务看板与审查门禁。**

一条命令完成接入（`atb init --agent-rules --hooks`），用纯文本任务单（手动创建、可复用 `[templates.<name>]` 命名模板，或通过 `atb new --from-issue 42` 直接从 GitHub Issue 只读导入）定义 `allow`/`deny` 修改范围，为每个任务自动开独立 `git worktree`，可选安装 worktree 感知的实时 Git 钩子（`atb hooks`）在提交/推送瞬间拦截越界与误推，在终端实时监控（`atb top`）、一键生成每日多 Agent 站会摘要（`atb standup`）或跨仓库巡检（`atb workspace`），合并前通过终端彩色 Diff（`atb diff`）、实跑测试与 `git merge-tree` 提前抓住跨任务冲突，一键生成带验证证据的 GitHub PR 描述（`atb pr`，关联 Issue 任务单自动附加 `Closes #42`），安全归档历史任务单（`atb archive`）；自带离线 Apple 液态玻璃本地实时 Web 控制台（SSE 实时状态胶囊、带工程门禁的看板拖拽、`v` 键列表/看板切换、归档管理弹窗、一键批量检查/同步预演、抽屉内联 Git Diff、纯 SVG 依赖 DAG、每日站会摘要弹窗、跨仓库待处理队列、实时 Agent 效能分析与 `⌘K` 命令面板）、可选无头启动器 `atb run` 以及零依赖原生 MCP 服务 `atb mcp`——**全程仅使用 Python 标准库与 `git`，零第三方依赖**。

![agent-taskboard 暗色看板控制台：冲突告警、卡住提醒与 5 列看板](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/console-dark-board.png)

## 10 秒零配置体验

需要 **Python 3.11+** 与 **Git 2.38+**，无需安装任何第三方 Python 包：

```bash
pipx install git+https://github.com/LingXi-fur/agent-taskboard

# 启动临时演示仓库并在浏览器打开满血控制台（Ctrl-C 退出后自动清理，不改动任何本地仓库）
atb serve --demo --open
```

或从源码安装：

```bash
git clone https://github.com/LingXi-fur/agent-taskboard.git
cd agent-taskboard
pip install -e .
atb serve --demo --open
```

离线 / 免安装直接运行：

```bash
PYTHONPATH=src python3 -m agent_taskboard serve --demo --open
```

## 为什么需要 `atb`？

市面上的多 Agent 编排器大多试图**接管**你的终端或 IDE 并由它们来启动 Agent；`atb` 从另一头出发：**你继续在自己习惯的工具里跑 Agent，`atb` 只负责交接规范、范围契约、冲突预警和合并证据门禁。**

- **Agent 改了不该改的文件** → `atb check`（及批量 `atb check --all`）用 `allow`/`deny` 通配符校验已提交与未提交 diff（`deny` 永远优先），`atb diff` 直接在终端高亮 `[ok]` / `[OUTSIDE]` / `[DENIED]` 范围徽章，可选 `atb hooks install` 在任务 worktree 内实时阻断越界提交与直接 push（主 worktree 零开销直通）。
- **两个并行 Agent 撞到同一文件** → `atb conflicts` 用只读 `git merge-tree --write-tree`（不碰任何 worktree）区分真正合并冲突、可自动合并重叠与主线基线漂移，`atb sync --all --dry-run` 一键预演所有活跃分支同步。
- **合并前不知道测试到底跑过没** → `atb check --test` 在任务 worktree 里实跑测试（支持隔离 `HOME`）并落盘记录；`atb done --merge` 对未就绪任务默认拒绝合并，`atb pr` 则自动把全部验证证据整理成 GitHub PR 正文。
- **返工意见散落在聊天记录里** → `atb rework` 把反馈写入任务单，下次 `atb prompt` 自动把返工小节置顶，`atb pr` 生成公开 PR 时自动剥离内部返工记录。
- **Agent 悄悄停工卡住** → `atb top`（终端实时交互 TUI）、`atb status --stale` 与持续监听 `atb watch --loop --stall 30 --notify --notify-on all --lang zh` 结合文件活动与本机 Agent 会话日志，用确凿证据标出卡住的任务。

### 与常见方案对比

| 能力维度 | `atb` (agent-taskboard) | 手动 `git worktree` | 绑定单一 IDE 的 Agent 管理器 | 纯云端编排平台 |
|---|---|---|---|---|
| **零第三方依赖** | **0**（Python 3.11+ 标准库 + `git`） | **0**（仅需 `git` CLI） | 重型桌面 IDE 运行时 | 云端托管栈与远程 Runner |
| **本地优先 / 默认绝不 Push** | 纯本地 `.taskboard/`，绝不自动 push | 本地操作，全靠人工自律 | 本地，但受限于单一 IDE 工作区 | 需推送分支 / 授予云端仓库权限 |
| **跨 Agent 支持（8 大适配器）** | 内置 8 款 CLI / IDE 工具只读适配器 + 插件扩展 | 手动切换多个终端窗口 | 仅支持单一 IDE / 厂商生态 | 仅限平台自带云端 Agent |
| **真实 `merge-tree` 冲突雷达** | 全量两两只读 `git merge-tree` 扫描 + 批量 `sync --all` 预演 | 合并时才发现冲突 | 少见合并前自动预测 | 推送后由 PR 检查发现 |
| **实时范围守卫钩子** | `allow`/`deny` Diff 校验 + 可选 worktree `pre-commit` / `pre-push` 钩子 | 肉眼检查 `git diff` | 仅靠提示词软约束 | 云端容器规则，无本地 Git 钩子 |
| **原生 MCP 服务** | 零依赖内置 stdio `atb mcp`（21 工具、5 资源） | 无 | 视工具而定 / 需额外配置 | 远程 API / Webhook 集成 |
| **液态玻璃 Web 控制台** | 离线 Apple 液态玻璃控制台（看板、内联 Diff、DAG、归档管理、实时 SSE、`⌘K`）+ `atb top` TUI | 无 | 仅内嵌于单个 IDE 内 | 云端网页看板（需账号与网络） |

## 架构与工作流一览

![agent-taskboard 四阶段多 Agent Git-Worktree 控制平面架构图](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/architecture.svg)

**端到端 GitHub Issue → 带证据 PR 闭环**（对 GitHub 严格只读——绝不自动 push 或改动 Issue）：

```bash
# 1. 通过本机 gh 只读导入 Issue 标题、原链接与 - [ ] 验收复选框
atb new --from-issue 42 --agent claude --allow "src/**" --allow "tests/**"

# 2. 在隔离 worktree 开发，验收范围、实跑测试并做 merge-tree 冲突雷达扫描
atb start T001 && atb prompt T001 --copy
atb check T001 --test && atb conflicts

# 3. 生成可公开发布的带证据 PR 描述——自动追加 "Closes #42"
atb pr T001 --lang zh --copy
```

## 交互式本地 Web 控制台（`atb serve`）

在任意初始化过的仓库中运行（或在任意目录用 `--observe` 观察本机 Agent 会话）：

```bash
atb serve --open                                        # 启动本地交互控制台并自动打开浏览器
atb serve --demo --open                                 # 零配置体验内置演示仓库（含冲突、Issue #42→PR、Runner 预演与归档管理）
atb serve --workspace ~/.config/atb/workspace.toml      # 一个页面切换管理多个本地仓库
atb serve --observe --open                              # 纯观察模式（无需 git 仓库）
atb serve --read-only                                   # 只读模式（关闭写接口）
```

- **看板门禁拖拽 + 列表双视图、零活跃优雅空态与依赖 DAG**：一键切换 5 列看板（待办 / 进行中 / 审查中 / 返工 / 完成）与高密度列表视图（按 `v` 键秒切列表 ↔ 看板），支持实时搜索（`/`）、按 Agent 筛选、「仅卡住 / 仅可合并」快捷过滤、激活态筛选汇总条（`显示 X / 共 Y` + 一键重置）以及卡片上的前置依赖数徽章。当仓库无活跃任务（全部已完成或全新空看板）时，居中展示 Apple 液态玻璃主卡片，提供一键「新建任务」「展开已完成 (N)」「归档管理」（全新空仓库则展示「创建第一个任务」与可一键复制的 `atb new --from-issue` 快捷命令提示）。看板卡片支持带工程门禁的拖拽流转（`待办 → 进行中` 开工、`进行中/返工 → 审查中`、`→ 返工` 弹出必填修改意见框、`审查中 → 完成` 弹出实时就绪检查与本地合并确认框，非法拖拽自动拦截提示）。当任务声明了 `depends` 时，主面板自动呈现纯 SVG **依赖关系图（DAG）**（按拓扑分列、按状态着色的可点击节点）。
- **液态玻璃增强控制、GitHub Issue 快速导入、安全配置化 Runner、归档管理弹窗与一键批量操作（CSRF 防护）**：悬浮液态玻璃顶栏内置 **SSE 实时连接指示胶囊**（已连接呈翡翠绿发光圆点、重连中为琥珀色）；点击 `+ 新建任务`（快捷键 `n`）即可使用弹窗内置的 **GitHub Issue 快速导入栏**（输入 `#42`、`owner/repo#42` 或完整 Issue URL，通过只读 `POST /api/v1/issues/preview` / `gh issue view` 自动回填标题、背景/验收项并关联 `issue`/`issue_url` 供 `atb pr` 自动附加 `Closes #N`，在 `--demo`/`--read-only` 下自动隐藏）；点击顶栏「归档」按钮、按 `a` 或 `⌘K` 打开**任务单归档管理液态玻璃弹窗**，一键预览/归档已完成任务单或恢复已归档任务单；提供一键**批量检查**（`POST /api/v1/batch/check`）与只读**同步预演**（`GET /api/v1/batch/sync-preview`）；支持在详情抽屉内先预演（`dry_run: true`）再安全启动仅限 `.taskboard/config.toml` 预先配置的 `[runners.<agent>]`（`POST /api/v1/tasks/{id}/run` 严格拒绝 HTTP 自定义命令覆盖，并展示脉冲式「运行中…」实时状态胶囊每 2.5 秒轮询 `/run-log` 直至结束）；同时支持在抽屉内编辑任务单（标题、Agent、`allow`/`deny`、`depends` 与正文）、开工建 worktree、安全同步落后分支（遇冲突自动撤回）、运行 `check --test`、写进度备注、提交审查、打回返工、本地合并完成（绝不自动 push）。绑定非本机 `--host` 时自动强制 `--read-only`。
- **任务详情抽屉、内联 Git Diff 阅读器与液态玻璃 PR 描述预览弹窗**：展示检查证据芯片、点击即复制的分支名卡片、可点击的**「关联 Issue」磨砂玻璃卡片**（严格校验仅允许 `https://github.com/<owner>/<repo>/issues/<n>` 安全链接并在新标签页以 `rel="noopener noreferrer"` 打开）、点击任一变更文件即可展开**结构化 unified git diff**（逐文件标注 `范围内` / `超出范围` / `禁止路径` 范围徽章，带行号与 `+`/`−` 高亮，覆盖已提交 + 未提交 worktree 改动，内置二进制与截断保护）、跨任务冲突详情、`allow`/`deny` 范围、可点击跳转的上游 `depends` / 下游 `blocks` 依赖芯片、抽屉内安全配置化 Runner 预演/启动与可展开的 Agent 运行日志（**Agent 运行 / 最近一次 Agent 运行日志**）、关联本机会话、Markdown 正文、验收清单、状态时间线，以及只读磨砂液态玻璃 **PR 描述预览弹窗**（在抽屉内点击「PR 描述」或按 `p`，由 `GET /api/v1/tasks/{id}/pr?lang=en|zh` 驱动），内置实时「可合并 / 需处理」状态胶囊、可选 `Closes #N` 徽章、EN/中文 实时切换、阻塞项汇总、可一键复制的建议 PR 标题、完整可滚动 Markdown 预览、可复制的 `gh pr create` 命令栏以及一键「复制 Markdown」+「复制 gh 命令」按钮（严格只读——绝不推送或创建 PR）。
- **多仓库指挥中心与实时 Agent 效能分析卡**：启用 `--workspace FILE` 时展示各仓库的告警芯片（冲突、卡住、被阻塞、可合并）以及可点击的**跨仓库待处理队列**（点击自动切换仓库并打开对应任务抽屉）；异步非阻塞展示各 Agent 的已完成数、进行中、返工率、周期中位/P90 时长、测试失败率及 Token 预算。
- **Linear/Raycast 键盘优先导航、Spotlight 命令面板、每日站会摘要弹窗与双主题**：列表与看板视图均支持 `j`/`k` + `Enter` 移动聚焦并打开任务抽屉，按 `a` 打开归档管理，详情抽屉内按 `p` 打开只读液态玻璃 PR 描述预览弹窗或按 `c` 复制交接文本，按 `s` 打开 `12h`/`24h`/`3d`/`7d` 每日站会摘要弹窗（含 KPI 卡与一键复制 Markdown），按 `v` 秒切列表 ↔ 看板，按 `n` 新建任务，按 `/` 搜索，按 `⌘K` / `Ctrl+K` 唤起全局命令面板，按 `?` 打开随语言切换实时刷新的快捷键速查表，按 `t` 循环切换 Apple 液态玻璃暗色/柔和浅色/跟随系统/高对比度主题，按 `Esc` 关闭任意抽屉或弹窗——同时适配 `<= 720px` 窄屏响应式布局、浮动 Toast、中英一键切换与零外部 CDN。
- **升级版 `--demo` 零配置演示仓库**：`atb serve --demo --open` 自动创建完全隔离的临时演示仓库，除覆盖全状态任务、卡住告警、越界阻塞与真实 `git merge-tree` 冲突外，还内置已配置的 `[runners.*]` 安全命令预演（`dry_run: true`，阻断实跑）、`T002` 的 GitHub Issue `#42` → PR 自动附带 `Closes #42` 桥接演示，以及归档管理中同时呈现可安全归档的已完成任务 `T007` 与受前置依赖保护的 `T001`。

![任务详情抽屉：检查证据、逐文件变更明细、进度备注与合并操作](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/console-detail-drawer.png)

![柔和浅色主题列表视图：并行冲突告警与卡住提醒](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/console-light-list.png)

## 30 秒接入你自己的仓库

```bash
cd your-repo

# 1. 一条命令完成初始化：创建 .taskboard/（自动探测默认分支与 Python/Node/Rust/Go 测试命令），
#    幂等写入 AGENTS.md 协作规则（也可传 CLAUDE.md），并安装 worktree 感知的 pre-commit/pre-push 钩子
atb init --agent-rules --hooks

# 2. 为并行 Agent 创建带范围约束的任务单（或直接从 GitHub Issue 导入）
atb new --from-issue 42 --agent claude --allow "src/api/**" --allow "tests/**" --deny "src/auth/**"
atb new "重构用户资料序列化" --agent codex --allow "src/models/**" --allow "tests/**"

# 3. 开独立 worktree 并复制自包含交接文本
atb start T001 && atb prompt T001 --copy
atb start T002 && atb prompt T002 --copy

# 4. 在 Web 控制台或终端持续跟进
atb serve --open
# 或在终端启动纯标准库实时交互看板（严格只读）：
atb top --lang zh
# 或一键生成可直接发 GitHub / Slack 的每日多 Agent 站会摘要：
atb standup --format markdown --lang zh --copy
# 或持续监听与批量验收：
atb watch --loop --stall 30 --activity --notify --notify-on all --lang zh
atb check --all --test && atb diff T001 --stat && atb conflicts && atb review T001

# 5. 通过门禁本地合并、只读生成 GitHub PR 描述（自动附加 "Closes #42"），或归档历史任务单
atb pr T001 --lang zh --copy
atb done T001 --merge --clean
atb archive --older-than 30 --keep-recent 10   # 默认 dry-run 预览，加 --apply 执行归档
```

也可以在临时目录完整跑一遍端到端示例脚本（不改动当前仓库），参考[多 Agent 实战菜谱（`docs/recipes.zh-CN.md`）](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/recipes.zh-CN.md)（[English](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/recipes.md)）中的 6 个可直接复制运行的工程工作流，或浏览[示例与 CI 集成模板目录](https://github.com/LingXi-fur/agent-taskboard/blob/main/examples/README.md)：

```bash
bash examples/walkthrough.sh
```

## 每日站会摘要、实时 Git 钩子、终端 Diff、PR 描述与 PR 巡检 CI

- **每日多 Agent 站会摘要（`atb standup`）**：严格只读汇总 `--since` 窗口内已交付任务（默认 `24h`）、可合并审查、被阻塞审查、进行中/返工任务（附卡住告警与最新备注）、待派发 `todo` 队列与跨任务冲突——支持终端文本 / Markdown / `--copy` / `--json`、Web 控制台弹窗（`s` / `⌘K`）、`GET /api/v1/standup` 与 MCP（`atb_standup` + `atb://standup`）：
  ```bash
  atb standup --format markdown --lang zh --copy
  atb standup --since 3d --json
  ```
- **Worktree 感知实时 Git 钩子（`atb hooks` / `atb init --hooks`）**：可选 POSIX `/bin/sh` 钩子，在活跃任务 worktree 内实时阻断越界暂存提交（`pre-commit`）与直接 `git push`（`pre-push`），在主 worktree 上零开销直通（支持 `ATB_SKIP_HOOKS=1` / `ATB_ALLOW_TASK_PUSH=1` 紧急放行）：
  ```bash
  atb hooks install                      # 同时安装 pre-commit 范围守卫与 pre-push 防误推
  atb hooks install --pre-commit-only --append
  atb hooks status
  ```
- **带范围徽章的终端 Diff（`atb diff`）**：在终端查看已提交 + 未提交改动，逐文件标注 `[ok]` / `[OUTSIDE]` / `[DENIED]`：
  ```bash
  atb diff T001 --stat
  atb diff T001 src/api/limiter.py --committed --max-lines 200
  ```
- **GitHub Issue 桥接与只读 PR 描述生成器（`atb new --from-issue` → `atb pr`）**：通过 `gh issue view` 只读导入任意 GitHub Issue（支持 `42`、`#42`、`owner/repo#42` 或完整 URL，可选 `--issue-repo OWNER/REPO`）的标题、原链接、标签与 `- [ ]` 验收项；后续运行 `atb pr <ID>` 自动汇总提交、diffstat、范围校验、最近测试、`git merge-tree` 预检、验收清单与可选进度备注，自动剥离内部 `## 返工` / `## Rework` 小节、存在阻塞项时插入 GitHub `[!WARNING]` 警示块、**自动追加 `Closes #42`**（并在 `--json` 中返回 `"closes"`），同时打印可复制的 `gh pr create` 命令提示（绝不 push）：
  ```bash
  atb new --from-issue 42 --agent claude --allow "src/**" --allow "tests/**"
  atb pr T001 --lang zh --copy           # 自动追加 "Closes #42"
  atb pr T001 --out pr.md --no-notes
  ```
- **即插即用 GitHub Actions PR 巡检工作流（[`examples/github-actions/taskboard-lint.yml`](https://github.com/LingXi-fur/agent-taskboard/blob/main/examples/github-actions/taskboard-lint.yml)）**：复制到 `.github/workflows/taskboard-lint.yml`，当 PR 改动 `.taskboard/**` 时自动运行只读 `atb lint --json` 与 `atb doctor --json` 并在 `$GITHUB_STEP_SUMMARY` 生成 Markdown 检查报告。

## 可选无头 Agent 启动器（`atb run`）

`atb` 默认保持手动复制交接文本（`atb prompt --copy`）。如果你想让 `atb` 直接在任务的独立 worktree 中无头调用本机 Agent CLI，将输出自动落盘至 `.taskboard/agent-runs/`（已写入 `.gitignore`，同时可在 Web 控制台抽屉展开查看）并在结束后自动跑范围与测试校验，只需在 `.taskboard/config.toml` 配置 `[runners.<agent>]` 或传入 `--cmd`：

```bash
# 查看可直接粘贴的 [runners.<agent>] 预设模板（Claude Code / Codex / OpenCode / Gemini CLI / Aider）
atb run --list-presets

# 自动开工、生成交接文件并预览解析后的命令（不实际执行）
atb run T001 --start --dry-run

# 在 T001 独立 worktree 中运行已配置的 Agent，并在退出后自动执行 atb check --test
atb run T001 --start --check --lang zh --timeout 1800
```

`.taskboard/config.toml` 配置示例（支持安全 shell 转义占位符：`{prompt_file}`、`{worktree}`、`{branch}`、`{id}`、`{title}`）：

```toml
[runners.claude]
command = 'claude -p "$(cat {prompt_file})"'
timeout = 1800
```

支持通过 CLI `--cmd TEMPLATE` 临时覆盖命令模板，或传 `--json` 获取结构化结果（命令、退出码、耗时、日志路径、日志尾部及可选 `check` 结果）。已配置在 `.taskboard/config.toml` 中的 `[runners.<agent>]` 会由 `atb doctor` 进行只读体检（校验语法、占位符、引号及 `PATH` 可执行性），也可直接在 Web 控制台任务详情抽屉内先预演（`dry_run: true`）再安全启动（`POST /api/v1/tasks/{id}/run` 严格拒绝 HTTP 传入自定义命令覆盖，并轮询「运行中…」实时状态直至结束）。

## 零依赖原生 MCP 服务（`atb mcp`）

`atb mcp` 内置纯标准库 stdio **Model Context Protocol** 服务（**21 个工具**、**5 个资源**），让各家 AI 编程工具直接调用 `atb` 查询看板、拉取每日站会摘要、查看结构化 Git Diff、生成 PR 描述、导入 GitHub Issue、管理任务归档、做范围与冲突检查、读取 Agent 效能统计、安全同步分支、记进度备注及管理任务。

**一键输出各宿主可直接粘贴的 MCP 配置：**

```bash
atb mcp --print-config claude     # 同时支持：cursor、codex、antigravity、opencode、all
```

**Claude Code：**

```bash
claude mcp add agent-taskboard -- atb mcp --repo /path/to/your-repo
```

**Cursor / Antigravity / Codex / OpenCode（`mcp.json`）：**

```json
{
  "mcpServers": {
    "agent-taskboard": {
      "command": "atb",
      "args": ["mcp", "--repo", "/path/to/your-repo"]
    }
  }
}
```

- **13 个只读工具**（加 `--read-only` 时同样可用）：`atb_status`、`atb_next`、`atb_show`、`atb_prompt`、`atb_conflicts`、`atb_lint`、`atb_doctor`、`atb_log`、`atb_diff`、`atb_stats`、`atb_pr`、`atb_standup`、`atb_archive_list`（`{before?, older_than_days?, keep_recent?}`）。
- **8 个写工具**（`--read-only` 下关闭）：`atb_new`（支持可选 `template`、`from_issue`、`issue_repo`，传 `from_issue` 时可省略 `title`）、`atb_start`、`atb_check`、`atb_note`、`atb_review`、`atb_rework`、`atb_sync`（默认 `dry_run: true`）、`atb_archive_apply`（`{ids?, before?, older_than_days?, keep_recent?, restore_id?}`）。
- **5 个资源**：`atb://status`、`atb://conflicts`、`atb://stats`、`atb://standup`、`atb://tasks/<ID>`。

## 内置 8 大本机会话适配器

`atb sessions`、`atb serve`、`atb stats` 和 `atb export` 以严格只读方式观察本机 Agent 会话（永不写入、不抢锁），并通过共享解析缓存秒级响应：

| 适配器 | 观察的本地存储（只读） | 环境变量覆盖 |
|---|---|---|
| `antigravity` | `~/.gemini/antigravity/conversations/*.db` | `ATB_ANTIGRAVITY_DIR` |
| `claude-code` | `~/.claude/projects/**/*.jsonl` | `ATB_CLAUDE_HOME` |
| `cline` | `User/globalStorage/{saoudrizwan.claude-dev,rooveterinaryinc.roo-cline}/tasks/`（Cline 与 Roo Code） | `ATB_CLINE_HOME` |
| `codex` | `~/.codex/sessions/**/*.jsonl[.zst]` | `ATB_CODEX_HOME` |
| `cursor` | `Cursor/User/workspaceStorage/*/state.vscdb` | `ATB_CURSOR_HOME` |
| `gemini-cli` | `~/.gemini/tmp/**/chats/session-*.json` | `ATB_GEMINI_HOME` |
| `opencode` | `~/.local/share/opencode/opencode.db` | `ATB_OPENCODE_HOME` |
| `windsurf` | `~/.codeium/windsurf/cascade/` 与 `Windsurf/User/workspaceStorage/*/state.vscdb` | `ATB_WINDSURF_HOME` |

其他工具可通过 Python `agent_taskboard.adapters` entry-point 扩展接入（设置 `ATB_NO_CACHE=1` 可关闭解析缓存）。

## 多仓库工作区指挥中心（`atb workspace` 与 `--workspace`）

一键自动发现本机已初始化仓库并生成 `~/.config/atb/workspace.toml`，在终端查看跨仓库汇总与按优先级排序的待处理队列（`conflict → stale → blocked → ready`），或在同一个 Web 控制台里聚合切换：

```bash
# 自动发现 ~/code 下含 .taskboard/config.toml 的仓库（自动跳过 .git、node_modules、.venv 与 linked worktree）
atb workspace init ~/code
atb workspace status --lang zh          # 跨仓库汇总表 + 待处理队列
atb serve --workspace ~/.config/atb/workspace.toml --open
```

生成的 `workspace.toml` 格式：

```toml
[[repos]]
name = "agent-taskboard"
path = "~/code/agent-taskboard"

[[repos]]
name = "api-service"
path = "~/code/api-service"
```

## 任务单格式

任务单存放在 `.taskboard/tasks/<ID>.md`，由 TOML 头部（`+++ ... +++`）和 Markdown 正文组成：

```markdown
+++
id = "T003"
title = "Add user profile endpoint"
agent = "opencode"
status = "todo"
base = ""
branch = ""
allow = ["src/api/*.py", "tests/**"]
deny = ["src/api/auth.py", "pyproject.toml"]
depends = ["T001"]
test = ""
created = 2026-11-14T08:00:00Z
+++

## 背景
……

## 要做的事
……

## 验收
- [ ] 单元测试通过
```

**范围通配符规则（`allow` / `deny`）：**
- `*` 匹配单级路径，`**` 跨多级目录，末尾带 `/` 匹配该目录下全部文件。
- `deny` 永远优先于 `allow`；`allow` 为空代表不限制允许范围（但 `deny` 依然生效）。
- 文件重命名同时检查旧路径和新路径。

## 命令一览

| 命令 | 作用 |
|---|---|
| `atb init [--target B] [--test CMD] [--agent-rules [FILE]] [--hooks] [--json]` | 初始化 `.taskboard/`（自动探测分支与测试命令），可选写入幂等 `AGENTS.md`/`CLAUDE.md` 协作规则并一键安装 worktree 感知 git 钩子（`--hooks`） |
| `atb new ["标题"] (--agent X \| --like ID \| --template NAME \| --list-templates) [--from-issue REF] [--issue-repo OWNER/REPO] [--allow G] [--deny G] [--depends ID] [--body @FILE\|-] [--copy-to DIR] [--dry-run] [--no-lint] [--json]` | 新建任务单（支持 `--from-issue` / `--issue-repo` 只读导入 GitHub Issue 标题/背景/验收清单，或用 `--list-templates` 列出 `[templates.<name>]` 模板），默认自动执行 `atb lint` |
| `atb edit ID [--body @FILE\|-] [--title T] [--agent A] [--add-allow G] [--remove-allow G] [--add-deny G] [--remove-deny G]` | 免手改 TOML 编辑任务单 |
| `atb list [--status S] [--json]` / `atb show ID [--json]` | 列出或查看单个任务单 |
| `atb lint [ID ...] [--json]` | 派单前只读检查任务单常见错误（编号写错、路径缺失、allow/deny 冲突、缺验收或依赖） |
| `atb start ID [--base REV] [--force] [--strict \| --no-lint] [--json]` | 校验依赖与 lint、创建独立 worktree 并回写 `base`/`branch` |
| `atb prompt ID [--lang zh\|en] [--copy] [--json]` | 生成完整交接文本（返工置顶）；`--copy` 直接进剪贴板 |
| `atb dispatch [--lang zh\|en] [--copy] [--strict \| --no-lint] [--json]` | 生成活跃任务的逐窗口派发清单 |
| `atb check (ID \| --all) [--test] [--strict] [--isolate-home] [--json]` | 校验单个或 `--all` 全部活跃任务的已提交与未提交改动范围，可选在隔离 `HOME` 中实跑测试 |
| `atb diff ID [FILE] [--stat] [--committed \| --uncommitted] [--no-color] [--max-lines N] [--json]` | 终端彩色 unified diff 或 `--stat` 汇总表，自动标注 `[ok]` / `[OUTSIDE]` / `[DENIED]` 范围徽章 |
| `atb pr ID [--lang en\|zh] [--copy] [--out FILE] [--no-notes] [--json]` | 严格只读生成带验证证据的 GitHub PR Markdown 描述（剥离返工、为关联 Issue 任务单自动附加 `Closes #N`、阻塞警示、`gh pr create` 提示，绝不 push） |
| `atb hooks (install \| uninstall \| status \| run [pre-commit\|pre-push]) [--pre-commit-only] [--no-push-guard] [--append \| --force] [--json]` | 可选 worktree 感知 git `pre-commit` 范围守卫与 `pre-push` 防误推钩子（主 worktree 直通） |
| `atb status [--stale] [--json]` | 终端看板：领先/落后、脏文件、越界、空闲/卡住提醒、最近测试与 `READY` 门禁 |
| `atb top [--interval S] [--lang en\|zh] [--once] [--stale-only] [--no-color]` | 纯标准库终端实时交互看板（严格只读；支持 `↑/↓`/`j/k` 选任务、`d`/`Enter` 任务详情面板（范围/依赖/Issue/测试/阻塞/备注）、`u` 实时 24h 每日站会摘要浮层、`s` 仅卡住、`r` 刷新、`l` 中/英、`?` 帮助、`q` 退出；支持 `--once` / 非 TTY 快照） |
| `atb next [--agent NAME] [--json]` | 只读速览：待审、在做、可派三组任务 |
| `atb standup [--since SPEC] [--agent NAME] [--lang en\|zh] [--format text\|markdown] [--copy] [--json]` | 严格只读生成每日多 Agent 站会摘要（已交付、可合并、阻塞、进行中/卡住、待派发、冲突），支持终端文本、可复制 Markdown 与 JSON |
| `atb conflicts [--json]` | 两两 `git merge-tree` 冲突检测与目标分支基线漂移 |
| `atb sync (ID \| --all) [--rebase \| --merge] [--dry-run] [--json]` | 安全把目标分支同步进单个或 `--all` 全部活跃任务分支（冲突自动撤回） |
| `atb review ID [--out FILE] [--lang zh\|en] [--json]` / `atb review --peer ...` | 生成单任务审查表/结构化 JSON 或多任务交叉互审单 |
| `atb rework ID --note "..."` | 标记返工并追加意见（下次 `atb prompt` 自动置顶） |
| `atb done ID [--merge] [--clean] [--reviewed FILE \| --force] [--push \| --no-push]` | 通过就绪门禁后本地 `--no-ff` 合并，可选清理 worktree/分支 |
| `atb run [ID] [--cmd TEMPLATE] [--start] [--check] [--lang zh\|en] [--timeout SECONDS] [--dry-run] [--list-presets] [--json]` | 可选无头 Agent 启动器：在独立 worktree 执行并记录日志至 `.taskboard/agent-runs/`，可选自动跑 `check --test` |
| `atb serve [--port 8766] [--host 127.0.0.1] [--poll S] [--open] [--demo] [--workspace FILE] [--read-only] [--observe] [--redact]` | 本地液态玻璃交互 Web 控制台（SSE 实时状态胶囊、门禁看板拖拽+列表、`+ 新建任务` GitHub Issue 快速导入、Linear/Raycast 键盘导航 `j`/`k`/`Enter`/`a`/`p`/`⌘K`/`/`/`v`/`n`/`s`/`c`/`t`/`?`/`Esc`、只读磨砂液态玻璃 PR 描述预览弹窗 `p`、零活跃/全完成液态玻璃空态主卡、归档管理弹窗、一键批量检查/同步预演、抽屉内安全配置化 Runner 预演/启动与「运行中…」实时状态、可点击 GitHub Issue 卡片、内联 Diff、依赖 DAG、每日站会摘要 `s`、效能分析、升级版 `--demo` 演示仓库、CSRF 防护写操作）与 JSON API v1 |
| `atb mcp [--repo PATH] [--read-only] [--print-config [CLIENT]]` | 零依赖 stdio MCP 服务（21 工具、5 资源），支持一键打印各宿主配置片段 |
| `atb board --html out.html [--stall MIN] [--lang zh\|en]` | 导出离线单文件静态 HTML 看板 |
| `atb watch [--interval S] [--timeout S] [--stall MIN] [--activity] [--loop] [--notify] [--notify-on LIST] [--lang zh\|en] [--json]` | 监听（或 `--loop` 持续流式输出 / NDJSON）状态/提交/可审/测试失败/卡住/活动变化并支持中英桌面通知 |
| `atb note ID [TEXT\|@FILE] [--by NAME] [--json]` / `atb log ID [--verbose] [--json]` | 追加/查看里程碑备注与完整任务时间线 |
| `atb report ID [--output FILE] [--json]` | 生成待填写的 Markdown 回报骨架 |
| `atb sessions [--since SPEC] [--adapter NAME] [--redact] [--json]` | 只读观察本机 8 大工具会话并映射至任务 |
| `atb stats [--since DATE] [--agent NAME] [--json]` | 按 Agent 统计产出、返工率、周期中位/P90、测试失败率与 Token 预算 |
| `atb export --json [--since DATE] [--max-days N] [--no-cache]` | 有版本号的只读 JSON 导出（含按证据切段的会话与 Token 用量） |
| `atb ci [--repo OWNER/NAME] [--branch NAME] [--limit N] [--json]` | 只读汇总 GitHub Actions，区分真失败与 Runner 容量不足取消 |
| `atb gc [ID...] [--apply] [--foreign ...] [--json]` / `atb doctor [--json]` | 安全清理已完成遗留 worktree / 一次性环境、模板、`[runners.*]`、钩子、`agent-runs` `.gitignore`、`archive` 与适配器体检 |
| `atb archive [ID ...] [--before DATE] [--older-than DAYS] [--keep-recent N] [--apply] [--list] [--restore ID] [--lang en\|zh] [--json]` | 默认 dry-run 预览：安全归档 `done`/`dropped` 任务单至 `.taskboard/archive/`，支持列表与恢复 |
| `atb workspace (init [DIR ...] [--out FILE] [--max-depth N] [--force] \| status [--file FILE]) [--lang en\|zh] [--json]` | 自动扫描多仓库生成 `workspace.toml`（`init`），输出跨仓库汇总表与待处理队列（`status`） |
| `atb completion zsh\|bash\|fish` | 动态生成带实时任务编号补全的 shell 补全脚本 |

## 命名任务模板与 Token 预算（可选）

在 `.taskboard/config.toml` 中配置 `[templates.<name>]` 可复用模板，建单时通过 `atb new --template NAME` 一键套用（也支持 `atb new --list-templates`、`GET /api/v1/templates` 与 MCP `atb_new`）：

```toml
[templates.bugfix]
agent = "claude"
allow = ["src/**", "tests/**"]
deny = ["pyproject.toml"]
test = "pytest -q"
```

也可在 `.taskboard/config.toml` 中为各 Agent 配置日/周 Token 上限（仅统计 Token，不估算金额）：

```toml
[budgets.opencode]
tokens_per_day = 50000000
tokens_per_week = 200000000

[budgets.claude-code]
tokens_per_day = 30000000
```

预算状态（正常 / 接近上限 80% / 已超出 100% / 无数据）会同步展示在 `atb stats`、Web 控制台与 `/api/v1/overview`。

## 设计原则

- **纯本地、零第三方依赖**：仅用 Python 3.11+ 标准库与 `git` 命令行，状态全部为 `.taskboard/` 下的纯文本，无遥测、无 CDN、无账号。
- **默认安全**：默认绝不 push、绝不 `--force` 或 `reset --hard`，本地控制台交互接口具备 Host + Origin + `Sec-Fetch-Site` + 一次性 CSRF Token 四重防护。
- **不绑定 Agent**：不调用任何模型 API，不修改你所用编程工具的内部数据。
- **自举开发与自动化发布**：`atb` 本身全程用 `.taskboard/` dogfooding 开发，CI 覆盖 Linux / macOS / Windows 与 Python 3.11–3.14，内置 PyPI OIDC Trusted Publishing 与 GitHub Release 发布流（[`release.yml`](https://github.com/LingXi-fur/agent-taskboard/blob/main/.github/workflows/release.yml)）以及零依赖 Homebrew Formula 生成脚本（[`scripts/gen_homebrew_formula.py`](https://github.com/LingXi-fur/agent-taskboard/blob/main/scripts/gen_homebrew_formula.py)）。

## 参与贡献

欢迎提交 Issue、PR 或新增 Agent 会话适配器！请查看 [CONTRIBUTING.zh-CN.md](https://github.com/LingXi-fur/agent-taskboard/blob/main/CONTRIBUTING.zh-CN.md)（[English](https://github.com/LingXi-fur/agent-taskboard/blob/main/CONTRIBUTING.md)）。
