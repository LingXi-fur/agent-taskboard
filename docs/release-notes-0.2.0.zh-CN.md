# agent-taskboard 0.2.0 发布说明

> 草稿。本版本尚未打 tag、尚未发布；版本号已在 `pyproject.toml` 准备好，
> `CHANGELOG.md` 的日期仍是 `YYYY-MM-DD` 占位，由维护者决定何时打 tag 并上传。

## 重点变化

1. **更安全地收尾和审查任务。** `atb done --merge` 会拒绝未就绪的任务
   （范围、未提交改动、测试、目标分支冲突、doctor 检查），与
   `atb review --json` 使用同一套就绪判断。`atb done --reviewed FILE`
   允许凭互审结论文件完成 `doing`/`review` 任务，不再需要 `--force`。
   `atb sync`、`atb stats`、`atb next`、`atb report`、`atb new --like`、
   `atb gc --foreign` 和 shell 动态补全让日常协调流程更短。
2. **本地实时控制台。** `atb serve` 提供只读的回环控制台和 JSON API v1，
   包含任务表、泳道、会话/项目视图、备注、预算和亮色/暗色/高对比主题；
   在任意没有仓库的目录可用 `--observe` 启动。
3. **会话、Antigravity 与按任务统计 token。** `atb sessions` 只读读取
   Claude Code、Codex、Gemini CLI、OpenCode 和 Antigravity，并映射到任务。
   `atb export --json` 按证据切分长会话、给出分段用量，并使用按文件的
   解析缓存。
4. **可靠性与安全。** CI 覆盖 Linux、macOS、Windows（Python 3.11–3.13）；
   修复了 macOS 上反向 DNS 导致的卡死；git 轮询不再占用可选的 index 锁；
   `atb serve` 增加了严格 Host/Origin 校验、脱敏、路径穿越防护和有界事件流。
5. **文档与打包准备。** 中英文指南、README、API/导出手册、控制台设计说明、
   贡献者文件以及 PEP 639 打包元数据已补齐。

## 升级注意事项

- **需要 Python 3.11 或更高版本**（`requires-python = ">=3.11"`）。
- **`atb export --json` 仍是 schema 1**，只新增字段，已有字段含义不变；
  读取方可忽略会话新增的 `from`/`to`/`basis`/`usage` 和顶层
  `excluded.off_repo_time_window`。详见[导出契约](export.zh-CN.md)（英文版见
  [export.md](export.md)）。
- **配置新增**：`.taskboard/config.toml` 中的 `require_ready_for_done` 与
  `push_after_done`；通过 `atb done --merge --push` 推送仍绝不使用强制。
- **缓存与环境变量**：`ATB_NO_CACHE=1`（或 `export --no-cache`）可关闭导出
  解析缓存，`ATB_USAGE_DAYS` 控制按任务 token 的会话扫描窗口，Antigravity
  缓存键包含 `-wal` 文件。
- **本地控制台/API**：`atb serve` 默认仅绑定 `127.0.0.1` 并按回环地址及
  `--host` 值校验 `Host`/`Origin`；绑定非回环 `--host` 时会打印警告，且要求
  客户端发送匹配的 `Host` 请求头。详见 [API 参考](api.md) 与
  [指南](guide.zh-CN.md)。
- 0.2.0 目前没有 PyPI 包或 GitHub Release；维护者准备发布时请按
  [发布清单](release.zh-CN.md) 操作。
