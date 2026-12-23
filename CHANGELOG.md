# Changelog

All notable changes to `atb` are documented in this file.
`atb` 的重要变更记录在此文件中。

## [Unreleased]

### Added / 新增

- **Web Console Iteration 2 — Inline Git Diff Viewer, Dependency DAG, Live Agent Analytics, Sheet Editing, Branch Sync, Spotlight Palette & Shortcuts**: Upgraded `atb serve` with an inline clickable unified git diff viewer in the task drawer (`GET /api/v1/tasks/{id}/diff[?file=PATH]`, showing structured `+`/`−` hunks with line numbers across committed + uncommitted changes, with binary and truncation guards), a pure-SVG Dependency Graph (DAG) card with topological columns and clickable status-colored nodes whenever tasks declare `depends`, an async non-blocking Live Agent Performance Analytics card (`GET /api/v1/stats`: Done, Active, Rework rate, Median/P90 cycle time, Test failure rate), in-drawer task sheet editing (`POST /api/v1/tasks/{id}/edit` for title/agent/allow/deny/depends/body with cycle checks), branch sync preview (`dry_run: true`) and safe sync with automatic conflict abort (`POST /api/v1/tasks/{id}/sync`), clickable upstream `depends` / downstream `blocks` chips, an expandable last agent run log (`GET /api/v1/tasks/{id}/run-log`), a `⌘K` / `Ctrl+K` Spotlight Command Palette, `?` keyboard shortcuts help, and floating toast notifications. / **Web 控制台迭代 2（内联 Git Diff、依赖 DAG、实时 Agent 效能分析、抽屉内编辑、分支同步、Spotlight 命令面板与快捷键）**：为 `atb serve` 新增任务抽屉内可点击展开的结构化 unified git diff 阅读器（`GET /api/v1/tasks/{id}/diff[?file=PATH]`，带行号与 `+`/`−` 高亮，覆盖已提交 + 未提交改动并带二进制与截断保护）、在任务声明 `depends` 时自动呈现的纯 SVG 依赖关系图（DAG，拓扑分列与按状态着色的可点击节点）、异步非阻塞 Agent 效能分析卡（`GET /api/v1/stats`：完成数、进行中、返工率、周期中位/P90 与测试失败率）、抽屉内编辑任务单（`POST /api/v1/tasks/{id}/edit`，支持标题/Agent/`allow`/`deny`/`depends`/正文及环路校验）、落后分支同步预演（`dry_run: true`）与安全同步（`POST /api/v1/tasks/{id}/sync`，遇冲突自动撤回）、可点击上下游 `depends` / `blocks` 芯片、可展开的最近一次 Agent 运行日志（`GET /api/v1/tasks/{id}/run-log`）、`⌘K` / `Ctrl+K` 命令面板、`?` 快捷键帮助及浮动 Toast 通知。

- **Opt-in Headless Agent Runner (`atb run`)**: Added `atb run` for users who opt into running an agent CLI headlessly inside a task's isolated git worktree while keeping `atb prompt` manual by default. `atb run --list-presets` prints ready-to-paste `[runners.<agent>]` configs for Claude Code, Codex, OpenCode, Gemini CLI, and Aider; `atb run ID [--start] [--check] [--cmd TEMPLATE] [--lang zh|en] [--timeout SECONDS] [--dry-run] [--json]` renders shell-quoted placeholders (`{prompt_file}`, `{worktree}`, `{branch}`, `{id}`, `{title}`), logs prompts and output under `.taskboard/agent-runs/` (gitignored), and optionally runs scope + test verification automatically after exit. / **可选无头 Agent 启动器（`atb run`）**：保持 `atb prompt` 默认手动交接的同时，新增可选的 `atb run` 在任务独立 worktree 中无头启动本机 Agent CLI。`atb run --list-presets` 输出 Claude Code、Codex、OpenCode、Gemini CLI 与 Aider 的 `[runners.<agent>]` 预设模板；`atb run ID [--start] [--check] [--cmd TEMPLATE] [--lang zh|en] [--timeout SECONDS] [--dry-run] [--json]` 支持安全转义占位符（`{prompt_file}`、`{worktree}`、`{branch}`、`{id}`、`{title}`），自动将交接提示词与日志写入 `.taskboard/agent-runs/`（已 gitignore），并可在退出后自动运行范围与测试校验。

- **MCP Server upgrades (`atb mcp`)**: Added `atb mcp --print-config [claude|cursor|codex|antigravity|opencode|all]` to output ready-to-paste MCP client configuration snippets and exit, and expanded the stdio MCP server to **17 tools** (added read-only `atb_diff`, `atb_stats` and write tool `atb_sync` defaulting to `dry_run: true`) and **4 resources** (added `atb://stats`). / **MCP 服务升级（`atb mcp`）**：新增 `atb mcp --print-config [claude|cursor|codex|antigravity|opencode|all]` 一键输出各客户端可直接粘贴的配置片段并退出；stdio MCP 服务扩充至 **17 个工具**（新增只读工具 `atb_diff`、`atb_stats` 及默认 `dry_run: true` 的写工具 `atb_sync`）与 **4 个资源**（新增 `atb://stats`）。

- **Interactive Web Console, Kanban View, Conflicts Banner, `--open`, `--demo`, and `--workspace`**: Upgraded `atb serve` with CSRF-protected (`X-ATB-Token`) interactive task actions on loopback (create task, start worktree, run `check --test`, add progress notes, move to review, request rework, and local `done --merge`; `--read-only` disables writes and non-loopback `--host` forces `--read-only`), a 5-column Kanban Board / List switcher, search & agent/stale/ready quick filters, parallel `git merge-tree` conflict alerts, changed-file diffstat breakdown in the detail drawer, `--open` browser auto-launch, `--demo` zero-setup showcase repository, and `--workspace FILE` multi-repository switching (`GET /api/v1/conflicts`, `GET /api/v1/workspace`). / **交互式 Web 控制台、看板视图、冲突横幅与 `--open`/`--demo`/`--workspace`**：为 `atb serve` 增加本机回环 CSRF 防护（`X-ATB-Token`）交互操作（新建任务、开工建 worktree、运行 `check --test`、追加备注、提交审查、打回返工与本地 `done --merge`；`--read-only` 可关闭写接口，非本机 `--host` 强制只读），新增 5 列看板/列表切换、搜索与多维筛选、并行 `git merge-tree` 冲突告警卡、详情抽屉逐文件改动统计、`--open` 自动打开浏览器、`--demo` 零配置演示仓库与 `--workspace FILE` 多仓库切换。

- **Zero-dependency native MCP server (`atb mcp`)**: Added a pure-stdlib stdio Model Context Protocol server (`atb mcp [--repo PATH] [--read-only]`, supporting both newline-delimited and `Content-Length` JSON-RPC 2.0 framing) exposing taskboard tools and resources (`atb://status`, `atb://conflicts`, `atb://tasks/<ID>`) to Claude Code, Cursor, Antigravity, Codex, OpenCode, and other MCP hosts. / **零依赖原生 MCP 服务（`atb mcp`）**：新增纯标准库 stdio MCP 服务（同时兼容换行与 `Content-Length` JSON-RPC 2.0 帧格式，支持 `--repo` 与 `--read-only`），让 Claude Code、Cursor、Antigravity、Codex、OpenCode 等宿主原生调用任务看板工具与资源。

