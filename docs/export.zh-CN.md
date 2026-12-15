# `atb export --json` —— 稳定的只读导出（schema 1）

`atb export --json` 在 stdout 打印一个 JSON 对象，供其他工具（例如成本面板）
通过子进程读取。它是**只读**的：不写任何 agent 会话存储，也不改 `.taskboard/`。

```bash
atb export --json > export.json
atb export --json --since 2026-11-01          # 只看该日期之后仍有活动的任务
atb export --json --max-days 30               # 限制会话扫描范围
atb export --json --no-cache                  # 跳过按文件的解析缓存
```

不带 `--json` 时只打印一行用法说明、退出码 2——JSON 是唯一输出格式，stdout
里不会混入其他内容。

## 稳定性承诺

- `schema` 标识载荷结构。**同一个 schema 版本内只新增字段**，绝不删除、
  改名或改变字段含义。
- 破坏性修改会把 `schema` 加 1。读取方遇到不认识的 schema 应拒绝处理。
- 读取方必须忽略不认识的额外字段。
- 文件始终是 UTF-8 JSON，不是 HTML，也不是 NDJSON。

## 字段

| 字段 | 类型 | 含义 |
|---|---|---|
| `schema` | int | 导出格式版本（当前为 `1`）。 |
| `generated` | ISO-8601 字符串（UTC） | 生成时间。 |
| `repo` | 字符串 | **主** worktree 的绝对路径（即使命令在 linked 任务 worktree 里运行）。 |
| `target` | 字符串 | `config.toml` 里的目标分支。 |
| `tasks` | 数组 | 每个任务一个对象，按 id 排序。 |
| `tasks[].id` | 字符串 | 任务 id，例如 `T036`。 |
| `tasks[].title` | 字符串 | 任务单标题。 |
| `tasks[].agent` | 字符串 | 任务单里的 agent/window。 |
| `tasks[].status` | 字符串 | `todo`、`doing`、`review`、`rework`、`done`、`dropped`。 |
| `tasks[].branch` | 字符串 \| null | 任务分支；从未开始时为 `null`。 |
| `tasks[].created` | ISO-8601 字符串（UTC）\| null | 任务单创建时间。 |
| `tasks[].done_at` | ISO-8601 字符串（UTC）\| null | 任务单最后一次进入 `done` 的时间。 |
| `tasks[].merged` | bool | 目标分支上存在该任务的合并提交。 |
| `tasks[].merge_commit` | 字符串 \| null | 该合并提交的完整 sha。 |
| `tasks[].rework_count` | int | 任务单里返工备注的条数。 |
| `tasks[].sessions` | 数组 | 对应到该任务的 agent 会话（先按 worktree 目录、再按分支）。 |
| `tasks[].sessions[].adapter` | 字符串 | `antigravity`、`claude-code`、`codex`、`gemini-cli`、`opencode`，或插件 adapter 名。 |
| `tasks[].sessions[].id` | 字符串 | 各工具的**原生**会话 ID（Antigravity 的会话 uuid、Claude Code 的 `sessionId`、Codex rollout 的会话 id、Gemini 的 `sessionId`、OpenCode 的会话 id）——用它和你自己的数据关联。 |
| `tasks[].sessions[].started_at` | ISO-8601 字符串（UTC）\| null | 整个会话的开始时间。 |
| `tasks[].sessions[].last_active_at` | ISO-8601 字符串（UTC）\| null | 整个会话的最后活动时间。 |
| `tasks[].sessions[].from` | ISO-8601 字符串（UTC）\| null | 该**段**的起始时间。 |
| `tasks[].sessions[].to` | ISO-8601 字符串（UTC）\| null | 该段的结束时间。 |
| `tasks[].sessions[].basis` | 字符串 | 这一段靠哪种证据归属：`worktree`、`command`、`time_window`。 |
| `tasks[].sessions[].usage` | 对象 \| null | **这一段**的 token 合计（`input`、`output`、`cache_read`、`cache_write`、`total`）；没有记录时为 `null`。`total` 按各工具自己的口径：Codex 的 `input` 已含 `cache_read`，`total` 取 Codex 的 `total_tokens`（没有时为 `input + output`），不重复计缓存读。 |
| `tasks[].usage` | 对象 \| null | 该任务各段用量之和；没有任何段记录用量时为 `null`。只统计 token，atb 没有价格表。 |
| `tasks[].file_activity_at` | ISO-8601 字符串（UTC）\| null | 最近文件/提交活动时间（该任务分支 tip、未提交文件 mtime、worktree 创建时间）。 |
| `tasks[].session_activity_at` | ISO-8601 字符串（UTC）\| null | 最近一次 agent 会话段结束时间。 |
| `tasks[].stale` | 布尔 | 仅 `doing`：最近活动距今严格超过 `stale_hours`（默认 3）且未提交改动未在增长。 |
| `tasks[].stale_reason` | 字符串 \| null | 固定规则给出的原因；无确凿依据时为 `null`。 |
| `excluded` | 对象 | 明确未归属的证据诊断（#45 新增，读取方可以忽略）。 |
| `excluded.off_repo_time_window` | 对象 | 因无 cwd 会话引用了本仓库及其任务 worktree 之外的真实文件而被跳过的按时间窗口归属。 |
| `excluded.off_repo_time_window.sessions` | 整数 | 这类会话数。 |
| `excluded.off_repo_time_window.segments` | 整数 | 按旧规则本会产生的时间窗口段数。 |
| `excluded.off_repo_time_window.usage` | 对象 \| null | 这些段本会贡献的 token 合计（`input`、`output`、`cache_read`、`cache_write`、`total`）；无记录时为 `null`。 |

