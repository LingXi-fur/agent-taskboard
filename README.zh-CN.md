# agent-taskboard (`atb`)

[![CI](https://github.com/LingXi-fur/agent-taskboard/actions/workflows/ci.yml/badge.svg)](https://github.com/LingXi-fur/agent-taskboard/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue.svg)](https://www.python.org/)
[![零第三方依赖](https://img.shields.io/badge/dependencies-0%20(stdlib%20only)-30D158.svg)](https://github.com/LingXi-fur/agent-taskboard/blob/main/pyproject.toml)
[![MCP Ready](https://img.shields.io/badge/MCP-stdio%20server-0A84FF.svg)](#零依赖原生-mcp-服务atb-mcp)
[![License: MIT](https://img.shields.io/badge/license-MIT-informational.svg)](https://github.com/LingXi-fur/agent-taskboard/blob/main/LICENSE)

> [English](https://github.com/LingXi-fur/agent-taskboard/blob/main/README.md) · [多 Agent 实战菜谱 (Cookbook)](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/recipes.zh-CN.md) · [协作指南](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/guide.zh-CN.md) · [JSON API 与契约](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/api.md) · [示例与 CI 模板](https://github.com/LingXi-fur/agent-taskboard/blob/main/examples/README.md) · [控制台设计](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/design/console.zh-CN.md)

**让并行开发的 AI 助手在提交前就知道，双方改到了哪几行。**

在你信任的 Git 仓库运行 `atb scan --lines`。它会对比已登记的工作树，包括 detached HEAD，标出共同改动的位置。你可以选一方负责，也可以让双方共同复核。草稿由你决定是否发送，扫描无需账号、任务单、模型密钥或钩子。

## 立即试用

准备 **Python 3.11+**、**Git 2.38+** 和 [pipx](https://pipx.pypa.io/)。要试用代码审查中的功能，请在对应分支的仓库根目录安装。安装后可以在任意目录运行示例。

```bash
pipx install .
atb scan --demo --lang zh --html sample.html --fail-on never
```

打开 `sample.html`，点击 `src/cart.ts` 旁的**交接**。两边分别改动基准文件的第 9–12 行和第 11–14 行，共同涉及**第 11–12 行**。选一方负责，看看交接草稿怎么变。也可以[生成 MCP 配置](#零依赖原生-mcp-服务atb-mcp)，直接在编辑器里体验。

![购物车文件重叠行和交接草稿](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/85f4b517b4b7281429251034413fe68be8c1ef3d/docs/assets/handoff-zh.png)

回到自己的仓库，先运行全仓扫描。用 `git worktree list` 确认 Git 登记了哪些工作树。只有一个工作树时，没有其他工作树可以对比。要复核单个文件，把实际的仓库相对路径传给 `--file`。

```bash
atb scan --lines --lang zh
atb scan --lines --html review.html --lang zh
atb scan --current --watch 8 --lang zh    # 只看涉及当前工作树的组合，Ctrl-C 停止
```

| 看到什么 | 接下来怎么做 |
|---|---|
| 确认冲突 | 检查双方的提交，或处理工作树里尚未解决的冲突。 |
| 未提交重叠 | 至少一方仍在编辑。先协调文件归属，提交后再检查。 |
| 提交可自动合并 | Git 能合并两个提交，合并前仍应测试组合后的行为。 |
| 未完成 | 检查工作树是否丢失、分支是否存在，补齐后重新扫描。 |

```bash
atb scan --lang zh --summary          # 只看统计，不含分支、路径和提交编号
atb serve --demo --open                 # 试用完整看板和任务审查
atb scan --target main --json          # 在脚本中读取结果
atb scan --fail-on overlap             # 未提交重叠、自动合并重叠也返回 1
```

**回来先看哪一项？** 在演示看板的任务总数旁打开「协作台」。先看 `T003` 和 `T004` 为什么冲突，再看 `T008` 在等谁。点进前置任务 `T002` 就能预览交接摘要。[试一遍完整流程](https://github.com/LingXi-fur/agent-taskboard/blob/61fbdb61471e5cd6c1a17fc97228d6212620a172/docs/console-interactions.md#协作台)。

**失败邮件里的那次检查后来通过了吗？** 在演示协作台点 `T002` 的「PR 检查」，可以看到一条重试后通过的运行和另一条仍失败的工作流。在本机可写看板里点「从 GitHub 读取」，才会通过 `gh` 查询 PR 当前提交。不会后台轮询或重跑。

扫描只使用本地 Git 数据，保持工作树和索引不变，不读取助手会话记录。报告包含分支名和相对路径，分享前请检查。[扫描边界与退出码](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/guide.zh-CN.md#扫描现有工作树) · [反馈试用体验](https://github.com/LingXi-fur/agent-taskboard/issues/new/choose)

<details>
<summary>从源码运行或使用 uv</summary>

```bash
uvx --from git+https://github.com/LingXi-fur/agent-taskboard atb scan --lang zh

# 也可以在源码仓库中直接运行
git clone https://github.com/LingXi-fur/agent-taskboard.git
cd agent-taskboard
PYTHONPATH=src python3 -m agent_taskboard serve --demo --open
```

</details>

## 为什么需要 `atb`？

已有工作树，直接用 `scan`。准备开始一轮新任务时，用 `atb init` 创建看板，分配文件范围、隔离工作树、保留测试证据。合并时机由你决定。

| 需要做什么 | 从这里开始 |
|---|---|
| 分工和限制修改范围 | `atb new`、`atb start`、`atb prompt`，按需执行 `atb hooks install` |
| 追踪进展与卡住的任务 | `atb serve --open`、`atb top` 或 `atb watch` |
| 合并前审查 | `atb check --test`、`atb conflicts`、`atb diff`、`atb pr` |
| 接入现有工具 | [MCP 配置](#零依赖原生-mcp-服务atb-mcp) · [多助手协作菜谱](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/recipes.zh-CN.md) |

![本地演示看板中的 8 个任务和文件冲突提醒](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/console-dark-board.png)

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

在笔记本上可用 `atb serve --low-resource --open`。任务、备注和 Git 冲突仍会同步。服务会减少对未变动的小型工作树的重复检查。任务总数旁的「低占用模式」开关控制当前页的分析读取。

保持低占用模式开启，选择「动效 → 完整」，就能看到视图切换、卡片让位和数字滚动。选择「关闭」可直接显示结果。系统的“减少动态效果”设置优先。

完成数没变时，可以点任务总数旁的「最新备注」，打开最近有备注的活跃任务。可写且未脱敏的看板收到新备注后只更新对应的卡片，详情里的草稿会保留。

| 试用示例看板 | 操作 |
| --- | --- |
| 找到待审任务 | 按 `/` 输入 `@opencode #review`，打开 **T002** 查看审查依据。 |
| 查看近期任务 | 按 `⌘K` 或 `Ctrl+K`，输入 `> 表格`，选择“近 7 天”，点击列头排序。 |
| 移动任务 | 手机上左右滑动切换状态列。点卡片的移动按钮，或按 `Alt+↓` 查看可选操作。 |

[查看快捷键、本地 Markdown 导入和筛选撤销](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/console-interactions.md#中文操作说明)

在任意初始化过的仓库中运行（或在任意目录用 `--observe` 观察本机 Agent 会话）：

```bash
atb serve --open                                        # 启动本地交互控制台并自动打开浏览器
atb serve --demo --open                                 # 零配置体验内置演示仓库（含冲突、Issue #42→PR、Runner 预演与归档管理）
atb serve --workspace ~/.config/atb/workspace.toml      # 一个页面切换管理多个本地仓库
atb serve --observe --open                              # 纯观察模式（无需 git 仓库）
atb serve --read-only                                   # 只读模式（关闭写接口）
```

<details>
<summary>展开查看控制台完整功能和快捷键</summary>

- **任务视图与依赖图**：一键切换 5 列看板（待办 / 进行中 / 审查中 / 返工 / 完成）、列表和表格（按 `v` 轮换），支持实时搜索（`/`）、按 Agent 筛选、「仅卡住 / 仅可合并」快捷过滤、激活态筛选汇总条（`显示 X / 共 Y` + 一键重置）以及卡片上的前置依赖数徽章。当仓库无活跃任务（全部已完成或全新空看板）时，居中展示 Apple 液态玻璃主卡片，提供一键「新建任务」「展开已完成 (N)」「归档管理」（全新空仓库则展示「创建第一个任务」与可一键复制的 `atb new --from-issue` 快捷命令提示）。看板卡片支持带工程门禁的拖拽流转（`待办 → 进行中` 开工、`进行中/返工 → 审查中`、`→ 返工` 弹出必填修改意见框、`审查中 → 完成` 弹出实时就绪检查与本地合并确认框，非法拖拽自动拦截提示）。当任务声明了 `depends` 时，主面板自动呈现纯 SVG **依赖关系图（DAG）**（按拓扑分列、按状态着色的可点击节点）。
- **液态玻璃增强控制、GitHub Issue 快速导入、安全配置化 Runner、归档管理弹窗与一键批量操作（CSRF 防护）**：悬浮液态玻璃顶栏内置 **SSE 实时连接指示胶囊**（已连接呈翡翠绿发光圆点、重连中为琥珀色）；点击 `+ 新建任务`（快捷键 `n`）即可使用弹窗内置的 **GitHub Issue 快速导入栏**（输入 `#42`、`owner/repo#42` 或完整 Issue URL，通过只读 `POST /api/v1/issues/preview` / `gh issue view` 自动回填标题、背景/验收项并关联 `issue`/`issue_url` 供 `atb pr` 自动附加 `Closes #N`，在 `--demo`/`--read-only` 下自动隐藏）；点击顶栏「归档」按钮、按 `a` 或 `⌘K` 打开**任务单归档管理液态玻璃弹窗**，一键预览/归档已完成任务单或恢复已归档任务单；提供一键**批量检查**（`POST /api/v1/batch/check`）与只读**同步预演**（`GET /api/v1/batch/sync-preview`）；支持在详情抽屉内先预演（`dry_run: true`）再安全启动仅限 `.taskboard/config.toml` 预先配置的 `[runners.<agent>]`（`POST /api/v1/tasks/{id}/run` 严格拒绝 HTTP 自定义命令覆盖，并展示脉冲式「运行中…」实时状态胶囊每 2.5 秒轮询 `/run-log` 直至结束）；同时支持在抽屉内编辑任务单（标题、Agent、`allow`/`deny`、`depends` 与正文）、开工建 worktree、安全同步落后分支（遇冲突自动撤回）、运行 `check --test`、写进度备注、提交审查、打回返工、本地合并完成（绝不自动 push）。绑定非本机 `--host` 时自动强制 `--read-only`。
- **任务详情抽屉、内联 Git Diff 阅读器与液态玻璃 PR 描述预览弹窗**：展示检查证据芯片、点击即复制的分支名卡片、可点击的**「关联 Issue」磨砂玻璃卡片**（严格校验仅允许 `https://github.com/<owner>/<repo>/issues/<n>` 安全链接并在新标签页以 `rel="noopener noreferrer"` 打开）、点击任一变更文件即可展开**结构化 unified git diff**（逐文件标注 `范围内` / `超出范围` / `禁止路径` 范围徽章，带行号与 `+`/`−` 高亮，覆盖已提交 + 未提交 worktree 改动，内置二进制与截断保护）、跨任务冲突详情、`allow`/`deny` 范围、可点击跳转的上游 `depends` / 下游 `blocks` 依赖芯片、抽屉内安全配置化 Runner 预演/启动与可展开的 Agent 运行日志（**Agent 运行 / 最近一次 Agent 运行日志**）、关联本机会话、Markdown 正文、验收清单、状态时间线，以及只读磨砂液态玻璃 **PR 描述预览弹窗**（在抽屉内点击「PR 描述」或按 `p`，由 `GET /api/v1/tasks/{id}/pr?lang=en|zh` 驱动），内置实时「可合并 / 需处理」状态胶囊、可选 `Closes #N` 徽章、EN/中文 实时切换、阻塞项汇总、可一键复制的建议 PR 标题、完整可滚动 Markdown 预览、可复制的 `gh pr create` 命令栏以及一键「复制 Markdown」+「复制 gh 命令」按钮（严格只读——绝不推送或创建 PR）。
- **多仓库指挥中心与实时 Agent 效能分析卡**：启用 `--workspace FILE` 时展示各仓库的告警芯片（冲突、卡住、被阻塞、可合并）以及可点击的**跨仓库待处理队列**（点击自动切换仓库并打开对应任务抽屉）；异步非阻塞展示各 Agent 的已完成数、进行中、返工率、周期中位/P90 时长、测试失败率及 Token 预算。
- **键盘操作**　按 `j` 或 `k` 移动焦点，回车打开任务。在详情中按 `c` 复制交接文本，按 `p` 预览 PR 描述。按 `s` 查看站会摘要，按 `a` 管理归档，按 `n` 新建任务，按 `?` 查看完整快捷键。
- **主题和语言**　在命令面板输入 `> 高对比` 直接启用高对比主题。按 `t` 轮换暗色、柔和浅色、跟随系统和高对比。界面支持中英文切换，无需连接 CDN。
- **升级版 `--demo` 零配置演示仓库**：`atb serve --demo --open` 自动创建完全隔离的临时演示仓库，除覆盖全状态任务、卡住告警、越界阻塞与真实 `git merge-tree` 冲突外，还内置已配置的 `[runners.*]` 安全命令预演（`dry_run: true`，阻断实跑）、`T002` 的 GitHub Issue `#42` → PR 自动附带 `Closes #42` 桥接演示，以及归档管理中同时呈现可安全归档的已完成任务 `T007` 与受前置依赖保护的 `T001`。

</details>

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

## 让多个窗口同步进度

在已初始化的仓库里运行 `atb serve --poll 1 --open`。在另一个窗口新建任务，完成数保持不变，任务总数会增加。用 `atb note T001 "接口已对接，等待联调"` 更新已有任务的备注。将 `T001` 换成自己的任务编号。提交代码不会自动建单或标记完成。

- 顶部时间记录最近一次成功同步。点击它可以立即重试。后台会先送达任务和备注，再补上 Git 检查。断线时保留上次看到的内容，重连后自动核对。
- 会话按工作树或分支关联。需要结合对话里的操作和时间段判断归属时，使用 `atb status`。网页会提示有多少工作树没有对应任务目录。
- 离线 HTML 报告只记录生成时的状态。要看到最新进展，请打开正在运行的本地服务。

### 用 Antigravity 中的 Gemini 评审

在已登录的本机 [Antigravity CLI](https://antigravity.google/docs/cli/headless/) 运行 `agy models` 确认可用模型。在单仓库启动 `atb serve --enable-antigravity --open`。这个开关仅作用于当前服务，保留已有的同名配置。它不会在启动时给模型发任务。

新建任务时选择 **Antigravity (agy)**。打开任务后点击**预演命令**，展开**查看将发送给 Antigravity 的内容**，即可在本机检查交接文本。编辑任务后请重新预览。点击**运行 Agent** 时会读取最新任务单。

命令行也可以对已开工任务单次使用预设。先用 `atb run T001 --preset antigravity --lang zh --dry-run` 查看命令和本地交接文件。检查任务正文、工作路径和测试命令，确认可以发送给模型提供方后，再去掉 `--dry-run`。调用可能消耗账号额度。请仅使用可信仓库，规划模式仍可能请求使用工具。

预设通过 `agy` 的标准输入发送一条任务，使用 `gemini-4-neon-medium` 和规划模式。运行日志只保留最终回答或简短错误。模型不可用时，按 `atb run --list-presets` 的示例把 `[runners.antigravity]` 写入 `.taskboard/config.toml`，保留 `protocol = "agy"`，替换模型名并用 `atb run T001` 读取配置。`gemini` 预设单独调用 Gemini CLI。

## 可选无头 Agent 启动器（`atb run`）

`atb` 默认保持手动复制交接文本（`atb prompt --copy`）。如果你想让 `atb` 直接在任务的独立 worktree 中无头调用本机 Agent CLI，将输出自动落盘至 `.taskboard/agent-runs/`（已写入 `.gitignore`，同时可在 Web 控制台抽屉展开查看）并在结束后自动跑范围与测试校验，只需在 `.taskboard/config.toml` 配置 `[runners.<agent>]` 或传入 `--cmd`：

```bash
# 查看可直接粘贴的 [runners.<agent>] 预设模板（Claude Code / Codex / OpenCode / Gemini CLI / Antigravity / Aider）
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

先用示例仓库试，再连接你信任的工作树。下列命令只打印配置，不修改客户端设置。按需将 `codex` 换成 `claude`、`cursor`、`antigravity`、`opencode` 或 `all`。

```bash
atb mcp --demo --print-config codex
atb mcp --scan-only --repo /path/to/your-repo --print-config codex
```

OpenCode 2 使用 `--print-config opencode`。OpenCode 1 请选择 `--print-config opencode-v1`。

在支持 MCP 提示词的客户端选择 `atb_review_file`，填写仓库相对路径，设置 `lang=zh`。示例默认使用 `src/cart.ts`。也可以直接试这段话。

> 我准备修改 `src/cart.ts`。请调用 `atb_scan`，将 `file` 设为该路径，`details` 设为 true，告诉我还有哪些工作树改过它。若有重叠位置，用对应的发现编号调用 `atb_handoff`，设置 `lang=zh`，起草一份共同复核说明。保留双方改动，把草稿给我看。

这两个工具都是只读的。`atb_scan` 默认仅返回统计，按需显示路径、分支和基准行号。`atb_handoff` 会重新扫描文件并拒绝过期结果，不会发送消息或改动分工。

| 服务模式 | 客户端能访问什么 |
|---|---|
| `--demo` | 5 个临时工作树、两个扫描工具及统计资源 `atb://scan`。 |
| `--scan-only` 或未初始化看板的仓库 | 对真实仓库开放同样的两个工具和统计资源，不开放任务或会话。 |
| 已有看板，加 `--read-only` | 15 个只读工具，包括扫描、任务详情、差异和站会。 |
| 已有看板，默认配置 | 23 个工具，含 8 个写工具。两种看板模式都提供 5 个固定资源及每张任务单对应的资源。 |

希望重启后也只保留扫描权限，请显式使用 `--scan-only`。完整工具清单见 [MCP 实战菜谱](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/recipes.zh-CN.md) 和 [API 契约](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/api.md#native-mcp-server-atb-mcp)。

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
| `atb scan [--demo] [--lines] [--file PATH] [--current] [--watch [SEC]] [--html FILE]` | 扫描现有工作树，查看重叠行，使用 `--handoff ID` 复核并起草交接说明 |
| `atb status [--stale] [--json]` | 终端看板：领先/落后、脏文件、越界、空闲/卡住提醒、最近测试与 `READY` 门禁 |
| `atb top [--interval S] [--lang en\|zh] [--once] [--stale-only] [--no-color]` | 纯标准库终端实时交互看板（严格只读；支持 `↑/↓`/`j/k` 选任务、`d`/`Enter` 任务详情面板（范围/依赖/Issue/测试/阻塞/备注）、`u` 实时 24h 每日站会摘要浮层、`s` 仅卡住、`r` 刷新、`l` 中/英、`?` 帮助、`q` 退出；支持 `--once` / 非 TTY 快照） |
| `atb next [--agent NAME] [--json]` | 只读速览：待审、在做、可派三组任务 |
| `atb standup [--since SPEC] [--agent NAME] [--lang en\|zh] [--format text\|markdown] [--copy] [--json]` | 严格只读生成每日多 Agent 站会摘要（已交付、可合并、阻塞、进行中/卡住、待派发、冲突），支持终端文本、可复制 Markdown 与 JSON |
| `atb conflicts [--json]` | 两两 `git merge-tree` 冲突检测与目标分支基线漂移 |
| `atb sync (ID \| --all) [--rebase \| --merge] [--dry-run] [--json]` | 安全把目标分支同步进单个或 `--all` 全部活跃任务分支（冲突自动撤回） |
| `atb review ID [--out FILE] [--lang zh\|en] [--json]` / `atb review --peer ...` | 生成单任务审查表/结构化 JSON 或多任务交叉互审单 |
| `atb rework ID --note "..."` | 标记返工并追加意见（下次 `atb prompt` 自动置顶） |
| `atb done ID [--merge] [--clean] [--reviewed FILE \| --force] [--push \| --no-push]` | 通过就绪门禁后本地 `--no-ff` 合并，可选清理 worktree/分支 |
| `atb run [ID] [--cmd TEMPLATE \| --preset NAME] [--start] [--check] [--lang zh\|en] [--timeout SECONDS] [--dry-run] [--list-presets] [--json]` | 可选无头 Agent 启动器：在独立 worktree 执行并记录日志至 `.taskboard/agent-runs/`，可选自动跑 `check --test` |
| `atb serve [--port 8766] [--host 127.0.0.1] [--poll S] [--open] [--demo] [--workspace FILE] [--read-only] [--observe] [--redact] [--enable-antigravity] [--low-resource]` | 本地液态玻璃交互 Web 控制台（SSE 实时状态胶囊、门禁看板拖拽+列表、`+ 新建任务` GitHub Issue 快速导入、Linear/Raycast 键盘导航 `j`/`k`/`Enter`/`a`/`p`/`⌘K`/`/`/`v`/`n`/`s`/`c`/`t`/`?`/`Esc`、只读磨砂液态玻璃 PR 描述预览弹窗 `p`、零活跃/全完成液态玻璃空态主卡、归档管理弹窗、一键批量检查/同步预演、抽屉内安全配置化 Runner 预演/启动与「运行中…」实时状态、可点击 GitHub Issue 卡片、内联 Diff、依赖 DAG、每日站会摘要 `s`、效能分析、升级版 `--demo` 演示仓库、CSRF 防护写操作）与 JSON API v1 |
| `atb mcp [--repo PATH \| --demo] [--scan-only] [--read-only] [--print-config [CLIENT]]` | 输出客户端配置或启动 stdio MCP 服务。可仅开放两个扫描工具 |
| `atb board --html out.html [--stall MIN] [--lang zh\|en]` | 导出离线单文件静态 HTML 看板 |
| `atb watch [--interval S] [--timeout S] [--stall MIN] [--activity] [--loop] [--notify] [--notify-on LIST] [--lang zh\|en] [--json]` | 监听（或 `--loop` 持续流式输出 / NDJSON）状态/提交/可审/测试失败/卡住/活动变化并支持中英桌面通知 |
| `atb note ID [TEXT\|@FILE] [--by NAME] [--json]` / `atb log ID [--verbose] [--json]` | 追加/查看里程碑备注与完整任务时间线 |
| `atb report ID [--output FILE] [--json]` | 生成待填写的 Markdown 回报骨架 |
| `atb sessions [--since SPEC] [--adapter NAME] [--redact] [--json]` | 只读观察本机 8 大工具会话并映射至任务 |
| `atb stats [--since DATE] [--agent NAME] [--json]` | 按 Agent 统计产出、返工率、周期中位/P90、测试失败率与 Token 预算 |
| `atb export --json [--since DATE] [--max-days N] [--no-cache]` | 有版本号的只读 JSON 导出（含按证据切段的会话与 Token 用量） |
| `atb ci --pr URL [--limit N] [--json]` | 只读核对 GitHub PR 当前提交的 Actions，按运行归并多次尝试。 |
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
