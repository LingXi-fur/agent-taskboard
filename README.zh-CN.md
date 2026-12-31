# agent-taskboard (`atb`)

[![CI](https://github.com/LingXi-fur/agent-taskboard/actions/workflows/ci.yml/badge.svg)](https://github.com/LingXi-fur/agent-taskboard/actions/workflows/ci.yml)

[English](https://github.com/LingXi-fur/agent-taskboard/blob/main/README.md) · [协作指南](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/guide.zh-CN.md) · [多 Agent 实战菜谱](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/recipes.zh-CN.md) · [API](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/api.md)

**让并行开发的 AI 助手在提交前就知道，双方改到了哪几行。**

在你信任的 Git 仓库运行 `atb scan --lines`。它会对比已登记的工作树，包括 detached HEAD，标出共同改动的位置。你可以选一方负责，也可以让双方共同复核。草稿由你决定是否发送，扫描无需账号、任务单、模型密钥或钩子。

**运行时零第三方 Python 依赖。** 只需 Python 3.11+ 标准库和 Git。在 macOS、Linux、Windows / PowerShell 和精简容器中都能使用。

| 需求 | 从这里开始 |
|---|---|
| 接入项目 | `atb init --lang zh` 自动识别 15+ 种技术栈。纯文档仓库可用 `test = ""` 关闭测试门禁。 |
| 纯人工协作 | `sessions = false` 关闭看板命令和实时活动的会话扫描。设置 `ATB_NO_SESSIONS=1` 可让整个进程（含 HTTP 服务）跳过扫描。 |
| 查看进度 | `atb top` 终端看板、`atb serve --open` 的 Apple Liquid Glass 控制台，或 `atb board --out board.html` 生成的交互式离线 HTML 看板。 |
| 接入工具 | 通用 MCP 安装器支持 `--config` 和 `--command`。用户级路径支持 XDG 和 APPDATA。CI 可输出 GitHub PR 行内批注和 SARIF 2.1.0。 |

**轻量启动** · `atb doctor --perf` 的启动预算为 `6 / 3 / 3 / 11 / 3 / False`。前五项依次是 CLI 解析器、MCP 服务、MCP 扫描、TUI 和适配器加载的包内模块数。最后一项表示加载适配器时未导入 `sqlite3`。

## 扫描现有工作树

准备好 Python 3.11+、Git 2.38+ 和 pipx。若要试用已检出的分支，请在 agent-taskboard 根目录改用 `pipx install .`。示例使用五个临时工作树。

```bash
pipx install git+https://github.com/LingXi-fur/agent-taskboard
atb scan --demo --lang zh --html sample.html --fail-on never
```

打开 `sample.html`，点击 `src/cart.ts` 旁的**交接**。两边分别改动基准文件的第 9–12 行和第 11–14 行，共同涉及**第 11–12 行**。选一方负责，看看交接草稿怎么变。

![购物车文件重叠行和交接草稿](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/handoff-zh.png)

在自己的仓库里，用 `atb scan --lines` 对比工作树，或用 `atb scan --file src/cart.ts` 查看单个文件。

| 看到什么 | 接下来怎么做 |
|---|---|
| 确认冲突 | 检查双方的提交，或处理工作树里尚未解决的冲突。 |
| 未提交重叠 | 至少一方仍在编辑。先协调文件归属，提交后再检查。 |
| 提交可自动合并 | Git 能合并两个提交，合并前仍应测试组合后的行为。 |
| 未完成 | 检查工作树是否丢失、分支是否存在，补齐后重新扫描。 |

报告包含分支名与文件路径。只分享数量时，用 `atb scan --summary`。
扫描未完成时退出码为 2，即使传入 `--fail-on never` 也一样。
[查看扫描范围与退出码](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/guide.zh-CN.md#扫描现有工作树)

## 只有一个工作树也能试用

```bash
atb serve --demo --open
```

演示在临时仓库中运行。先打开 `T003`，检查越界文件以及它和 `T004` 的冲突。
再打开 `T002`，预览 PR 描述。回到终端按 Ctrl-C 停止演示。

![本地实时看板，显示任务状态和冲突提醒](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/console-dark-board.png)

<details>
<summary>查看 15 秒功能动图（抽屉 Diff、Runner 预览、PR 描述弹窗、归档与站会日报）</summary>

![实时看板 15 秒演示动图，涵盖任务抽屉行内 Diff、Runner 预览、PR 弹窗、归档与每日站会](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/demo-walkthrough.gif)

</details>

- **Web 控制台** — 按 `r` 打开**工作树雷达与交接工作台**，查看重叠行、复制重新核验的交接简报，或预览未纳入看板的工作树并**一键接管**。
- **健康检查与 MCP 配置工作台（Health & MCP Setup Studio）** — 按 `d` 查看仓库诊断与 8 个会话适配器的状态，一键复制 MCP 客户端配置。
- **协作台** — 点任务总数旁的「协作台」，查看 `T008` 正在等谁。打开前置任务 `T002`，预览交接摘要，再决定是否复制。
- **PR 检查** — 在 `T002` 里查看模拟的重试记录。一条工作流重试通过，另一条仍失败。真实仓库可手动点「从 GitHub 读取」，或运行 `atb ci --pr URL`，用本机 `gh` 查询当前提交。看板不会自动轮询或重跑 CI。
- **低占用模式** — 在已初始化的仓库运行 `atb serve --low-resource --open`，暂停自动读取会话和统计。任务、备注和 Git 冲突仍会更新。完成数不变时，可点「最新备注」查看进度。

按 `/` 搜索 `@opencode #review`。按 `v` 切换列表、看板和表格，在表格里按创建日期筛选。手机上可以横滑切换列，点卡片的移动按钮查看允许的操作。按 `?` 查看快捷键。

[交互指南](https://github.com/LingXi-fur/agent-taskboard/blob/fd62b22acc2df7d5d7053fbfb997c60eb8160083/docs/console-interactions.md#协作台)介绍了依赖追踪、键盘移卡、Markdown 导入和筛选撤销。用 `> contrast` 切换高对比度。动效开关独立于低占用模式，尊重系统的「减少动态效果」设置。

## 工作原理

每项任务用一张 Markdown 任务单记录负责人、修改范围与验收标准。
各个助手在独立分支里工作。你查看差异、测试结果和冲突后，再决定是否在本地合并。

![从任务单到独立 Git 工作树、检查与审查的协作流程](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/architecture.svg)

## 30 秒本地上手

在至少有一次提交的可信仓库中，从主工作树开始。
按项目实际情况修改路径，并使用 `atb new` 返回的编号。

先用 `atb init --detect` 只读预览目标分支、技术栈和测试命令。初始化后，纯文档仓库可在 `.taskboard/config.toml` 中设置 `test = ""` 禁用测试命令。仅由人协作时可设置 `sessions = false` 关闭会话读取。

```bash
atb init --lang zh
atb new "修正购物车总价" --agent codex --allow "src/cart/**" --allow "tests/**"
```

在 `.taskboard/tasks/T001.md` 的 `## 验收` 下把空白项改为 `- [ ] 单价 15 元的商品买两件，购物车显示总价 30 元`。保存后再启动任务。

```bash
atb start T001
atb prompt T001 --lang zh --copy
```

检查 `.taskboard/config.toml` 自动识别的目标分支和测试命令。
`atb init` 还支持 uv + pytest、Vitest、Jest、Gradle、Maven、.NET、RSpec、Elixir 和 PHPUnit。首次初始化时可用 `--test` 指定其他命令。
把提示词粘贴给助手，让它在 `atb start` 指定的工作树里修改并提交。
回到主工作树的目标分支，运行检查。

```bash
atb check T001 --test
atb review T001 --lang zh
```

阅读审查结果，处理阻塞项。新增提交后要重新跑测试。
确认可以合并后，在主工作树执行以下命令。

```bash
atb done T001 --merge
```

**绝不自动推送。** 旧配置 `push_after_done` 已弃用，设置后也会被忽略。
只有在 `atb done --merge` 时显式加上 `--push` 才会推送目标分支。

用 `atb top` 查看进度。按 `p` 暂停或恢复自动检查，暂停时也能按 `R` 或 `Space` 刷新一次。
两次完整刷新之间，如果看板和 Git 元数据没有变化，定时检查就会跳过 Git 调用和屏幕重绘。

用 `atb board --out board.html` 导出可分享的离线快照。在浏览器中打开文件即可搜索任务、按状态筛选、按列排序或切换主题。禁用 JavaScript 时仍可阅读完整表格和冲突摘要。

只想在终端接收提醒时，运行 `atb watch --loop --stall 30`。两次完整扫描之间，空闲且元数据未变的轮询不会启动 Git 进程。加上 `--activity` 可逐轮检查未提交文件数。用 `atb doctor --perf` 查看依赖、控制台体积、启动导入数、空闲轮询状态和峰值内存。

`atb doctor`、`atb gc` 和 `atb export` 会批量查询本地分支。使用 Git 2.41 及以上版本时，`atb export` 和 `atb scan` 还会批量统计提交数。移除工作树前，`atb gc --apply` 会重新检查本地修改，并确认待删除的分支仍已合入目标分支。

内置会话适配器先检查本地存储是否存在，再按需加载解析器。`atb sessions --adapter codex` 会跳过插件扫描和其余七个解析器。`atb doctor --perf` 中的 `sqlite3=deferred` 表示列出适配器时未加载 SQLite。

`atb sessions`、`atb stats` 和 `atb export` 只读访问 OpenCode 的 SQLite 数据库，按会话复用消息摘要和事件。设置 `ATB_NO_CACHE=1` 可停用解析缓存。

### 已有工作树怎么办？

执行 `atb init` 后，可以用 `atb adopt` 代替 `new` 和 `start`。
先预览建议范围，再登记已有独立分支的关联工作树。

```bash
atb adopt ../payments --agent codex --dry-run --lang zh
atb adopt ../payments --agent codex --allow "src/payments/**" "tests/**" --lang zh
```

接管会创建一张「进行中」任务单，保留本地修改。后续操作使用返回的编号。
detached HEAD 可以直接扫描，接管前需要先切换到本地分支。

用 `atb conflicts` 检查看板任务间的冲突，用 `atb diff T001` 查看文件是否超出范围。

[完整命令速查](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/guide.zh-CN.md#命令速查) · [六个多助手协作配方](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/recipes.zh-CN.md) · [示例和 CI 模板](https://github.com/LingXi-fur/agent-taskboard/blob/main/examples/README.md)

## 接入 MCP 客户端

在当前仓库预览只读扫描配置，确认后写入 `.mcp.json`。用 `atb mcp --uninstall claude --scan-only` 预览移除操作。

```bash
atb mcp --install claude --scan-only
atb mcp --install claude --scan-only --apply
atb mcp --uninstall claude --scan-only
atb mcp install --client generic --config client.json --command "/path with spaces/atb" --scan-only --dry-run
```

只有加上 `--apply` 才会写入变更。已有配置会先备份，再原子替换。要移除 Claude 条目，运行 `atb mcp --uninstall claude --scan-only --apply`。
Claude、Cursor 和 OpenCode 默认使用项目配置，Codex 和 Antigravity 默认使用用户配置。用 `--scope` 选择范围，`--target FILE` 指定路径，`--json` 查看结构化计划。

也可以选一条命令生成配置，手动复制到客户端。先用临时仓库试用，再按需开放项目权限。

```bash
atb mcp --demo --print-config codex
atb mcp --scan-only --print-config claude
atb mcp-config --format v2 --read-only
atb mcp --print-config all --read-only
```

OpenCode 2 默认使用 `mcp.servers`，旧版用 `atb mcp-config --format v1 --read-only`。
选择双语提示词 `atb_review_file`，设置 `file=src/cart.ts` 和 `lang=zh`。
若客户端不支持提示词，可直接提出以下请求。

> 用 `atb_scan` 检查 `src/cart.ts`，设置 `details=true`。若只有一条重叠记录带编号，把它的 `file` 和 `id` 作为 `file` 和 `finding` 传给 `atb_handoff`，复核后展示共同审查草稿。若结果已过期，请重新扫描。

CLI 解析命令时无需加载运行器。使用 `atb mcp --scan-only` 时，
客户端可以先列出工具、资源和提示词，此时还不会加载扫描模块。
演示和仅扫描模式只开放这两个只读工具。交接草稿不会自动发送。
完整看板有 **24 个工具**，其中 **15 个只读工具**在 `--read-only` 下可用，另有 **9 个写工具**，包括 `atb_edit`。
写模式可运行本地配置的测试，不能传入自定义测试命令、合并到目标分支或推送。

[工具参数与资源](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/api.md#native-mcp-server-atb-mcp)

## 可选的后续操作

### 导入 Issue 或安装钩子

若已登录 GitHub CLI，可导入 Issue，并在审查后用 `atb pr` 起草 PR 描述。
导入只读取 Issue，保留线上内容不变。

```bash
atb new --from-issue 42 --agent claude --allow "src/api/**"
```

按需运行 `atb init --hooks`，启用提交范围检查和任务工作树推送保护。
安装前请先检查已有钩子。

将 [`examples/github-action-atb-ci.yml`](https://github.com/LingXi-fur/agent-taskboard/blob/main/examples/github-action-atb-ci.yml) 复制到 `.github/workflows/`，设置目标分支，并在运行器上准备好活跃任务的分支和工作树。
工作流检查仓库健康和待审任务的合并条件，用 `atb lint --format github` 在任务单上标注问题，
用 `atb check --all --format github` 标注越界文件。
运行 `atb check --all --format sarif > atb-check.sarif` 可保存 SARIF 2.1.0 报告。
两种格式均保留原有退出码。

### 从终端启动助手

在本地 `[runners.<agent>]` 中配置可信命令。预演不会写入文件，
确认命令后再启动。

```bash
atb run T002 --dry-run
atb run T002 --start --check
```

另开终端，用 `atb run T002 --status` 查看状态，或用 `atb run T002 --tail` 读取最近日志。
需要停止正在运行的进程组时，执行 `atb run T002 --cancel`。

用 `atb run T002 --preset antigravity --dry-run --json` 在本地查看 `prompt_preview` 中给 Gemini 的交接正文。纯文本预演仅显示命令和路径等信息。
实际运行会通过 `agy` 发送给模型提供方，可能消耗额度。

## 本地数据与安全

控制台默认监听 `127.0.0.1:8766`。旁观者可以使用 `atb serve --read-only`。
绑定非回环地址时会禁用写入，有访问权限的人仍可以读取项目数据。

任务单位于 `.taskboard/tasks/`。执行代码前请检查测试命令和运行模板，分享报告前请检查日志。
工作树能分开存放文件，无法提供安全沙箱。

[安全策略](https://github.com/LingXi-fur/agent-taskboard/blob/main/SECURITY.md) · [贡献指南](https://github.com/LingXi-fur/agent-taskboard/blob/main/CONTRIBUTING.zh-CN.md) · [更新日志](https://github.com/LingXi-fur/agent-taskboard/blob/main/CHANGELOG.md) · [MIT 许可证](https://github.com/LingXi-fur/agent-taskboard/blob/main/LICENSE)