- **Smart `atb init` auto-detection & `--agent-rules`**: `atb init` now auto-detects the repository's default/current branch and test command (`cargo test`, `go test ./...`, `bun`/`pnpm`/`yarn`/`npm test`, `pytest`, `make test`, or `unittest`), supports `--target` / `--test` overrides, and adds `--agent-rules [FILE]` to create or idempotently update an `atb` workflow block in `AGENTS.md` / `CLAUDE.md`. / **`atb init` 智能探测与 `--agent-rules`**：自动识别仓库默认分支与多语言测试命令，支持 `--target`/`--test` 覆盖，并新增 `--agent-rules [FILE]` 幂等写入 `AGENTS.md`/`CLAUDE.md` 协作规则。

- **Cursor session adapter (`cursor`)**: Added a built-in read-only SQLite observer for Cursor's local `workspaceStorage/*/state.vscdb` (Composer/Agent & AI chat sessions, overridable via `ATB_CURSOR_HOME`), bringing built-in adapters to 6 tools. / **新增 Cursor 会话适配器（`cursor`）**：只读读取本机 Cursor `workspaceStorage/*/state.vscdb`（支持 `ATB_CURSOR_HOME` 覆盖），内置适配器扩充至 6 款工具。

### Performance / 性能

- **Instant console first paint & shared session parse cache**: `sessions.collect_sessions()` now reuses the shared per-file parse cache (flushing dirty records without pruning), `atb serve` adds an env-aware short-TTL session cache, and the Web Console hydrates `/api/v1/sessions` asynchronously without blocking initial render — cutting real-world session load from ~49s to <0.5s. / **控制台秒开与共享会话解析缓存**：`sessions.collect_sessions()` 默认复用共享按文件解析缓存（只刷盘不裁剪），`atb serve` 增加感知环境变量的短期内存缓存，前端异步加载 `/api/v1/sessions` 不再阻塞首屏渲染，真实环境会话加载由约 49 秒降至 0.5 秒以内。

- Added JSON output contracts and tests for all 23 `--json` commands (including `lint` on `start`/`dispatch`); removing a key or changing a value type now fails with the offending key path, and `docs/api.md` documents every command's keys (T074). / 为全部 23 个支持 `--json` 的命令新增输出契约与测试（含 `start`/`dispatch` 的 `lint` 字段）：删键或改类型会失败并指出键路径，`docs/api.md` 补齐每个命令的键说明（T074）。

- Flag `doing` tasks that look stuck by combining file/commit activity with the latest agent session activity (`stale_hours`, default `3`): `atb status` prefixes `⚠` with an evidence-based reason, `atb status --stale` shows only stuck tasks, and `status --json`, `export --json`, and `atb serve` add `file_activity_at`, `session_activity_at`, `stale`, and `stale_reason` (T050). / 结合文件/提交活动与最近 agent 会话活动识别疑似卡住的 `doing` 任务（可在配置中设 `stale_hours`，默认 `3` 小时）：`atb status` 在空闲时长前加 `⚠` 并附带明确证据原因，新增 `atb status --stale` 仅列出卡住任务，`status --json`、`export --json` 与 `atb serve` 同步新增 `file_activity_at`、`session_activity_at`、`stale` 与 `stale_reason` 字段（T050）。

- Add read-only `atb lint [ID ...]` (with `--json`) to catch broken task sheets before dispatch (wrong task ID, missing or out-of-scope paths, overlapping allow/deny rules, missing acceptance items or dependencies, empty allow list), and run it automatically on `atb new` unless `--no-lint` is passed (T057). / 新增只读命令 `atb lint [ID ...]`（支持 `--json`），在派单前检查任务单常见问题（任务号写错、路径缺失或越界、allow/deny 重叠、缺验收项或依赖、allow 为空），并在 `atb new` 创建后默认自动检查（传 `--no-lint` 可关闭）（T057）。

### Changed / 变更

- Redesign the `atb serve` web console with an Apple-style dark-first Bento layout, glare-free soft-light theme, 3-state theme switcher, status overview cards, stale task alerts, and a keyboard-accessible task detail drawer showing sheet body, scope paths, and session activity while preserving all T064/T065/T067 security guards (T069). / 重做 `atb serve` 网页控制台为苹果风暗色主设计 Bento 界面，新增柔和浅色与三态主题切换、按状态数量概览卡、卡住任务提醒及支持键盘与 Esc 归还焦点的任务详情抽屉（含任务单正文、允许路径与会话活动），完整保留 T064/T065/T067 安全防护（T069）。

- `atb start` and `atb dispatch` now run task-sheet lint via `lint.py` before work begins: issues print as warnings by default, `--strict` blocks with exit code 1, `--no-lint` skips the check (mutually exclusive with `--strict`), and `--json` includes a `lint` field (T070). / `atb start` 与 `atb dispatch` 开工前自动调用 `lint.py` 检查任务单：默认输出警告并继续，`--strict` 发现问题时退出码 1 并拒绝开工，`--no-lint` 跳过检查（与 `--strict` 互斥），`--json` 输出新增 `lint` 字段（T070）。

- Added Python 3.14 support in Ubuntu CI and package metadata (with `DeprecationWarning` checked as errors) while keeping Python 3.11+ compatibility unchanged (T072). / 新增 Python 3.14 的 Ubuntu CI 验证与打包元数据声明（在开启 `DeprecationWarning` 视为错误下全量通过），继续保持 Python 3.11+ 兼容不变（T072）。

### Fixed / 修复

- Validate bad CLI inputs with clear one-line errors and exit code 2 instead of hanging or raising tracebacks: invalid `--status`, empty `--agent`, non-positive or non-finite watch/serve intervals (`0`, negative, `inf`, `nan`), out-of-range serve ports, and unwritable `report`/`board` output paths (T075). / CLI 坏参数统一给出一行清晰报错和退出码 2，不再挂起或输出 Python 堆栈：覆盖非法 `--status`、空 `--agent`、非正数或非有限的 watch/serve 间隔（`0`、负数、`inf`、`nan`）、越界端口及不可写的 `report`/`board` 输出路径（T075）。

- Made clock-sensitive tests deterministic with fixed clocks and pinned fixture timestamps, and added cross-midnight coverage for usage, budgets, and checkup windows (T071). / 依赖当前时间的测试改为使用固定时钟并锁定测试文件时间戳，同时补齐用量、预算与体检窗口的跨午夜测试，消除午夜和时区导致的偶发失败（T071）。

- Fixed cross-platform path handling so POSIX and Windows paths recorded by agents are recognized on any host, fixing Gemini `projects.json` matching, session cwd/worktree matching (including drive-letter case), off-repo checks, and `file:///` drive-letter normalization (T068). / 修复跨平台路径处理，在任意系统上统一识别记录中的 POSIX 与 Windows 路径，解决 Gemini `projects.json` 匹配、会话 cwd 与 worktree 匹配（含盘符大小写）、仓库外路径判断及 `file:///` 盘符归一化问题（T068）。

- `atb done --reviewed` now accepts single-task verdict files that name the task only in a level-1 heading (with no per-task sections), while still rejecting unsplit multi-task headings and never borrowing a verdict from another task's subsection (T066). / `atb done --reviewed` 现支持任务号仅出现在一级标题、无任务分段的单任务审查结论文件，同时仍拒绝未分段的多任务标题，且不会误取其他任务子节里的结论（T066）。

- Security: `atb serve --host` is now normalized once (trimming whitespace, lowercasing, falling back empty values to `127.0.0.1` instead of `0.0.0.0`, and handling IPv6 brackets and loopback ranges) so socket binding, the Host allow-list (`[addr]:port` for IPv6), and non-loopback warnings always agree (T067). / 安全修复：`atb serve --host` 改为统一规范化一次（去首尾空白、转小写、空值回退至 `127.0.0.1` 而非全网卡、正确处理 IPv6 方括号与回环地址段），使端口绑定、Host 白名单（IPv6 统一使用 `[addr]:port`）与非本机告警三者始终一致（T067）。

