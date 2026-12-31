# 多 Agent 实战菜谱（Cookbook）

> 面向多 AI 编程 Agent 并行协作的即拷即用工程化实战配方——基于 `agent-taskboard`（`atb`），零第三方依赖、严格本地优先、绝不自动 Push。
>
> 相关文档：[中文 README](../README.zh-CN.md) · [English Cookbook](recipes.md) · [使用指南](guide.zh-CN.md) · [JSON API 契约](api.md) · [示例与 CI](../examples/README.md)

## 配方速览

| # | 配方 | 适用场景 | 核心命令 |
|---|---|---|---|
| 1 | [60 秒从 GitHub Issue 到带证据 PR](#配方-1--60-秒从-github-issue-到带证据-pr) | 把 Issue 转化为带范围契约、实跑测试、可直接提 PR 的交付 | `atb init --agent-rules --hooks`, `atb new --from-issue`, `atb diff --stat`, `atb check --test`, `atb pr --copy` |
| 2 | [3 个不同 Coding Agent 并行开发不撞车](#配方-2--3-个不同-coding-agent-并行开发不撞车) | Claude Code、Codex 与 Cursor/Windsurf 同仓并行开发 | `atb start`, `atb dispatch`, `atb conflicts`, `atb top`, `atb serve --open`, `atb sync --all --dry-run` |
| 3 | [为 Claude Code、Cursor、Windsurf、Codex、OpenCode 与 Antigravity 接入零依赖原生 MCP](#配方-3--为-claude-codecursorwindsurfcodexopencode-与-antigravity-接入零依赖原生-mcp) | 让编程 Agent 通过原生 MCP 读取看板与校验（支持 `--read-only`） | `atb mcp --print-config all`, `atb mcp --read-only` |
| 4 | [可选无头 Agent 自动化（`[runners.<agent>]`）](#配方-4--可选无头-agent-自动化runnersagent) | 在隔离 worktree 内按需无头启动 Agent CLI 并自动收日志与验收 | `atb run --list-presets`, `atb run T001 --dry-run`, `atb run T001 --start --check` |
| 5 | [微服务多仓库指挥中心](#配方-5--微服务多仓库指挥中心) | 单面板跨多仓库巡检冲突、卡住任务、阻塞与可合并队列 | `atb workspace init`, `atb workspace status`, `atb serve --workspace` |
| 6 | [每日多 Agent 站会摘要、安全归档与 PR CI 巡检](#配方-6--每日多-agent-站会摘要安全归档与-pr-ci-巡检) | 一键生成每日晨会摘要、清理归档旧单与 PR 自动体检 | `atb standup --format markdown --copy`, `atb gc`, `atb archive --keep-recent 20 --apply`, `atb lint`, `atb doctor` |

> **环境前置条件**：需安装 Python 3.11+、Git 2.38+ 与 `atb`（安装方式见 [中文 README](../README.zh-CN.md)）。配方 1 的 `--from-issue` 额外依赖已登录本机的 `gh` CLI（仅执行严格只读查询）。想先在零风险的临时演示仓库中完整体验？直接运行 `atb serve --demo --open` 或 `bash examples/walkthrough.sh`（见 [`walkthrough.sh`](../examples/walkthrough.sh)）。

---

## 配方 1 — 60 秒从 GitHub Issue 到带证据 PR

**目标**：把 GitHub Issue `#42` 快速转化为独立 worktree 中的受控任务单，通过范围校验与实跑测试，并一键生成自动附带 `Closes #42` 的高质量 PR 描述——全程不让任何 Agent 越界改文件或擅自 push。

### 1. 一条命令完成仓库接入

`atb init` 会自动探测仓库默认分支与常见测试命令（`pytest`、`unittest`、`cargo test`、`go test ./...`、`npm`/`pnpm`/`yarn`/`bun test`、`make test`）。传入 `--agent-rules` 会幂等写入 `AGENTS.md` 协作规则片段（也可传 `--agent-rules CLAUDE.md`）；传入 `--hooks` 会安装 worktree 感知的 `pre-commit` 范围守卫与 `pre-push` 防误推钩子，在主 worktree 上零开销直通：

```bash
atb init --detect --lang zh
atb init --agent-rules --hooks
```

### 2. 从 GitHub Issue `#42` 导入带范围契约的任务单

`atb new --from-issue` 仅调用只读 `gh issue view`，自动填充任务标题（`#42 <Issue 标题>`）、原 Issue 链接、标签以及未勾选的 `- [ ]` 验收复选框，并在任务单头部记录 `issue` 与 `issue_url`：

```bash
atb new --from-issue 42 --agent claude --allow "src/**" --allow "tests/**" --deny "src/auth/**"
```

*（同时支持 `#42`、`owner/repo#42` 或完整 GitHub Issue URL，并可自由搭配 `--issue-repo OWNER/REPO`、`--template`、`--like` 与 `--dry-run`。）*

### 3. 开独立 worktree 并复制交接提示词

先在 `.taskboard/tasks/T001.md` 检查导入的验收项。若内容为空，补上一条可复现的预期结果再启动。

```bash
atb start T001
atb prompt T001 --lang zh --copy
```

把剪贴板中的自包含交接提示词粘贴给 Claude Code。Agent 会在 `T001` 专属的 `git worktree`（`../<repo>-tasks/T001`）内工作。由于已安装 `--hooks`，任何触碰 `src/auth/**` 或超出 `allow` 范围的改动都会在 `git commit` 瞬间被拦截，任务 worktree 内直接 `git push` 也会被自动阻断。

### 4. 核验 Diff 范围并实跑测试

当 Agent 在任务分支提交代码并回报完成后：

```bash
atb diff T001 --stat
atb check T001 --test
```

- `atb diff T001 --stat` 按文件展示增删行统计，并逐文件标注 `[ok]`、`[OUTSIDE]`、`[DENIED]` 范围徽章（运行 `atb diff T001` 可查看终端彩色 unified diff）。
- `atb check T001 --test` 对已提交与未提交变更执行 `allow`/`deny` 范围校验，在任务 worktree 内实跑测试并将任务提交（`head_sha`）、工作树状态、命令、退出码与耗时记录到 `.taskboard/runs/`（可加 `--strict` 在存在未提交改动时报错，或加 `--isolate-home` 使用临时隔离 `HOME` 跑测）。

### 5. 一键生成带证据的 PR 描述（自动附加 `Closes #42`）

```bash
atb pr T001 --copy
atb pr T001 --lang zh --copy
```

`atb pr` 严格只读（绝不自动 push，也不会调用 `gh`），基于真实 git 证据直接把完整 Markdown PR 正文复制到剪贴板：

- 自动汇总提交列表、结构化 diffstat、范围检查结论、最近一次测试记录、`git merge-tree` 冲突状态、验收清单与可选进度备注（传 `--no-notes` 可省略备注）。
- 自动剥离内部 `## 返工` / `## Rework` 记录，避免审查往返沟通泄露到公开 PR 中。
- 由于 `T001` 通过 `--from-issue` 创建，正文末尾会自动附加 `Closes #42`（跨仓则为 `Closes owner/repo#42`）。
- 若仍存在合并阻塞项，会在顶部自动插入 `> [!WARNING]` 提示块，并在 stderr 打印可直接核对的 `gh pr create ...` 参考命令。

如果希望在本地直接完成审查与 `--no-ff` 合并（不走远程 PR）：

```bash
atb review T001 --lang zh
atb done T001 --merge --clean
```

---

## 配方 2 — 3 个不同 Coding Agent 并行开发不撞车

**目标**：让 **Claude Code**、**Codex** 与 **Cursor**（或 **Windsurf**）在同一仓库同时推进 3 项并行任务，在真正合并前提前抓住文件重叠与合并冲突，杜绝互相覆盖工作区。

### 1. 创建 3 张边界清晰的任务单

为每个 Agent 划定明确的 `allow` / `deny` 文件边界（若存在先后依赖，可叠加 `--depends`）：

```bash
atb new "新增 API 限流器" --agent claude --allow "src/api/**" --allow "tests/test_api*.py" --deny "src/auth/**"
atb new "重构计费重试逻辑" --agent codex --allow "src/billing/**" --allow "tests/test_billing*.py"
atb new "优化设置面板交互" --agent cursor --allow "web/settings/**" --deny "src/**"
```

*（使用 Windsurf、Cline/Roo Code、OpenCode、Gemini CLI 或 Antigravity？只需将 `--agent` 设为 `windsurf` 或对应标签即可——`atb` 内置 8 大本机会话只读适配器，自动读取会话活跃度且不锁数据库。）*

### 2. 并行拉起独立 worktree 并复制转发清单

```bash
atb start T001
atb start T002
atb start T003
atb dispatch --lang zh --copy
```

每个任务都会获得专属分支与独立 worktree 目录（`../<repo>-tasks/T001`、`T002`、`T003`），3 个 Agent 可同时改代码、构建与跑测试，互不干扰。

若已有独立分支的工作树，可跳过该任务的创建与启动。先预览建议范围，再去掉 `--dry-run` 登记为进行中。

```bash
atb adopt ../api-fix --agent codex --dry-run
```

### 3. 实时监控全部 Agent（终端 TUI 或液态玻璃 Web 控制台）

按你的工作习惯任选其一，或左右分屏同时开启：

```bash
# 方案 A：零依赖只读终端实时交互看板
# 快捷键：↑/↓ 或 j/k 切换 · s 仅看卡住 · r 工作树雷达 · R / Space 刷新 · l 切换中英文 · ? 帮助 · q 退出
atb top

# 方案 B：离线 Apple 液态玻璃 Web 控制台（看板 + 列表 + 内联 Diff + 依赖 DAG）
atb serve --open
```

在 `atb serve --open` 中：

- 按 `v` 一键切换 **列表视图** 与 **5 列看板**（`待办 / 进行中 / 审查中 / 返工 / 完成`），按 `/` 实时搜索，按 `⌘K` / `Ctrl+K` 唤起全局命令面板。
- **带工程门禁的看板拖拽**自动守护状态机流转：
  - `待办 → 进行中` 自动创建 worktree（`返工 → 进行中` 复用已有 worktree）。
  - `进行中 / 返工 → 审查中` 自动计算就绪状态与阻塞项。
  - `进行中 / 审查中 → 返工` 强制弹出修改意见弹窗（意见会自动置顶到下次 `atb prompt`）。
  - `审查中 → 完成` 实时刷新合并门禁并弹出本地 `--no-ff` 合并确认框（绝不自动 push）。
  - 非法跨越（如直接从 `待办` 拖到 `完成`，或从 `完成` 拖回）会被立即拦截并给出 Toast 说明。
- 想在后台切到别的窗口干活时自动收桌面提醒？运行持续巡检：
  ```bash
  atb watch --loop --stall 30 --activity --notify --notify-on all --lang zh
  ```

### 4. 零接触探测真实合并冲突并预演同步

```bash
atb conflicts
atb check --all --test
atb sync --all --dry-run
```

- `atb conflicts` 使用只读 `git merge-tree --write-tree` 对所有活跃分支做两两模拟合并——在不触碰任何 worktree 的前提下，精准区分**真实合并冲突**、同文件可自动合并重叠与主线基线漂移。
- `atb check --all --test` 批量核对活跃任务的改动范围并执行已配置的测试。任务单损坏、不可读，或活跃任务缺少 `base`、`branch`、工作树时，`atb check --all` 默认报告覆盖不完整。CI 可用 `atb check --all --test --strict` 将漏检和未提交改动视为失败。
- `atb sync --all --dry-run` 在零改动前提下预演所有活跃分支向目标分支 rebase 时是否会撞车。

当 `T001` 率先合并回主分支、导致 `T002`/`T003` 落后于基线时，一键安全同步其余分支（若某条分支发生冲突会自动撤回原提交，不波及健康分支）：

```bash
atb review T001 --lang zh
atb done T001 --merge --clean
atb sync --all --rebase
```

若审查发现问题需要 Agent 修复，把返工意见写入任务单，下次交接自动置顶：

```bash
atb rework T002 --note "补充 HTTP 429 的 retry-after 回归测试"
atb prompt T002 --lang zh --copy
```

---

## 配方 3 — 为 Claude Code、Cursor、Windsurf、Codex、OpenCode 与 Antigravity 接入零依赖原生 MCP

先用临时仓库试一次交接，再为客户端选择合适的访问范围。如果 GUI 客户端找不到 PATH 中的 `atb`，请用 `--command` 指定可执行文件。

### 1. 一键生成目标客户端的配置片段

```bash
# 打印所有内置客户端配置（claude, cursor, codex, antigravity, opencode）
atb mcp --print-config all --read-only
atb mcp --demo --print-config codex
atb mcp --scan-only --repo /path/to/your-repo --print-config codex

# 或仅生成单个客户端并绑定具体仓库路径（可选 --read-only）
atb mcp --print-config claude --repo /path/to/your-repo
atb mcp --print-config cursor --repo /path/to/your-repo --read-only

# OpenCode 2 / OpenCode 1
atb mcp-config --format v2 --repo /path/to/your-repo --read-only
atb mcp-config --format v1 --repo /path/to/your-repo --read-only
```

对于使用 `mcpServers` JSON 的其他客户端，先预览通用安装计划。将 `--dry-run` 换成 `--apply` 才会写入。`--config` 指向客户端配置，`--command` 指向单个可执行文件。

```bash
atb mcp install --client generic --config client.json --command "/opt/My Tools/bin/atb" --read-only --dry-run --json
```

### 2. 将片段放入对应客户端配置

**Claude Code**（一条命令注册，或写入 `.mcp.json` / `~/.claude.json`）：

```bash
claude mcp add agent-taskboard -- atb mcp --repo /path/to/your-repo
```

**Cursor**（`.cursor/mcp.json` 或 `~/.cursor/mcp.json`）、**Windsurf**（`~/.codeium/windsurf/mcp_config.json`）与 **Antigravity**（`mcp_config.json`）：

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

**Codex**（`~/.codex/config.toml`）：

```toml
[mcp_servers.agent-taskboard]
command = "atb"
args = ["mcp", "--repo", "/path/to/your-repo"]
```

**OpenCode 2** 使用项目目录或全局的 `opencode.json`。用 `atb mcp --repo /path/to/your-repo --print-config opencode` 生成 JSON，并将条目合并到 [`mcp.servers`](https://opencode.ai/docs/mcp-servers/) 下。旧版 OpenCode 1 用 `--print-config opencode-v1` 生成直接放在 `mcp` 下的格式。只选一个版本，保留原有服务。

```json
{
  "mcp": {
    "servers": {
      "agent-taskboard": {
        "type": "local",
        "command": ["atb", "mcp", "--repo", "/path/to/your-repo"]
      }
    }
  }
}
```

### 3. 为审查与观察会话开启 `--read-only` 安全只读模式

接入代码审查助手、巡检机器人或低权限会话时，附加 `--read-only` 即可彻底关闭所有写工具：

```bash
atb mcp --repo /path/to/your-repo --read-only
```

| 运行模式 | 暴露能力清单 |
|---|---|
| `--demo` 或 `--scan-only` | `atb_scan`、`atb_handoff` 和统计资源 `atb://scan`。未初始化看板时自动限制为扫描模式。 |
| 看板加 `--read-only` | 15 个只读工具，包括 `atb_scan`、`atb_handoff`、`atb_status`、`atb_next`、`atb_show`、`atb_prompt`、`atb_conflicts`、`atb_lint`、`atb_doctor`、`atb_log`、`atb_diff`、`atb_stats`、`atb_pr`、`atb_standup`、`atb_archive_list`。 |
| **看板默认模式（读 + 写）** | 上述 15 个只读工具 + **9 个写工具**（共 **24 个工具**）：`atb_new`（支持 `template` 与 `from_issue`）、`atb_edit`、`atb_start`、`atb_check`、`atb_note`、`atb_review`、`atb_rework`、`atb_sync`（默认 `dry_run: true`）、`atb_archive_apply`。本地合并（`done --merge`）与 `git push` **永不**通过 MCP 暴露。 |

两种看板模式均提供 5 个固定资源，包括 `atb://scan`、`atb://status`、`atb://conflicts`、`atb://stats` 和 `atb://standup`，另有 `atb://tasks/<ID>`。
用 `atb_edit` 修改未完成任务的范围。`atb_new` 和 `atb_edit` 都拒绝 `test` 字段，请在本地配置测试命令。

### 4. 即拷即用的 MCP Agent 提示词

如果客户端支持 MCP 提示词，选择 `atb_review_file`，设置 `file=src/cart.ts`，中文用 `lang=zh`，英文用 `lang=en`。也可直接使用下面的请求。

> 动手修改 `src/cart.ts` 前，请用 `atb_scan` 检查这个文件并设置 `details=true`。先看 `edits`，即使我还没动手也能知道哪些工作树已改过它。若 `findings` 有重叠，把该条的 `file` 和 `id` 分别传给 `atb_handoff` 的 `file` 和 `finding`，加 `lang=zh`。显示共同复核草稿，保留两边改动，不要发送。若编号过期，重新扫描。

- **开工前看板与冲突雷达巡检**：
  > “先调用 `atb_status` 和 `atb_conflicts` 查看当前并行活跃任务及是否存在文件重叠，再用 `atb_show` 读取 `T001` 的范围契约与验收清单，确认无误后再改代码。”
- **自检范围、跑测试、写备注并提交审查**：
  > “对 `T001` 调用 `atb_check`（设置 `run_tests=true`、`strict=true`）。如果全部通过，调用 `atb_note` 记录简明进展，再调用 `atb_review` 将 `T001` 推进到审查状态。”
- **起草带证据的 PR 正文**：
  > “对 `T001` 调用 `atb_pr`（设置 `lang=\"zh\"`），返回生成的 Markdown PR 正文并列出所有尚未消除的合并阻塞项。”
- **每日晨会摘要与归档体检**：
  > “调用 `atb_standup`（`since=\"24h\"`）和 `atb_archive_list`（`keep_recent=20`），汇总过去 24 小时已交付、待审查与卡住的任务，并列出可安全归档的旧任务单。”

---

## 配方 4 — 可选无头 Agent 自动化（`[runners.<agent>]`）

**目标**：默认保持手工可控（`atb prompt --copy`），仅在你信任且需要批量自动化时，按 Agent 维度声明 `[runners.<agent>]`，在隔离 worktree 内无头启动 Agent CLI，并自动留存日志与跑完后校验。

### 1. 查看内置 Runner 预设

```bash
atb run --list-presets
```

也可直接参考带完整注释的配置模板 [`examples/runners.toml`](../examples/runners.toml)。

### 2. 在 `.taskboard/config.toml` 中仅启用你信任的 Runner

将所需配置写入本地配置文件。占位符 `{prompt_file}`、`{worktree}`、`{branch}`、`{id}`、`{title}` 由 atb 转义，请勿给占位符再加引号。

POSIX 示例

```toml
[runners.claude]
command = 'claude -p "$(cat {prompt_file})"'
timeout = 1800

[runners.codex]
command = "codex exec - < {prompt_file}"
timeout = 1800

[runners.opencode]
command = 'opencode run "$(cat {prompt_file})"'
timeout = 1800
```

Windows 下可从 PowerShell 运行 `atb run --list-presets`。以下模板由 Windows 命令解释器执行，使用标准输入。只需选择对应平台的一组配置。

```toml
[runners.claude]
command = "claude -p < {prompt_file}"

[runners.codex]
command = "codex exec - < {prompt_file}"

[runners.opencode]
command = "opencode run < {prompt_file}"

[runners.gemini]
command = 'gemini -p "Follow the instructions on stdin." < {prompt_file}'
```

### 3. 执行前务必先用 `--dry-run` 预演最终命令

```bash
# 若 T001 已经启动 worktree：
atb run T001 --dry-run

# 即使加了 --start，预演也不会创建工作树。
atb run T001 --start --dry-run
atb run T001 --preset antigravity --dry-run --json --lang zh
```

纯文本预演只显示命令和路径等信息。Antigravity 的 `--dry-run --json` 会在 `prompt_preview` 中显示交接正文，实际启动后才通过 `agy` 发送给模型提供方。预演只读。显示的提示词路径仅供预览，不会写入文件、改变任务状态或启动 Agent。

### 4. 无头执行并自动跑范围检查与测试

```bash
atb run T001 --start --check
```

- `--start` 确保独立 worktree 已就绪，并将 `todo`/`rework` 推进到 `doing`。
- `atb` 以 `T001` 的 worktree 为工作目录启动配置命令，强制执行 `timeout` 超时保护，并把 stdout/stderr 与结构化元数据写入 `.taskboard/agent-runs/`。
- `--check` 在 Runner 退出后立刻自动执行 `atb check T001 --test`，第一时间落盘范围校验与测试证据。
- 需要单次临时覆盖或接入脚本时，可使用 `--cmd`、`--timeout`、`--lang` 或 `--json`：
  ```bash
  atb run T001 --cmd 'claude -p "$(cat {prompt_file})"' --lang zh --timeout 1800 --json
  ```

在另一个终端查看运行状态和最近日志。仅在需要停止任务进程组时执行最后一行。

```bash
atb run T001 --status
atb run T001 --tail
atb run T001 --cancel
```

### 5. 在 Web 控制台抽屉内安全预演 / 启动并查看日志

启动本地 Web 控制台，将无头运行日志与内联 Diff、范围徽章放在同一抽屉中对照查看：

```bash
atb serve --open
```

点开任务 `T001` 的详情抽屉：

- **抽屉内安全预演与启动**：可先执行预演（`dry_run: true`）确认当前任务对应的 `[runners.<agent>]` 已就绪，再一键后台启动（`POST /api/v1/tasks/T001/run` 仅允许调用服务端启用的 Runner，严格拒绝任何 HTTP 自定义命令覆盖）。运行期间抽屉会显示脉冲式「运行中…」状态胶囊，并每 2.5 秒轮询 `GET /api/v1/tasks/T001/run-log` 直至任务完成。
- **展开最近一次 Agent 运行日志**：直接查看退出码、运行耗时与捕获的日志尾部。出于安全考虑，`GET /api/v1/runners` 绝不暴露原始命令字符串或密钥。随时运行 `atb doctor` 即可确认 `.taskboard/agent-runs/` 已被 `.gitignore` 正确忽略。

---

## 配方 5 — 微服务多仓库指挥中心

**目标**：在一个终端汇总表和同一个 Web 控制台里，同时统筹多个微服务仓库（`api-service`、`web-app`、`worker`、`shared-sdk`）的并行 Agent、冲突告警与待审查任务。

### 1. 自动扫描已初始化的仓库生成 `workspace.toml`

`atb workspace init` 会递归扫描指定根目录下的 `.taskboard/config.toml`（自动跳过 `.git`、`node_modules`、`.venv`、`venv`、`__pycache__`、已链接的 git worktree 以及符号链接目录）：

```bash
atb workspace init ~/code --out ~/.config/atb/workspace.toml
```

需要同时扫描多个父目录、增加扫描深度或覆盖已有配置？

```bash
atb workspace init ~/code ~/work --max-depth 3 --out ~/.config/atb/workspace.toml --force
```

也可以参考 [`examples/workspace.toml`](../examples/workspace.toml) 手工维护工作区清单：

```toml
[[repos]]
name = "api-service"
path = "~/code/api-service"

[[repos]]
name = "web-app"
path = "~/code/web-app"

[[repos]]
name = "worker"
path = "~/code/worker"
```

### 2. 在终端巡检多仓库汇总与跨仓库待处理队列

```bash
atb workspace status
atb workspace status --file ~/.config/atb/workspace.toml --json
```

`atb workspace status` 默认读取 `~/.config/atb/workspace.toml`，单个缺失或异常仓库会被安全隔离而不中断整体巡检；输出包含每个仓库的任务计数（`active`、`review`、`todo`、`done` 以及 `conflicts`、`stale`、`blocked`、`ready` 标记）以及按优先级排序的**跨仓库待处理队列**（`conflict → stale → blocked → ready`）。

### 3. 启动多仓库 Web 控制台指挥中心

```bash
atb serve --workspace ~/.config/atb/workspace.toml --open
```

- 在顶栏直接按名称切换仓库（`?repo=<name>`）。出于安全边界，HTTP 接口仅接受 `workspace.toml` 中已声明的仓库 `name`，绝不接受任意文件系统路径。
- 点击任意告警芯片或**跨仓库待处理队列**中的条目，即可一步跳转到对应仓库并自动打开该任务的详情抽屉、内联 Diff 与批量操作面板。

---

## 配方 6 — 每日多 Agent 站会摘要、安全归档与 PR CI 巡检

**目标**：零手工整理生成每日多 Agent 站会摘要，安全归档历史已完成任务单保持看板清爽高速，并在每次 GitHub Pull Request 中自动用 CI 校验 `.taskboard/**` 规范与仓库健康度。

### 1. 一键生成并复制每日站会摘要

```bash
atb standup --format markdown --copy
```

`atb standup` 严格只读，默认汇总过去 `24h` 的真实进展并格式化为可直接粘贴到 GitHub / Slack / 飞书的 Markdown：

- **已交付（Shipped）**：`--since` 窗口内（支持 `12h`、`24h`、`3d`、`7d` 或 `YYYY-MM-DD`）完成的任务
- **可合并（Merge-ready）** 与 **待解除阻塞（Blocked）** 的审查任务（附精确阻塞码）
- **进行中 / 返工中（In progress / Rework）**：标出卡住告警与最新进度备注
- **可立即派发（Up next）**（前置 `depends` 已全部完成的 `todo`）与当前活跃**冲突**

按单个 Agent 过滤、拉长回溯窗口或输出结构化 JSON 供脚本消费：

```bash
atb standup --since 3d --agent claude --lang zh --json
```

*（在 `atb serve` 中按 `s` 或通过 `⌘K` → **打开每日站会摘要**，可直接切换 `12h`/`24h`/`3d`/`7d` 窗口并一键复制 Markdown。）*

### 2. 清理已合并 worktree 并安全归档历史任务单

`atb gc` 与 `atb archive` **默认均为 dry-run 预演模式**，且绝不自动 commit 或 push：

```bash
# 1. 清理已完成/已废弃任务残留的干净、已合并 worktree 与分支
atb gc
atb gc --apply

# 2. 预演归档：在 .taskboard/tasks/ 中保留最近 20 张已完成任务单，其余预览移入归档
atb archive --keep-recent 20

# 3. 确认无误后执行归档（将符合条件的 done/dropped 任务单移入 .taskboard/archive/）
atb archive --keep-recent 20 --apply
```

内置安全门禁会自动跳过（并给出明确原因）以下任务：仍处于活跃态（`todo`/`doing`/`review`/`rework`）、仍残留本地 worktree 或分支、或仍被未完成任务的 `depends` 引用。新建任务（`atb new`）分配编号时会同时扫描 `.taskboard/tasks/` 与 `.taskboard/archive/`，确保已归档编号永不复用。

随时查看归档列表或一键恢复历史任务单：

```bash
atb archive --list
atb archive --restore T001
```

*（在 `atb serve` 中也可通过顶栏**归档**按钮或 `⌘K` → **打开归档管理**进行可视化预演、归档与恢复。）*

### 3. 接入开箱即用的 GitHub Actions PR 巡检工作流

将仓库内置的 [`examples/github-actions/taskboard-lint.yml`](../examples/github-actions/taskboard-lint.yml) 复制到你的项目工作流目录：

```bash
mkdir -p .github/workflows
cp examples/github-actions/taskboard-lint.yml .github/workflows/taskboard-lint.yml
git add .github/workflows/taskboard-lint.yml
git commit -m "ci: add agent-taskboard lint and doctor workflow"
```

开箱即得的能力：

- **最小权限原则（`permissions: contents: read`）**：在 `pull_request` 触及 `.taskboard/**` 时自动触发，同时支持手动 `workflow_dispatch`。
- **双只读体检门禁**：依次运行 `atb lint --json`（捕捉任务单 ID 不一致、`allow`/`deny` 冲突、缺少验收标准与断裂依赖）与 `atb doctor --json`（校验 git 环境、配置、任务单、归档、钩子与 `.gitignore` 卫生）。
- **直观 PR 反馈**：在变更行上输出行内告警注释，并将结构化 Markdown 体检报告表写入 `$GITHUB_STEP_SUMMARY`。
- **灵活定制**：可在工作流 `env:` 中锁定 `ATB_PACKAGE` 版本（例如 `agent-taskboard==0.2.0`），或按需开启 `STRICT_WARNINGS: "true"`、`LINT_ALL_SHEETS: "true"` 与 `FAIL_ON_DOCTOR`。

提交 PR 前，在本地运行完全一致的体检命令：

```bash
atb lint --json
atb doctor
```

---

## 延伸阅读

- 完整命令速查与协调者全生命周期：[使用指南](guide.zh-CN.md)（[English Guide](guide.md)）
- 英文版多 Agent 实战菜谱：[English Cookbook](recipes.md)
- HTTP JSON API v1、MCP 协议负载与 CLI `--json` 契约：[JSON API 契约](api.md)
- 可运行演示脚本与配置模板：[`examples/README.md`](../examples/README.md)
