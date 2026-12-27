# agent-taskboard 0.2.0 发布说明

> 草稿。本版本尚未打 tag、尚未发布；版本号已在 `pyproject.toml` 准备好，
> `CHANGELOG.md` 的日期仍是 `YYYY-MM-DD` 占位，由维护者决定何时打 tag 并上传。

## 重点变化

### 合并前发现重叠改动

在 Git 仓库中直接运行 `atb scan --lines`，无需初始化看板。
工作树雷达会比对各工作树改动的行区间，区分尚未提交的重叠改动与 Git 已确认的冲突。
用 `--html FILE` 保存报告，用 `--json` 接入自动化流程，或用 `--watch` 持续跟踪变化。

选中一条扫描结果，运行 `atb scan --file PATH --handoff ID` 重新核验并生成私密交接草稿。
系统不会自动发送消息。执行 `atb init` 后，可用 `atb adopt PATH --agent AGENT --dry-run`
预览现有工作树的接管方案。去掉 `--dry-run` 即可登记任务并保留本地改动。

### Apple 液态玻璃 Web 控制台（Apple Liquid Glass Web Console）

`atb serve` 默认在回环地址（`127.0.0.1:8766`）开启交互模式。
可在看板和列表之间切换，查看标有任务范围的行内差异，通过有向无环图（DAG）追踪依赖。
还可导入 GitHub Issue、复制站会摘要、在弹窗中预览 PR 描述，以及归档和恢复任务。
在任务详情抽屉中，可以预演、启动和取消本地 `[runners.<agent>]` 配置的运行器。

按 `r` 打开**工作树雷达与交接工作台（Worktree Radar & Handoff Studio）**，
查看重叠行（`GET /api/v1/scan`），重新核验中英文交接简报（`GET /api/v1/handoff`），
或预览并接管尚未纳入看板的工作树（`POST /api/v1/adopt`）。

按 `d` 打开**健康检查与 MCP 配置工作台（Health & MCP Setup Studio）**，
查看仓库诊断与 8 个会话适配器的状态（`GET /api/v1/doctor`），一键复制可移植的
客户端配置（`GET /api/v1/mcp-config`）。两个接口均为只读。
`doctor` 接口现在只需一次扫描即可检查配置和任务单。

内置 gzip 将控制台首次加载的传输量从约 515 KB 降至约 108 KB，减少约 79%。
刷新时，未变更的静态资源通过 `ETag` 校验后返回 `304 Not Modified`。
液态玻璃的背景光斑和状态指示点在空闲时不触发 GPU 重绘（0 fps）。

实时事件流让多个标签页保持同步。`--low-resource` 暂停自动读取会话和统计数据，
任务、备注与 Git 冲突仍会实时更新。用 `--read-only` 禁用写操作，或用 `--observe`
仅观察会话，后者在仓库外也能使用。绑定非回环地址时会禁用写操作。

### 原生 MCP 与会话适配器

`atb mcp` 通过标准输入输出（stdio）启动零依赖服务。已初始化的看板提供
**24 个原生 MCP 工具**（15 个只读、9 个写入）。仅扫描模式也能使用 `atb_scan`
和 `atb_handoff`。用 `atb_edit` 编辑任务，`atb_archive_list` 预览归档候选项，
`atb_archive_apply` 归档或恢复任务（`restore_id`）。通过 `atb_new` 的 `from_issue`
参数导入 Issue。

双语提示词 `atb_review_file` 支持用中文或英文复核文件。
用 `atb mcp-config --format v2` 生成 OpenCode 2 配置（默认格式），
OpenCode 1 请用 `atb mcp-config --format v1`。
`atb sessions` 通过包括 Antigravity 在内的 8 个只读会话适配器，将本地活动关联到任务。

### 配置客户端与初始化项目

`atb mcp --install claude --scan-only` 可预览项目配置，`atb mcp --uninstall claude` 可预览移除。加上 `--apply` 才会写入变更并备份已有文件。也支持 Cursor、Codex、Antigravity 和 OpenCode v1/v2。用 `--scope` 或 `--target` 指定位置，`--json` 查看计划。

`atb init` 新增 uv + pytest、Vitest、Jest、Gradle、Maven、.NET、RSpec、Elixir 和 PHPUnit 检测。轮询会比较已读取的 Git 松散引用内容，即使 Windows 上两次写入时间戳相同，也能识别引用变化。