### Documentation / 文档

- Extended `examples/walkthrough.sh` to exercise `atb lint` (including a deliberately broken sheet), `atb status` stale markers and `--stale`, `atb done --merge --reviewed`, `atb next`/`board`/`stats`/`sessions`/`export`, and offline `serve`/`ci`/`completion` checks in an isolated temporary directory (T073). / 扩展端到端示例脚本 `examples/walkthrough.sh`，在隔离临时目录中完整覆盖 `atb lint`（含故意写坏的任务单报错）、`atb status` 卡住标记与 `--stale`、`atb done --merge --reviewed`、`atb next`/`board`/`stats`/`sessions`/`export` 及 `serve`/`ci`/`completion` 离线检查（T073）。

- Synced English and Chinese guides and README command tables with all current CLI subcommands and options, and added a test that catches missing subcommands or options in either guide. / 将中英文使用指南与 README 命令表同步到当前全部 CLI 子命令及选项，并新增测试在任一指南遗漏子命令或选项时报错。

## [0.2.0] - YYYY-MM-DD

### Added / 新增

- **Enriched `atb review` and `atb review --json`**: `atb review` gains an “Activity and history” section (uncommitted file count, idle time, rework count, last test run, last 10 status changes, and task-specific `atb doctor` FAILs) plus a top warning when uncommitted files exist. `atb review --json` outputs a structured review (scope, test result, activity, structured per-file diffstat, conflicts, acceptance checklist, `ready`, and `blockers` with stable codes `scope_violation`, `uncommitted`, `test_not_passed`, `merge_conflict`, `doctor_fail`). / **增强 `atb review` 与新增 `atb review --json`**：`atb review` 新增“活动与历史”段（未提交文件数、空闲时长、返工次数、最近一次测试、最近 10 次状态变化及点名该任务的 `atb doctor` FAIL），worktree 有未提交改动时在顶部提示只覆盖已提交部分；`atb review --json` 输出面向工具的结构化审查（范围、测试、活动、逐文件 diffstat、冲突、验收清单、`ready` 及带固定代码的 `blockers`：`scope_violation`、`uncommitted`、`test_not_passed`、`merge_conflict`、`doctor_fail`）。

- **Review readiness in `atb status` and `board --html`**: `atb status` and `board --html` add a `READY` column for tasks in `review` (`✓`, or `✗` with the first blocker code; HTML hover lists all blockers; other statuses show “—”), and `status --json` rows include `ready` and `blockers`. `status`, `board`, and `review --json` share one readiness check; a missing branch or worktree reports `missing_branch`. / **`atb status` 与 `board --html` 新增 `READY` 列**：为 `review` 状态任务显示 `✓` 或 `✗` 加第一个 blocker 代码（HTML 悬停显示全部 blocker；非 `review` 任务显示“—”），`status --json` 每行附带 `ready` 和 `blockers`。`status`、`board` 与 `review --json` 共用同一套就绪判断，分支或 worktree 缺失时报 `missing_branch`。

- **Push workflow and unpushed-commit visibility**: `atb done --merge --push` pushes the target branch after merging (never uses `--force`; a rejected push keeps the merge and explains how to resolve it). Setting `push_after_done = true` in `.taskboard/config.toml` enables it by default, and `--no-push` overrides it. `atb status`, `board --html`, and `atb doctor` (WARN) show how many target commits are unpushed from local refs only. / **合并后推送与未推送提交数**：`atb done --merge --push` 在合并后推送目标分支（从不 `--force`；推送被拒时保留合并并给出处理提示），在 `.taskboard/config.toml` 设置 `push_after_done = true` 可设为默认，`--no-push` 可覆盖。`atb status`、`board --html` 和 `atb doctor`（WARN）仅凭本地引用显示目标分支未推送提交数。

- **Windows support and CI matrix**: CI runs on Windows, macOS, and Ubuntu (Python 3.11–3.13). All subprocess and console I/O uses UTF-8 (Chinese titles no longer fail on cp1252 consoles), `--isolate-home` also redirects `USERPROFILE`/`APPDATA`/`LOCALAPPDATA`, and recorded paths are normalized to `/`. / **支持 Windows 与跨平台 CI**：CI 覆盖 Windows、macOS、Ubuntu（Python 3.11–3.13）。所有子进程与终端输出统一 UTF-8（中文标题在 cp1252 终端不再报错），`--isolate-home` 同时重定向 `USERPROFILE`/`APPDATA`/`LOCALAPPDATA`，记录的路径统一使用 `/`。

- **Documentation refresh**: English and Chinese guides (`docs/guide.md`, `docs/guide.zh-CN.md`) and READMEs cover the full coordinator workflow (`doctor`, `log`, `gc`, `watch`, enriched `review`, `review --json`, `done --merge --push`, and the `READY` column), and document GitHub installation via `pipx install git+https://github.com/LingXi-fur/agent-taskboard`. / **文档补齐**：中英文指南（`docs/guide.md`、`docs/guide.zh-CN.md`）与 README 补全完整协调者工作流（`doctor`、`log`、`gc`、`watch`、增强后的 `review`、`review --json`、`done --merge --push` 与 `READY` 列），并说明通过 `pipx install git+https://github.com/LingXi-fur/agent-taskboard` 从 GitHub 安装。

- **Write and edit task sheets without hand-editing**: `atb new ... --body @FILE` (or `--body -` for stdin) writes the sheet body at creation. `atb edit ID` changes the body, title, agent and allow/deny globs (`--add-allow`, `--remove-allow`, `--add-deny`, `--remove-deny`, repeatable) without touching `id`, `status`, `branch` or `base`; done and dropped tasks are refused. Both accept `--copy-to DIR` to also write `DIR/ATB_TASK_<ID>.md` (the directory must exist). Bodies are normalized on write (one blank line after the header, one trailing newline), and a sheet that would not parse back is never written. / `atb new ... --body @FILE`（或 `--body -` 从 stdin 读）在创建时写入正文。`atb edit ID` 可修改正文、标题、agent 和 allow/deny（`--add-allow`、`--remove-allow`、`--add-deny`、`--remove-deny`，可重复），不改 `id`、`status`、`branch`、`base`；done 和 dropped 任务拒绝编辑。两者都支持 `--copy-to DIR`，额外写一份 `DIR/ATB_TASK_<ID>.md`（目录必须已存在）。写入时规范化正文（头部后一个空行、结尾一个换行），解析不回来的任务单一律不写。

- Add `ready` (`可审`) watch event and `atb watch --notify` / `--notify-on` desktop notifications (argv-safe `osascript` on macOS, `notify-send` with silent fallback on Linux, print-only on Windows) (T059). / 新增 `atb watch` 的 `ready`（可审）事件及 `--notify` / `--notify-on` 系统通知（macOS 通过 `osascript` 参数安全传值，Linux 使用 `notify-send` 并在缺失时静默降级，Windows 仅打印）（T059）。

- Add read-only `atb review --peer` (with explicit IDs or `--all-review`, `--spec`, `--result`, `--out`, `--lang`) to bundle multiple finished tasks into a self-contained cross-review sheet with `git merge-tree` conflict checks. (T062). / 新增只读命令 `atb review --peer`（支持指定多个任务 ID 或 `--all-review`、`--spec`、`--result`、`--out`、`--lang`），将多个待审任务打包为自带 `git merge-tree` 冲突检查与验收重点的自包含互审单（T062）。