## 会话分段

一个长 agent 会话可能横跨多个任务（同一个 OpenCode 窗口先做 T001、再做 T002……）。
会话会按证据切成段，优先级从高到低：

1. `worktree` —— 工具调用或消息里出现任务 worktree 路径，且与任务单记录的路径精确匹配
   （最长匹配优先）。
2. `command` —— 工具调用或消息里出现 `atb start|check|review|sync|done|prompt|note T0xx`。
3. `time_window` —— 事件落在某任务 `start` 到首次 `review`（没有 review 则为 `done`）
   之间，且**只有一个**任务的时间段匹配。多个任务重叠又没有其他证据时，这一段
   不归属——atb 不做猜测。

下面这条拦截规则只作用于没有工作目录的会话（Antigravity 等）；有工作目录的会话照旧可以按时间窗口归属。如果无工作目录的会话的证据里出现
任何本机真实存在、但不在本仓库根目录或任何任务 worktree 之下的绝对路径，atb
认为它在做别的项目，整个会话都不再按时间窗口归属；
`excluded.off_repo_time_window` 记录被排除的会话、段数和 token。判断时会忽略
Antigravity 自身的数据目录（`~/.gemini/antigravity` 或由 `ATB_ANTIGRAVITY_DIR`
推导的目录）以及系统临时目录（`tempfile.gettempdir()`，以及 macOS 的
`/private/var/folders`、`/private/tmp`），这些路径既不算本仓库内，也不算仓库外。
工具调用里的 `worktree`、`command` 证据仍然生效；有工作目录的会话完全不受影响。

归属会一直延续到下一次证据切换任务；相邻且同任务的段会合并。同一个原生会话 ID
可以出现在多个任务下，各自带自己的 `from`/`to`/`basis`/`usage`。

如果会话的工作目录（或分支）本来就属于某个任务，则保持为整段会话，`basis`
为 `worktree`、`from`/`to` 等于会话起止——已有数据的含义不变。

Antigravity 会话没有工作目录（临时项目模式的会话只有 `outside-*` id），
靠工具调用里的文件绝对路径（从 `file://` URL 解码）和任务时间窗口归属。
若工具调用指向其他项目，该会话不再使用时间窗口，而是计入
`excluded.off_repo_time_window`，不会被算到当时碰巧开着的任务上。

识别证据只读取工具名、路径、命令和短文本前缀；完整消息正文和工具输出不会出现在导出里，也不会写入解析缓存。

## 解析缓存

`atb export` 会维护按会话文件粒度的解析缓存，避免每次导出都重新解析、解压未变化的会话文件。

- **缓存位置**：优先 `$ATB_CACHE_DIR`；未设置时使用 `$XDG_CACHE_HOME/agent-taskboard/`；再没有则使用 `~/.cache/agent-taskboard/`。
- **缓存键**：文件真实路径（`os.path.realpath`）+ 文件大小 + `st_mtime_ns` + adapter 名称 + 内部常量 `CACHE_VERSION`。文件发生改动或解析逻辑升级（`CACHE_VERSION` 加一）时缓存自动失效；缓存文件读不了、损坏或版本不匹配时静默忽略并重新解析，不报错。某 adapter 完整扫描结束后，磁盘上已不再见到的文件会从缓存里删除。
- **缓存内容**：各基于文件的 adapter（`claude-code`、`codex`、`gemini-cli`、`antigravity`）从单个会话文件解析出的结果，包括会话元数据（`id`、`cwd`、`branch`、`started_at`、`last_active_at`、`model`、最长 120 字的 `last_message` 摘要、待回复标记、`extra`）、会话 token 用量，以及 `SessionEvent` 列表（时间戳、evidence 摘要、逐事件用量）。**注意**：evidence 摘要里可能包含文件路径、工具名、命令片段以及用于任务归属的短文本前缀（完整消息正文和工具返回内容不会被缓存）。OpenCode 直接只读查询 SQLite 数据库，不走文件缓存；Antigravity 的缓存键还包含 `<uuid>.db-wal` 的大小和 mtime，因为应用运行时可能只写 WAL、主数据库文件保持不变。
- **写入与权限**：写入时先写同目录临时文件、再通过 `os.replace` 原子替换，文件权限为 `0600`（仅当前用户可读写）。
- **如何关闭**：命令行加 `--no-cache`（`atb export --json --no-cache`），或设置环境变量 `ATB_NO_CACHE=1`。关闭后完全不读也不写缓存目录，行为与无缓存一致。

## Windows 与性能

- 与所有 atb 命令一样，`export` 支持 Windows、macOS、Linux；载荷里的路径
  是生成导出那台机器上的绝对路径。
- 默认扫描全部历史会话。冷缓存下会解析所有会话文件（Codex 的 `.zst` 压缩文件
  每个只解压一次）；热缓存下未变化的文件直接命中缓存。`--max-days N` 可把扫描
  限制为最近 N 天有活动的会话。
- 会话元数据走 adapter 现有的头尾有界读取；usage 只对映射到任务的会话
  按需解析。