### 减少启动和空闲开销

CLI 按需加载运行器。`atb mcp --scan-only` 列出工具、资源和提示词时无需加载扫描或交接模块。
在 `atb top` 中，雷达和站会模块首次打开时才加载。看板会检查 `.taskboard/runs/` 中的测试记录和 `.taskboard/agent-runs/` 中的运行日志。两次完整刷新之间，元数据检查完整且没有变化时会跳过 Git 调用。
画面和终端尺寸都不变时不重绘。按 `p` 暂停或恢复自动检查，暂停期间按 `R` 或 `Space`
可刷新一次看板及当前浮层，随后仍保持暂停。

`atb watch` 与终端看板共享元数据指纹。两次完整扫描之间，空闲且元数据未变的轮询不会启动 Git 进程。可审确认和任务单解析重试仍按时执行。加上 `--activity` 可逐轮检查未提交改动。

`atb doctor --perf` 会测量运行时依赖、控制台传输体积、启动导入数、空闲轮询指纹可用性，以及系统支持时的峰值 RSS。加上 `--json` 可读取 `runtime_budget`。默认体检和 Web API 均跳过这项检查。

### GitHub Actions PR 检查

[只读 PR 检查模板](../examples/github-action-atb-ci.yml) 使用 `atb lint --format github` 和
`atb check --all --format github`，直接在任务单和越界文件上标注问题。
两条命令都可用 `--format sarif` 输出 SARIF 2.1.0 报告。检查失败时仍会先报告问题，再返回非零退出码。
默认输出仍为文本，原有的 `--json` 继续可用。

### 终端日常操作

- 在 `atb top` 只读终端界面（TUI）查看任务详情与站会摘要。
  按 `r` 打开**工作树雷达（Worktree Radar）**浮层，实时查看冲突、重叠行和可接管的工作树。
  用 `atb new --from-issue` 导入 Issue，`atb next` 筛选下一步任务，`atb sync` 同步任务分支。
- 用 `atb run ID --status`、`--tail` 或 `--cancel` 查看运行进度、读取最近输出或停止运行器。
- 用 `atb stats` 查看吞吐量，`atb standup` 汇总进展，`atb pr` 根据任务证据起草 PR 描述。
- `atb done --merge` 与 `atb review --json` 使用相同的就绪检查。
  用 `atb archive` 预览可归档任务，加 `--apply` 执行归档，再用 `atb archive --restore ID` 恢复任务单。

## 安全与并发

- HTTP 和 MCP 均禁止客户端任意指定命令或覆盖测试命令，严格校验布尔值和消息帧格式。
  导入 Issue 时，所有错误信息都会对 `gh` 的原始标准错误输出做脱敏处理。
- 控制台执行严格的内容安全策略（CSP，`script-src 'self'`），校验 `Host` 和 `Origin`，
  写请求必须携带 CSRF 令牌。
- 测试通过记录必须对应当前 `head_sha`，且测试时工作树必须干净。
  服务端一次读取任务单，用同一份字节计算 SHA-256 版本标识，以便拒绝基于旧版本的写入。
- 取消运行器前会先核验进程身份，再终止 POSIX 上的进程组或 Windows 上的进程树。

## 升级注意事项

- **`atb` 绝不自动推送。** `.taskboard/config.toml` 中的 `push_after_done` 已弃用且会被忽略。
  只有执行 `atb done --merge` 时显式加上 `--push` 才会推送。
- 核心功能仅需 Python 3.11+ 标准库和 `git`，无第三方 Python 运行时依赖（`dependencies = []`）。
  导入 GitHub Issue 还需已登录的 `gh`。
- `atb export --json` 仍使用 [schema 1](export.zh-CN.md)。会话分段新增
  `from`、`to`、`basis`、`usage` 字段。读取方可忽略这些字段及
  `excluded.off_repo_time_window`。用 `ATB_NO_CACHE=1` 或 `--no-cache` 关闭解析缓存，
  用 `ATB_USAGE_DAYS` 限制用量扫描的时间范围。

CI 在 Linux 上覆盖 Python 3.11–3.14，在 macOS 和 Windows 上覆盖 Python 3.13。
此外还运行 `board-cost` 性能基准测试，并通过 Playwright 在 Chromium 和 Firefox
中验证控制台的严格 CSP。

详见[协作指南](guide.zh-CN.md)、[API 参考](api.md)和[发布清单](release.zh-CN.md)。