- Added `atb done ID --reviewed FILE` to complete `doing`/`review` tasks from a peer-review verdict file (recording `reviewed = "FILE#commit"` on the task sheet) while still enforcing all merge-conflict, scope, dirty-worktree, and test blockers without `--force` (T063). / 新增 `atb done ID --reviewed FILE`，可依据互审结论文件完成 `doing`/`review` 任务（并在任务单头部记录 `reviewed = "FILE#commit"`），同时无需 `--force` 且继续严格执行合并冲突、越界改动、未提交改动与测试检查（T063）。

- Added `atb gc --foreign` to preview (and with `--apply`, clean) merged worktrees and branches that atb did not create, with `--repo`, `--target`, and `--ignore-untracked` (T047). / 新增 `atb gc --foreign`：预览（加 `--apply` 时清理）非 atb 创建、且已合并的 worktree 与分支，支持 `--repo`、`--target`、`--ignore-untracked`（T047）。

- Added `--copy` to `atb prompt`/`dispatch` to put the prompt on the clipboard instead of printing it (T049). / `atb prompt`/`dispatch` 新增 `--copy`，把提示词复制到剪贴板而不是打印（T049）。

- Added `atb report ID` to generate a fill-in report skeleton from the task sheet (`--output FILE`, `--json`) (T051). / 新增 `atb report ID`，按任务单生成待填写的报告骨架（支持 `--output FILE`、`--json`）（T051）。

- Added read-only `atb ci` that summarizes recent GitHub Actions runs and tells real failures from runner-capacity cancellations (`--repo`, `--branch`, `--limit`, `--json`) (T055). / 新增只读命令 `atb ci`，汇总最近的 GitHub Actions 运行，区分真实失败与 runner 容量不足导致的取消（支持 `--repo`、`--branch`、`--limit`、`--json`）（T055）。

- Added dynamic shell completion (`atb completion zsh|bash|fish`) with fast live task-ID lookup (`__complete-ids`) and per-subcommand status filtering; heavy submodules in `cli.py` now load lazily (T052). / 新增动态 shell 命令补全（`atb completion zsh|bash|fish`），快速实时补全任务编号（`__complete-ids`）并按子命令过滤状态；`cli.py` 的重模块改为懒加载（T052）。

- Added `atb new --like ID` (with `--add-allow`/`--add-deny`) to scaffold a task sheet from an existing sheet's settings and preamble, plus `--dry-run` preview (T054). / 新增 `atb new --like ID`（及 `--add-allow`/`--add-deny`），以已有任务单的设置和前言为样板新建，并支持 `--dry-run` 预览（T054）。

- Added read-only `atb next` (with `--agent` and `--json`) listing tasks awaiting review, in progress, and ready to dispatch, without running git on finished tasks (T056). / 新增只读 `atb next`（支持 `--agent` 与 `--json`），列出待审、在做与可派任务，不对已完成任务执行 git 查询（T056）。

- `atb done --merge` refuses tasks that are not ready, using the same check as `review --json` (scope, uncommitted changes, tests, conflicts, doctor). `--force` merges anyway and lists the ignored blockers; `require_ready_for_done = false` turns the refusal into a warning. / `atb done --merge` 拒绝合并未就绪的任务，判断与 `review --json` 完全相同（范围、未提交改动、测试、冲突、doctor）。`--force` 仍可合并并列出被忽略的 blocker；`require_ready_for_done = false` 改为只警告。

- `atb stats` summarizes each agent: done, dropped and active tasks, rework rate, median and P90 cycle time, time waiting for review, and test-failure rate; `--since`, `--agent`, `--json`, `--lang`. Tasks without history show “—”. / `atb stats` 按 agent 汇总：完成、放弃、进行中数，返工率，周期中位数和 P90，等待审查时长，测试失败率；支持 `--since`、`--agent`、`--json`、`--lang`。缺少历史的任务显示“—”。

- `atb sync ID` brings a task branch up to date with the target (rebase by default, `--merge` optional, `--dry-run` predicts conflicts). It refuses a dirty worktree, aborts and restores on conflict, never pushes, and reminds you when the branch is already on a remote. `atb status` and `atb prompt` suggest it for tasks that are behind. / `atb sync ID` 把目标分支同步进任务分支（默认 rebase，可选 `--merge`，`--dry-run` 预测冲突）。worktree 有未提交改动时拒绝；有冲突时自动撤回并恢复；从不 push；分支已在远端时会提醒。`atb status` 和 `atb prompt` 会对落后的任务给出建议。

- `atb sessions` lists the agent sessions on this machine, read-only, from Claude Code, Codex, Gemini CLI and OpenCode, and maps each to a task by working directory or branch (others are “free sessions”). Third-party adapters plug in through the `agent_taskboard.adapters` entry point. Message summaries are cut to 120 characters and `--redact` hides them; a broken store marks only its adapter as failed. `atb doctor` reports each adapter. / `atb sessions` 只读地列出本机 Claude Code、Codex、Gemini CLI 和 OpenCode 的 agent 会话，并按工作目录或分支对应到任务（对不上的算“自由会话”）。第三方 adapter 通过 `agent_taskboard.adapters` entry point 接入。消息摘要截断到 120 字，`--redact` 完全隐藏；某个存储损坏只会让对应的 adapter 标记失败。`atb doctor` 会显示每个 adapter 的状态。

- `atb serve` runs a local, read-only live console and JSON API v1 (`/api/v1/...`, documented in `docs/api.md`): task table with unfinished tasks first and done tasks collapsed, today's swimlanes by agent (falling back to the last 7 days), and agent sessions grouped by project with working directory and decoded model names. It answers only local Host headers (127.0.0.1, localhost, [::1] and an explicit `--host`), which blocks DNS rebinding; light, dark and high-contrast themes; English and Chinese. Codex sessions now keep their working directory when the first metadata line is very long, and routed CCR model names (`…-h<hex>`) are decoded in every adapter. / `atb serve` 提供本地只读的实时控制台和 JSON API v1（`/api/v1/...`，见 `docs/api.md`）：任务表把未完成的任务排在前面，已完成的折叠；今日泳道按 agent 分组（当天没有事件时显示最近 7 天）；agent 会话按项目分组，显示工作目录和解码后的模型名。只响应本机 Host（127.0.0.1、localhost、[::1] 和显式指定的 `--host`），可防 DNS rebinding；支持亮色、暗色、高对比主题和中英文。Codex 会话的首行元数据很长时也能读到工作目录；所有 adapter 都会解码 CCR 路由的模型名（`…-h<hex>`）。

- `atb note ID [TEXT|@FILE] [--by NAME] [--json]` appends a short note to a task, or lists its notes. Notes are stored in the main worktree's `.taskboard/notes/` (not tracked by git) even when written from a task worktree, appear as `note` events in `atb log`, the last three in `atb review`, and as markers in the console swimlanes (`/api/v1/events`). / `atb note ID [TEXT|@FILE] [--by NAME] [--json]` 给任务追加一条备注，不带文本时列出备注。即使在任务 worktree 里写，备注也存到主 worktree 的 `.taskboard/notes/`（不进 git）；`atb log` 里显示为 `note` 事件，`atb review` 显示最近 3 条，控制台泳道里显示为标记（`/api/v1/events`）。

