# agent-taskboard (`atb`)

[![CI](https://github.com/LingXi-fur/agent-taskboard/actions/workflows/ci.yml/badge.svg)](https://github.com/LingXi-fur/agent-taskboard/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue.svg)](https://www.python.org/)
[![零第三方依赖](https://img.shields.io/badge/dependencies-0%20(stdlib%20only)-30D158.svg)](https://github.com/LingXi-fur/agent-taskboard/blob/main/pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-informational.svg)](https://github.com/LingXi-fur/agent-taskboard/blob/main/LICENSE)

[English](https://github.com/LingXi-fur/agent-taskboard/blob/main/README.md) · [协作指南](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/guide.zh-CN.md) · [多 Agent 实战菜谱](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/recipes.zh-CN.md) · [API](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/api.md)

**在合并前，找出并行 AI 编程助手之间的冲突。**

`atb scan` 直接检查已有的 Git 工作树，包括处于 detached HEAD 状态的检出。
哪些提交会冲突，哪些文件还有人正在改，终端里就能看清。
扫描无需初始化看板、安装钩子、注册账号或配置模型密钥。

## 扫描现有工作树

准备好 Python 3.11+、Git 2.38+ 和 [pipx](https://pipx.pypa.io/)，在你信任的仓库里运行以下命令。

```bash
pipx install git+https://github.com/LingXi-fur/agent-taskboard
atb scan --lang zh
```

以一个有三个工作树的商城项目为例，终端会显示这样的结果。

```text
3 个工作树  ·  W1 = main @ ba396bc128
 * W1  main  (storefront)  ↑0 ↓0  0 未提交
   W2  claude/checkout  (checkout)  ↑1 ↓0  1 未提交
   W3  codex/payments  (payments)  ↑1 ↓0  0 未提交
 确认冲突  W2 ↔ W3  src/routes.ts
 未提交重叠  W2 ↔ W3  src/cart.ts
先处理冲突，提交后重新扫描。
```

先看 `src/routes.ts`，两个分支的提交已经冲突。
再看 `src/cart.ts`，结算和支付两边需要先协调谁来改。
遇到「提交可自动合并」时，Git 能合并代码，合并后的功能仍需测试。

**离线 HTML 报告** · `atb scan --html review.html --lang zh`

![HTML 扫描报告，展示提交冲突、未提交重叠与可自动合并的修改](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/scan-zh.png)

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

按 `/` 搜索，用 `j`、`k` 选择任务，按 Enter 查看详情。
`t` 在 **3 种主题**间切换（Dark / Soft-Light / System Auto，即深色、柔光浅色和跟随系统）。
需要高对比度时，在控制台地址后加 `?theme=contrast`。按 `?` 查看快捷键。

## 工作原理

每项任务用一张 Markdown 任务单记录负责人、修改范围与验收标准。
各个助手在独立分支里工作。你查看差异、测试结果和冲突后，再决定是否在本地合并。

![从任务单到独立 Git 工作树、检查与审查的协作流程](https://raw.githubusercontent.com/LingXi-fur/agent-taskboard/main/docs/assets/architecture.svg)

## 30 秒本地上手

在至少有一次提交的可信仓库中，从主工作树开始。
按项目实际情况修改路径，并使用 `atb new` 返回的编号。

```bash
atb init
atb new "修正购物车总价" --agent codex --allow "src/cart/**" --allow "tests/**"
atb start T001
atb prompt T001 --lang zh --copy
```

检查 `.taskboard/config.toml` 自动识别的目标分支和测试命令。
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

### 已有工作树怎么办？

执行 `atb init` 后，可以用 `atb adopt` 代替 `new` 和 `start`。
先预览建议范围，再登记已有独立分支的关联工作树。

```bash
atb adopt ../payments --agent codex --dry-run --lang zh
atb adopt ../payments --agent codex --allow "src/payments/**" "tests/**" --lang zh
```

接管会创建一张「进行中」任务单，保留本地修改。后续操作使用返回的编号。
detached HEAD 可以直接扫描，接管前需要先切换到本地分支。

## 常用命令

| 命令 | 用途 |
|---|---|
| `atb scan` | 扫描 Git 登记的所有工作树，无需看板。 |
| `atb init` | 识别目标分支和测试命令。 |
| `atb new` | 分配助手，指定允许和禁止修改的路径。 |
| `atb start` | 创建任务分支与工作树。 |
| `atb adopt` | 登记已有的关联工作树。 |
| `atb prompt` | 为助手生成交接提示词。 |
| `atb serve --open` | 打开本地看板，查看任务详情。 |
| `atb conflicts` | 比较看板跟踪的任务分支。 |
| `atb diff` | 查看差异和文件范围标记。 |
| `atb check` | 检查范围，按需运行测试。 |
| `atb review` | 进入审查状态并列出阻塞项。 |
| `atb done` | 完成任务，可选本地合并。 |

[完整命令速查](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/guide.zh-CN.md#命令速查) · [六个多助手协作配方](https://github.com/LingXi-fur/agent-taskboard/blob/main/docs/recipes.zh-CN.md) · [示例和 CI 模板](https://github.com/LingXi-fur/agent-taskboard/blob/main/examples/README.md)

## 接入 MCP 客户端

在已初始化的仓库里，先用 `atb mcp --print-config <client> --read-only` 生成只读配置。
把对应片段复制到客户端。

```bash
atb mcp --print-config codex --read-only
atb mcp --print-config opencode --read-only
atb mcp --print-config all --read-only
```

Codex 使用 TOML。OpenCode 在 `mcp` 下配置本地命令数组。
Claude Code、Cursor 和 Antigravity 也有各自的配置说明。

- 共 **23 个工具**。只读模式提供 **14 个只读工具**，包括 `atb_scan`。
  去掉 `--read-only` 后，另外开放 **9 个写工具**，包括 `atb_edit`。
- **4 个固定资源**分别提供状态、冲突、统计和站会摘要。
  每张任务单另有一个 `atb://tasks/<ID>` 资源。
- 写模式允许客户端运行预先配置的测试。MCP 不接受自定义测试命令，
  也不提供合入目标分支或推送的工具。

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

### 从终端启动助手

在本地 `[runners.<agent>]` 中配置可信命令。预演不会写入文件，
确认命令后再启动。

```bash
atb run T002 --dry-run
atb run T002 --start --check
```

另开终端，用 `atb run T002 --status` 查看状态，或用 `atb run T002 --tail` 读取最近日志。
需要停止正在运行的进程组时，执行 `atb run T002 --cancel`。

## 本地数据与安全

控制台默认监听 `127.0.0.1:8766`。旁观者可以使用 `atb serve --read-only`。
绑定非回环地址时会禁用写入，有访问权限的人仍可以读取项目数据。

任务单位于 `.taskboard/tasks/`。执行代码前请检查测试命令和运行模板，分享报告前请检查日志。
工作树能分开存放文件，无法提供安全沙箱。

[安全策略](https://github.com/LingXi-fur/agent-taskboard/blob/main/SECURITY.md) · [贡献指南](https://github.com/LingXi-fur/agent-taskboard/blob/main/CONTRIBUTING.zh-CN.md) · [更新日志](https://github.com/LingXi-fur/agent-taskboard/blob/main/CHANGELOG.md) · [MIT 许可证](https://github.com/LingXi-fur/agent-taskboard/blob/main/LICENSE)