- Token usage per task: every session adapter (Claude Code, Codex, Gemini CLI, OpenCode) records `input`, `output`, `cache_read`, `cache_write` and `total` when the tool stores them (missing counters stay absent, never zero; Claude Code streaming duplicates are de-duplicated by message and request id). Sessions mapped to a task are summed and shown in `atb review` (text and `--json`), as average tokens per done task in `atb stats`, and in the console task detail and `/api/v1/tasks/ID`. Token counts only, no prices; sessions are scanned over the last 7 days (`ATB_USAGE_DAYS`). / 按任务统计 token 用量：各会话 adapter（Claude Code、Codex、Gemini CLI、OpenCode）在工具有记录时读取 `input`、`output`、`cache_read`、`cache_write`、`total`（没有记录的字段不写，不填 0；Claude Code 流式写入的重复记录按消息 ID 和请求 ID 去重）。对应到同一任务的会话会累加，显示在 `atb review`（文本和 `--json`）、`atb stats` 的每个已完成任务平均 token，以及控制台任务详情和 `/api/v1/tasks/ID` 中。只统计 token，不换算金额；默认扫描最近 7 天的会话（`ATB_USAGE_DAYS`）。

- `atb prompt` now includes a short "Progress notes" section asking agents to run `atb note ID` when they start, when they are blocked, and before review. `atb serve --observe` starts in any directory (no git repository or `.taskboard/` needed) and shows only local agent sessions and their last-24-hour swimlanes; outside an atb repository `atb serve` falls back to this mode with a hint. Task endpoints return 404 in observe mode; `/api/v1/overview` reports `mode`. / `atb prompt` 新增“进度备注”一节，提醒 agent 在开工、遇到阻塞和提交评审前运行 `atb note ID`。`atb serve --observe` 可在任意目录启动（不需要 git 仓库或 `.taskboard/`），只显示本机 agent 会话及最近 24 小时的泳道；在非 atb 仓库中运行 `atb serve` 会提示并自动进入该模式。观察模式下任务相关接口返回 404，`/api/v1/overview` 返回 `mode`。

- Token budgets per agent: optional `[budgets.<agent>]` tables in `.taskboard/config.toml` with `tokens_per_day` and `tokens_per_week`. `atb stats` shows used, limit and percent with icon and text (near limit from 80%, over budget at 100%, "no data" instead of zero), the console shows a budget panel, and `/api/v1/overview` returns `budgets`. Days and weeks follow the local timezone; weeks start on Monday. `atb doctor` reports invalid entries. / 按 agent 设置 token 预算：在 `.taskboard/config.toml` 中可选配置 `[budgets.<agent>]` 的 `tokens_per_day`、`tokens_per_week`。`atb stats` 显示已用量、上限和百分比，并用图标加文字标注状态（80% 起为接近上限，100% 起为已超出；没有数据时显示“无数据”而不是 0）；控制台显示预算面板，`/api/v1/overview` 返回 `budgets`。按本地时区划分天和周，一周从周一开始；`atb doctor` 会报告无效配置。

- `atb export --json [--since DATE] [--max-days N]`: a stable, schema-versioned, read-only export of tasks (status, merge commit, rework count), their mapped agent sessions with each tool's native session id, and token usage, for other tools to consume. Documented in `docs/export.md`. / `atb export --json [--since DATE] [--max-days N]`：稳定、带 schema 版本号的只读导出，包含任务（状态、合并提交、返工次数）、对应的 agent 会话（各工具原生会话 ID）和 token 用量，供其他工具读取。字段说明见 `docs/export.md`。

- `atb export` splits long agent sessions into per-task segments. One session that works on several tasks in a row (for example an OpenCode window that never leaves the main checkout) is cut by evidence, highest priority first: a task worktree path in a tool call or message, an `atb start|check|review|sync|done|prompt|note T0xx` command, and as a fallback the task's start-to-review time window when exactly one task matches (overlapping windows stay unattributed). `tasks[].sessions[]` gains `from`, `to`, `basis` and `usage`; the same native session id may appear under several tasks, and task usage is the sum of its segments. Schema stays 1. Message text is never written to the export or cached. / `atb export` 把长会话按任务切段：一个会话连续做多个任务时（例如一直待在主仓库的 OpenCode 窗口），按证据切分，优先级依次为工具调用或消息里的任务 worktree 路径、`atb start|check|review|sync|done|prompt|note T0xx` 命令，最后兜底用任务从开始到 review 的时间段（只匹配到一个任务时才归属，时间段重叠就不归属）。`tasks[].sessions[]` 新增 `from`、`to`、`basis`、`usage`；同一个原生会话 ID 可以出现在多个任务下，任务用量为各段之和。schema 仍为 1。消息正文不会写进导出或缓存。

- Design document for the local console: `docs/design/console.md`, with a Chinese translation in `docs/design/console.zh-CN.md`. / 本地控制台设计文档：`docs/design/console.md`，中文版见 `docs/design/console.zh-CN.md`。

- Contributor files for the open-source release: `CONTRIBUTING.zh-CN.md`, GitHub issue forms (bug report, feature request, adapter request) and a pull request template. / 面向开源发布的贡献者文件：`CONTRIBUTING.zh-CN.md`，GitHub issue 表单（问题报告、功能建议、新增 agent 适配）和 PR 模板。

- Antigravity adapter: `atb sessions` and `atb export` read Antigravity conversations (`~/.gemini/antigravity/conversations/*.db`, read-only). Antigravity records no working directory, so sessions are split into tasks from file paths in tool calls (task worktrees) and from task time windows. The parse cache key also covers the `-wal` file. On this machine 79 Antigravity segments across 18 tasks (125M tokens) that were missing before are now counted. (T044) / Antigravity 适配器：`atb sessions` 和 `atb export` 只读读取 Antigravity 会话（`~/.gemini/antigravity/conversations/*.db`）。Antigravity 不记录工作目录，所以按工具调用里的文件路径（任务 worktree）和任务时间窗口把会话切到任务上。解析缓存的键也包含 `-wal` 文件。本机实测：以前缺失的 79 个 Antigravity 段（18 个任务，1.25 亿 token）现在都计入了。（T044）

### Changed / 变更

- **PyPI packaging & PEP 639 release readiness** (not yet published): `pyproject.toml` adopts PEP 639 metadata (`license = "MIT"`, `license-files = ["LICENSE"]`, no `License ::` classifier, `setuptools>=77.0`, and project URLs); `MANIFEST.in` limits sdist contents to source, README, and LICENSE; README links use absolute GitHub URLs; `docs/release.md` / `docs/release.zh-CN.md` document manual build, `twine check --strict`, tag-before-upload order, and pre-release checks; `tests/test_packaging.py` and CI (`setuptools>=77.0` + `twine check --strict`) guard the metadata. / **PyPI 打包与 PEP 639 发布准备**（暂未发布）：`pyproject.toml` 采用 PEP 639 元数据（`license = "MIT"`、`license-files = ["LICENSE"]`、移除 `License ::` 分类、`setuptools>=77.0` 及项目链接）；`MANIFEST.in` 限定 sdist 只包含源码、README 和 LICENSE；README 链接改为绝对 GitHub 地址；`docs/release.md` / `docs/release.zh-CN.md` 写明手动构建、`twine check --strict`、先打 tag 再上传顺序及发布前检查清单；`tests/test_packaging.py` 与 CI（`setuptools>=77.0` + `twine check --strict`）守住元数据与产物校验。

- Restyle `atb board --html` with an Apple-style dark-first and light palette (`#000000`/`#1C1C1E`/`#2C2C2E`, single `#0A84FF` accent, tabular numerals, borderless tinted badges, and a 3px leading stalled-row indicator). (T060). / 将 `atb board --html` 静态看板重做为苹果风深浅双色配色（深色 `#000000`/`#1C1C1E`/`#2C2C2E` 分层、单一系统蓝 `#0A84FF`、等宽数字、无描边半透明徽章与 3px 卡住行首红条）（T060）。

- The web console (`atb serve`) dark theme now uses an Apple-style neutral greyscale with a single `#0A84FF` accent, WCAG AA contrast and no card shadows (T058). / Web 控制台（`atb serve`）暗色主题改为苹果风中性灰阶，单一 `#0A84FF` 主色，满足 WCAG AA 对比度，去掉卡片阴影（T058）。

- CI runs Python 3.11–3.13 on Ubuntu and Python 3.13 on `macos-15` and Windows, with 30-minute job timeouts; superseded pull-request runs are cancelled, pushes to `main` never are. A small workflow reruns a failed run once when every non-successful job was cancelled before a runner picked it up, and never when a step failed. CONTRIBUTING.md explains how to tell infrastructure failures from real ones (T046). / CI 在 Ubuntu 上跑 Python 3.11–3.13，在 `macos-15` 和 Windows 上各跑 Python 3.13，单 job 超时 30 分钟；PR 有新提交时取消旧运行，推送到 `main` 的运行从不取消。新增一个小 workflow：只有当所有未成功的 job 都是还没分到 runner 就被取消、且没有步骤失败时，才自动重跑一次。CONTRIBUTING.md 说明了怎样区分基础设施问题和真实失败（T046）。

### Performance / 性能

- **Batched `git for-each-ref` in `status`, `board`, and `watch`**: Read every branch's tip, commit time, and ahead/behind counts in one `git for-each-ref` call instead of per-task git invocations (falls back to `rev-list` on git < 2.41). With 200 tasks (20 active): 66–74% fewer git processes, `status` ~1.0 s → 0.35 s, `watch` per poll ~0.7 s → 0.19 s (`scripts/bench_status.py` reproduces the benchmark). / **`status`、`board`、`watch` 批量加速**：改为一次 `git for-each-ref` 读取所有分支的提交、时间和领先/落后数，不再按任务多次调用 git（git < 2.41 时回退到 `rev-list`）。200 个任务（20 个活跃）时 git 进程减少 66–74%，`status` 约 1.0 秒 → 0.35 秒，`watch` 每轮约 0.7 秒 → 0.19 秒（`scripts/bench_status.py` 可复现）。

- `atb export` keeps a per-file parse cache (`$ATB_CACHE_DIR`, else `$XDG_CACHE_HOME/agent-taskboard`, else `~/.cache/agent-taskboard`; files are 0600). A file is re-read only when its size or mtime changes, each `.zst` file is decompressed once per run, and worktree paths are matched without recomputing them. On a real machine with 461 sessions, the output is identical and a warm export takes 0.9 s instead of 16.7 s. `ATB_NO_CACHE=1` or `atb export --no-cache` turns the cache off. (T043) / `atb export` 增加按文件的解析缓存（`$ATB_CACHE_DIR`，否则 `$XDG_CACHE_HOME/agent-taskboard`，再否则 `~/.cache/agent-taskboard`；文件权限 0600）。文件大小或 mtime 变了才重新读，每个 `.zst` 文件每次运行只解压一次，worktree 路径匹配不再重复计算。本机 461 个会话实测：输出完全相同，热缓存导出从 16.7 秒降到 0.9 秒。`ATB_NO_CACHE=1` 或 `atb export --no-cache` 可关闭缓存。（T043）

### Fixed / 修复

- **Avoid git optional index locks in agent worktrees**: Every git invocation now sets `GIT_OPTIONAL_LOCKS=0`, preventing `atb status`/`board`/`watch` polling from colliding with an agent's `git commit` (`Unable to create index.lock`, previously seen as flaky `test_branch_rewritten` on CI). / **避免占用 Agent worktree 的 git 可选 index 锁**：所有 git 调用统一设置 `GIT_OPTIONAL_LOCKS=0`，避免 `atb status`/`board`/`watch` 轮询导致 Agent 的 `git commit` 因 `index.lock` 失败（此前在 CI 上表现为偶发的 `test_branch_rewritten` 失败）。

- Fix token and event accounting gaps across OpenCode (`tokens_reasoning`, nested cache tokens, `session_part`), Gemini CLI (`projects.json` cwd fallback), Codex (`archived_sessions` and `token_count` fallback), and Claude Code (subagent aggregation, `<synthetic>` filtering, 2 GiB streaming scan limit), and add read-only `scripts/adapter_checkup.py`. (T061). / 修复 OpenCode（`tokens_reasoning`、嵌套缓存 token、`session_part`）、Gemini CLI（`projects.json` 工作目录回退）、Codex（`archived_sessions` 与 `token_count` 回退）与 Claude Code（subagent 汇总、过滤 `<synthetic>`、流式扫描上限提至 2 GiB）的用量与事件统计遗漏，并新增只读体检脚本 `scripts/adapter_checkup.py`（T061）。

- Security: added `atb serve --redact` so `/api/v1/sessions` (in both task and observe modes) hides session message summaries (`last_message: null`, `redacted: true`) matching `atb sessions --redact`, normalized `--host` checks with `strip().lower()` in `nonlocal_host_warning()` and `_allowed_hosts()`, and added a Host allow-list reminder when `--host` is a non-loopback hostname (T065, #91). / 安全修复：`atb serve` 新增 `--redact`，开启后 `/api/v1/sessions`（含任务模式与 `--observe` 模式）隐藏会话消息摘要（`last_message: null`、`redacted: true`）并与 `atb sessions --redact` 保持一致；`nonlocal_host_warning()` 与 `_allowed_hosts()` 对 `--host` 做 `strip().lower()` 归一化，且在 `--host` 为非回环主机名时提示需配合 Host 白名单（T065，#91）。

- Security: hardened `atb serve` and task loading to block task path traversal and symlink reads, redact filesystem paths and raw exceptions from error responses, emit full browser security headers with strict Host/Origin/Sec-Fetch-Site validation and hidden server version, and bound event day ranges, header sizes, socket timeouts, concurrent connections, and SSE streams (T064, #91). / 安全修复：加固 `atb serve` 与任务单加载，阻断任务路径穿越与符号链接读取、屏蔽报错中的本机绝对路径与异常原文，补齐浏览器安全响应头、严格校验 Host/Origin/Sec-Fetch-Site 并隐藏服务端版本，同时限制 `events?days=` 范围、请求头总大小、连接读超时、并发连接与 SSE 流上限（T064，#91）。

- `atb __complete-ids` always writes LF line endings, so Git Bash completion on Windows no longer appends `\r` to task IDs; the completion tests write CRLF fixtures as bytes so Windows text mode does not double the `\r` (T052 follow-up). / `atb __complete-ids` 始终输出 LF 换行，Windows 上 Git Bash 补全不再把 `\r` 带进任务编号；补全测试改为按字节写 CRLF 样例，避免 Windows 文本模式把 `\r` 写成两个（T052 后续）。

- Codex usage no longer counts cache reads twice. Codex's `input_tokens` already include `cached_input_tokens`, but `total` was the sum of every component; it is now Codex's native `total_tokens` (or `input + output` without it) for session, per-turn and segment usage. On one machine's 248 Codex sessions the total dropped from 8.32B to 4.27B. `input` and `cache_read` keep their values. (T042) / Codex 用量不再重复计缓存读：Codex 的 `input_tokens` 本身已含 `cached_input_tokens`，原来 `total` 却把各分量直接相加；现在会话、逐轮和分段用量的 `total` 都取 Codex 原生的 `total_tokens`（没有时取 `input + output`）。本机 248 个 Codex 会话的 total 从 83.2 亿降到 42.7 亿。`input` 和 `cache_read` 的取值不变。（T042）

- `atb serve` no longer hangs on machines without working DNS (seen on GitHub's macOS runners): the server binds without the reverse-DNS lookup `HTTPServer` performs, so requests are served as soon as it starts. Setting `ATB_TEST_FAULTHANDLER=1` makes `atb serve` dump all thread stacks to stderr after 10 seconds, for diagnosing future hangs. / `atb serve` 在 DNS 不可用的机器上（GitHub 的 macOS 运行器）不再卡住：绑定端口时跳过 `HTTPServer` 自带的反向 DNS 查询，启动后立刻能处理请求。设置 `ATB_TEST_FAULTHANDLER=1` 时，`atb serve` 会在 10 秒后把所有线程的调用栈打到 stderr，方便以后排查卡死。

- `done --merge`, `review`, `status` and `board` only treat conflicts with the target branch as blockers. Overlap with another active task is now a warning (`warnings` in `review --json`), so two tasks that touch the same file no longer block each other. / `done --merge`、`review`、`status` 和 `board` 只把与目标分支的冲突当作阻止合并的问题；与其他活跃任务改动重叠改为提示（`review --json` 中的 `warnings`），两个改了同一文件的任务不再互相卡住。

- Console: the 7-day swimlane fallback shows its title and date range instead of a raw key, today's time scale shows the first and last event, narrow segments show only an icon with details on hover, and free sessions no longer repeat a label on every row. / 控制台：7 天泳道回退时显示标题和日期范围，不再显示原始键名；今日时间轴显示第一个和最后一个事件的时间；过窄的事件条只显示图标，详情在悬停提示里；自由会话不再每行重复同一个标签。

- Scope checks (`check`, `review`, `done --merge`, `board`) now diff the task branch from its merge-base with the target instead of the base recorded at `start`, so target commits absorbed by `atb sync` or a fast-forward are no longer reported as outside the allowed scope. Ahead/behind in `check` is now relative to the target. Falls back to the recorded base when the target branch does not exist. / 范围检查（`check`、`review`、`done --merge`、`board`）改为从任务分支与目标分支的 merge-base 开始比较，不再用 `start` 时记录的 base；分支通过 `atb sync` 或快进吸收的目标分支提交不再被误报为越界。`check` 的领先/落后数改为相对目标分支计算。目标分支不存在时退回记录的 base。

- Antigravity sessions (no working directory) whose evidence names an existing path outside this repository and its task worktrees no longer fall back to time-window attribution, so work on other projects is not charged to an atb task; `atb export --json` reports what was skipped under the new `excluded.off_repo_time_window` field (T045). / 没有工作目录的 Antigravity 会话，证据里出现本仓库及其任务 worktree 之外的真实路径时，不再按时间窗口归属，其他项目的工作不会被算到 atb 任务上；`atb export --json` 新增 `excluded.off_repo_time_window` 字段报告被跳过的部分（T045）。

- allow/deny patterns ending in `/` (such as `docs/` or `.github/workflows/`) now match every file below that directory, so tasks that wrote them are no longer flagged as out of scope; patterns without the slash behave as before. / allow/deny 里以 `/` 结尾的模式（如 `docs/`、`.github/workflows/`）现在匹配该目录下所有文件，这样写的任务不再被误判越界；不带斜杠的模式行为不变。

- The off-repo check behind `atb export` time windows ignores Antigravity's own data directory and system temporary directories, so a session that only touched the repository plus those paths keeps its time-window attribution; a shallow `ATB_ANTIGRAVITY_DIR` such as `~/conversations` never widens that to the whole home directory. / `atb export` 时间窗口所依赖的“仓库外证据”判断会忽略 Antigravity 自己的数据目录和系统临时目录，只碰过仓库和这些目录的会话仍按时间窗口归属；`ATB_ANTIGRAVITY_DIR` 设成 `~/conversations` 这类浅路径时，不会把整个主目录都当成可忽略。

## [0.1.3] - 2026-11-18

### Added / 新增

- **`atb doctor [--json]`** — one-shot read-only health check: git version (≥ 2.38 for `merge-tree --write-tree`), config and target branch, worktree root writability, every task sheet (parse, id/filename, depends), active tasks' branch and worktree, leftovers of `done`/`dropped` tasks (suggests `atb gc`) and orphan worktrees; exits 1 on any FAIL. / 新增 `atb doctor`：一次性只读体检（git 版本、配置与目标分支、worktree 根目录可写、任务单解析/编号/依赖、活跃任务的分支和 worktree、收尾残留、孤儿 worktree），有 FAIL 时退出 1。
- **`atb log ID [--json] [--verbose]`** — one task's history in time order: status changes from the sheet's git history, rework notes, test runs (output only with `--verbose`, last 5 lines) and the merge into the target branch, found even after the task branch was deleted. / 新增 `atb log`：按时间列出单个任务的状态变化、返工、测试运行（`--verbose` 才显示最后 5 行输出）和合并记录，分支删除后也能找到合并。
- `atb board --html FILE --lang zh|en` (default `zh`): every label of the board follows the language, and `<html lang>` matches. / `atb board --html` 新增 `--lang zh|en`（默认中文），看板全部文案和 `<html lang>` 跟随语言。

- `atb watch --stall MINUTES` — alert when a `doing`/`rework` task has been idle for at least MINUTES; tasks already stalled at start are reported immediately, each task at most once per run, and the message shows the actual idle time (`T009 已 10h 无活动（阈值 30 分钟，未提交 46 个文件）`). / `atb watch --stall MINUTES`：`doing`/`rework` 任务空闲达到阈值时告警；启动时已卡住立即报，每个任务每次运行只报一次，提示里显示实际空闲时长。
- `atb watch --activity` — alert when a task's uncommitted file count changes (an agent just started editing). / `atb watch --activity`：任务未提交文件数变化时告警（代表 Agent 开工了）。
- `atb watch --json` emits structured `changes` (`id`/`kind`/`from`/`to`/`text`). Recommended coordinator usage: `atb watch --stall 30 --activity --timeout 3600`. / `atb watch --json` 输出结构化 `changes`；协调者推荐用法 `atb watch --stall 30 --activity --timeout 3600`。
- `atb board --html FILE --stall MINUTES` (default 120): the board gains `Dirty` and `Idle` columns, marks `doing`/`rework` tasks idle at least MINUTES with a visible “可能卡住” tag (not colour alone), and shows the generation time, threshold and stalled count at the top. / `atb board --html` 新增 `Dirty`、`Idle` 两列；`--stall`（默认 120 分钟）把空闲超阈值的 `doing`/`rework` 任务标为“可能卡住”（文字标记，不只靠颜色），页面顶部显示生成时间、阈值和卡住数量。

### Fixed / 修复

- Unreadable task sheets (invalid UTF-8, permission or I/O errors) no longer crash `atb`: single-task commands report the file and reason, listing commands skip the sheet, `atb watch` treats it as a parse failure, `atb doctor` reports it as FAIL, and `atb log` tolerates invalid bytes in a runs file. / 无法读取的任务单（非 UTF-8、权限或 IO 错误）不再让 `atb` 崩溃：单任务命令报出文件和原因，列表类命令跳过，`atb watch` 视为解析失败，`atb doctor` 判为 FAIL，`atb log` 能容忍测试记录里的坏字节。
- `atb watch` no longer crashes or misreports when a task sheet is mid-write (it keeps the last known state, retries, and reports only after 3 consecutive parse failures; a sheet that recovers is not re-reported as a new task), when a branch is deleted (`分支已删除`), or when a branch is rewritten (`分支被改写`). / `atb watch` 在任务单写到一半时保留上次状态并重试，连续 3 次解析失败才报告，恢复后不会误报"新增任务"；分支被删除、被改写时分别如实报告。
- `IDLE` in `atb status` and `atb watch --stall` also counts the worktree's creation, so a task that was just started is not reported idle since its (possibly hours-old) base commit. / `atb status` 的 `IDLE` 和 `atb watch --stall` 把 worktree 创建时间也算作活动，刚开工的任务不会因为基线提交很旧而被判为空闲。
- `atb gc --apply` now reports what actually happened: each task line says `removed worktree and branch`, `removed worktree; branch kept` or `FAILED`, followed by a `removed N, skipped N, failed N` summary; `--json` adds a per-candidate `result` and a `summary` object. Previously the applied run still printed the dry-run wording `ready to remove`. / `atb gc --apply` 现在输出实际结果：每行写明已删除 worktree 和分支、只删 worktree 保留分支或失败，末尾汇总删除/跳过/失败数；`--json` 新增每项的 `result` 和 `summary`。此前执行后仍显示预览用语 `ready to remove`。

## [0.1.2] - 2026-11-16

### Added / 新增

- `atb status` now shows **`DIRTY`** (uncommitted files in the worktree) and **`IDLE`** (time since the latest branch commit or uncommitted-file mtime, e.g. `3m`/`2h`/`1d`); `--json` gains `dirty` and `idle_seconds`. / `atb status` 新增 **`DIRTY`**（worktree 未提交文件数）与 **`IDLE`**（距最近分支提交或未提交文件 mtime 的时长，如 `3m`/`2h`/`1d`）两列；`--json` 新增 `dirty`、`idle_seconds`。
- **`atb watch [--interval S] [--timeout S] [--json]`** — block until a task status changes, a branch gains commits, or a new task sheet appears, then print a one-line-per-change summary and exit (exit 3 on timeout). / 新增 `atb watch`：阻塞等待任务状态变化、分支新提交或新增任务单，逐行打印变化摘要后退出（超时退出码 3）。
- **`atb gc [ID...] [--apply] [--include-unmerged] [--json]`** — list leftover worktrees and branches of `done`/`dropped` tasks and, with `--apply`, remove them. Dry-run by default; dirty worktrees and unmerged branches are skipped, branches are deleted only with `git branch -d`, and `--include-unmerged` removes the clean worktree but always keeps the branch. / 新增 `atb gc`：列出 `done`/`dropped` 任务残留的 worktree 和分支，加 `--apply` 才删除；默认只预览，有改动的 worktree 和未合并分支跳过，分支只用 `git branch -d` 删除，`--include-unmerged` 只删干净的 worktree、始终保留分支。

### Fixed / 修复

- `atb dispatch`: `todo` tasks now tell the agent to run `start` first and then `prompt`; `doing` still only asks for `prompt`. / `atb dispatch`：`todo` 任务的转发句改为"先 `start` 再 `prompt`"，`doing` 仍只提示 `prompt`。

## [0.1.1] - 2026-11-15

### Added / 新增

- **`atb dispatch [--json] [--lang zh|en]`** — print a per-project forwarding checklist (project → `window` or `agent` → task) listing only `todo`/`doing`/`rework` tasks, each with the exact message to send. / 输出转发清单（项目 → `window` 或 `agent` → 任务），只列 `todo`/`doing`/`rework` 任务，并给出"发这句话"。
- **`atb check --test --isolate-home`** — run tests with a throwaway `HOME` (plus `XDG_CACHE_HOME`/`XDG_DATA_HOME`/`XDG_CONFIG_HOME`); files written under it are listed and fail the check. Can be made the default with `isolate_home = true` in `config.toml`. / 用一次性 `HOME`（及 `XDG_*`）运行测试，写入其中的文件会被列出并判为失败；可在 `config.toml` 用 `isolate_home = true` 设为默认。

### Changed / 变更

- `atb review` now accepts `rework` (and `doing`) and moves the task to `review`, so a reworked task no longer needs a `start` round-trip. / `atb review` 现在接受 `rework`（和 `doing`）并改为 `review`，返工任务不再需要先 `start`。
- `atb prompt` appends a fixed "append commits, then run `atb check ID --test` and report" hint to the rework block. / 返工交接文本末尾追加固定提示：在原分支追加提交，完成后运行 `atb check ID --test` 并回报。
- `atb done` now suggests `atb review ID` when the task is still `doing` or `rework`. / 任务仍为 `doing`/`rework` 时，`atb done` 会提示先运行 `atb review ID`。
- Task sheets accept an optional `window = "..."` header used by `dispatch`; old sheets without it still parse unchanged. / 任务单支持可选 `window` 字段供 `dispatch` 分组，旧任务单照常解析。

## [0.1.0] - 2026-11-14

### Added / 新增

- **`atb init`** — initialize `.taskboard/` and a default `config.toml`, and check the git version. / 初始化 `.taskboard/` 与默认 `config.toml`，并检查 git 版本。
- **`atb new "title" --agent X [--allow G] [--deny G] [--depends ID]`** — create a task sheet from the template. / 按模板生成任务单。
- **`atb list [--status S]` / `atb show ID`** — list task sheets or inspect one. / 列出任务单或查看单个任务单。
- **`atb start ID [--base REV] [--force]`** — validate dependencies, create a git worktree, and record `base`/`branch`. / 校验依赖、创建独立 worktree，并写回 `base`/`branch`。
- **`atb prompt ID [--lang zh|en]`** — print the full agent handoff prompt (rework notes first). / 输出完整交接文本（返工内容置顶）。
- **`atb check ID [--test] [--strict] [--json]`** — scope-check committed and uncommitted changes; optionally run tests in the worktree. / 校验已提交与未提交改动的范围，可选在 worktree 中运行测试。
- **`atb status [--json]`** — show the task board. / 展示任务看板。
- **`atb conflicts [--json]`** — detect overlapping files, real `merge-tree` conflicts and baseline drift across active tasks. / 检测活跃任务的文件重叠、`merge-tree` 真实冲突与基线漂移。
- **`atb review ID [--out FILE] [--lang zh|en]`** — generate a Markdown review sheet (Chinese/English). / 生成 Markdown 审查表（中/英）。
- **`atb rework ID --note TEXT`** — send a task back to `rework` and append dated notes (supports `@file`). / 将任务打回 `rework` 并追加带时间戳的意见（支持 `@file`）。
- **`atb done ID [--merge] [--clean] [--force]`** — verify checks, merge with `--no-ff`, and optionally remove the worktree and branch. / 校验检查后以 `--no-ff` 合并，可选清理 worktree 与分支。
- **`atb board --html FILE`** — export a standalone, dark-first static HTML board. / 导出单文件、暗色优先的静态 HTML 看板。
- **`atb --version`** — print the installed version. / 打印当前版本号。

### Notes / 说明

- Zero third-party Python dependencies; requires Python 3.11+ and Git 2.38+. / 零第三方 Python 依赖；需要 Python 3.11+ 与 Git 2.38+。
- `atb` never pushes, never auto-merges, and never force-deletes branches. / `atb` 从不 push、从不自动合并、也不强制删除分支。

[Unreleased]: https://github.com/LingXi-fur/agent-taskboard/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/LingXi-fur/agent-taskboard/compare/v0.1.3...v0.2.0
[0.1.3]: https://github.com/LingXi-fur/agent-taskboard/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/LingXi-fur/agent-taskboard/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/LingXi-fur/agent-taskboard/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/LingXi-fur/agent-taskboard/releases/tag/v0.1.0
