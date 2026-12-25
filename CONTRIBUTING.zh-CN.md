# 参与开发 `agent-taskboard`（`atb`）

[English](CONTRIBUTING.md)

感谢你改进 `atb`。请保持工具小巧、本地优先、默认安全，运行时无需第三方 Python 依赖。

## 快速开始

需要 **Python 3.11+** 和 **Git 2.38+**。

```bash
git clone https://github.com/LingXi-fur/agent-taskboard.git
cd agent-taskboard
pip install -e .
```

也可跳过安装，直接从源码运行。

```bash
PYTHONPATH=src python3 -m agent_taskboard --version
```

控制台演示与端到端脚本都使用临时仓库，不会改动当前检出。

```bash
atb serve --demo --open
bash examples/walkthrough.sh
```

## 运行测试

提交 PR 前，请在两个时区分别运行完整的 `unittest` 测试。

```bash
TZ=UTC PYTHONPATH=src python3 -m unittest discover -s tests
TZ=Asia/Shanghai PYTHONPATH=src python3 -m unittest discover -s tests
```

以下命令可单独检查文档、发布、界面、安全和打包规则。

```bash
PYTHONPATH=src python3 -m unittest \
  tests/test_recipes_doc.py \
  tests/test_release.py \
  tests/test_docs_commands.py \
  tests/test_web_theme.py \
  tests/test_web_locales.py \
  tests/test_serve_security.py \
  tests/test_packaging.py
```

## 架构概览（`src/agent_taskboard/`）

| 领域 | 模块 | 职责 |
|---|---|---|
| **命令行与任务单** | `cli.py`, `adopt.py`, `storage.py`, `sheet.py`, `config.py`, `paths.py`, `errors.py`, `prompts.py`, `notes.py`, `history.py`, `lint.py`, `next_cmd.py`, `completion.py`, `clipboard.py` | 分发子命令、接管工作树、读写 TOML 和 Markdown 任务单、配置默认值、交接提示词、备注、预检及命令补全。 |
| **Git 与验证** | `gitops.py`, `scan.py`, `scope.py`, `checks.py`, `diffview.py`, `review_verdict.py`, `peer_review.py`, `report.py`, `stale.py`, `watch.py`, `gc.py`, `doctor.py`, `ci.py`, `issues.py` | 统一调用 Git、扫描工作树、匹配 `allow` / `deny`、用 `git merge-tree` 检查冲突、生成差异、校验合并条件、监测停滞及清理。 |
| **控制台与 API** | `serve.py`, `demo.py`, `workspace.py`, `render.py`, `web/` (`index.html`, `app.js`, `style.css`, `locales/*.json`) | 用标准库 `ThreadingHTTPServer` 提供 JSON API v1、SSE `/api/v1/stream`、受 CSRF 保护的本地操作、多仓库切换、临时演示、静态 HTML 导出和离线界面。 |
| **MCP 与运行器** | `mcp_server.py`, `runner.py` | 通过标准输入输出提供 JSON-RPC 2.0 MCP 服务（`atb mcp`），按需启动 `[runners.<agent>]`（`atb run`）。 |
| **会话适配器与分析** | `adapters/` (`base.py`, `antigravity.py`, `claude_code.py`, `cline.py`, `codex.py`, `cursor.py`, `gemini_cli.py`, `opencode.py`, `windsurf.py`), `sessions.py`, `cache.py`, `usage.py`, `budgets.py`, `stats.py`, `export.py` | 8 个内置只读会话适配器、插件发现、逐文件缓存、用量与预算、统计及 JSON 导出。 |

## 仓库约定

1. **运行时零第三方依赖**。核心逻辑只使用 Python 3.11+ 标准库与 Git，在本地执行，不调用模型 API。可选的 GitHub 只读操作通过 `gh` 完成，`ci.py` 查询工作流，`issues.py` 预览及导入 Issue。
2. **只读命令不改工作树**。统一经 `gitops.py` 调用 Git，设置 `GIT_OPTIONAL_LOCKS=0`，减少 `status`、`conflicts`、`watch`、`serve` 轮询与助手争用 `index.lock` 的风险。
3. **不自动推送，不执行破坏性 Git 操作**。禁用 `git push --force` 与 `git reset --hard`。`atb done --merge` 在本地以 `--no-ff` 合并，只有显式指定 `--push` 才推送。旧配置 `push_after_done` 已弃用并被忽略。`atb serve` 不推送。
4. **控制台安全**。默认监听 `127.0.0.1`，检查 `Host`、`Origin` 和 `Sec-Fetch-Site`。POST 需携带本次启动生成的 `X-ATB-Token`，绑定非回环地址强制 `--read-only`。HTTP 和 MCP 创建、编辑任务都拒绝自定义 `test` 命令。详见[安全策略](SECURITY.md)。
5. **离线界面**。`src/agent_taskboard/web/` 中不引入外部 URL、CSS 渐变或等宽字体声明。保持 `locales/en.json` 与 `locales/zh.json` 同步，见 `test_web_theme.py` 和 `test_web_locales.py`。
6. **双语文档一致**。`docs/guide.md` 与 `docs/guide.zh-CN.md` 必须覆盖所有子命令及 `--long-option`（`test_docs_commands.py`）。两份 README 不使用相对链接。用 `test_recipes_doc.py` 核对两份菜谱的命令行示例和全部 23 个 MCP 工具。
7. **使用本项目管理开发任务**。可查阅 `.taskboard/tasks/` 中的任务单，了解实际使用的范围规则和验收清单。

## 发布第三方会话适配器

独立 Python 包可通过 `agent_taskboard.adapters` 入口点注册适配器，无需改动主项目。

### 1. 实现 `Adapter` 协议

```python
from __future__ import annotations

from datetime import datetime
from typing import Iterator

from agent_taskboard.adapters.base import AdapterError, Session, classify_state


class MyAgentAdapter:
    name = "my-agent"

    def available(self) -> bool:
        """Return True if this tool's local session store exists."""
        ...

    def sessions(self, since: datetime) -> Iterator[Session]:
        """Yield read-only Session objects active on or after `since` (UTC)."""
        try:
            ...
        except OSError as exc:
            raise AdapterError(f"cannot read my-agent store: {exc}") from exc
```

- **只读**。不要写入或锁住第三方存储。打开 SQLite 时用 `file:...?mode=ro` 和 `uri=True`。
- **隔离错误**。遇到不可读或格式异常的数据时抛出 `AdapterError`，让其他适配器继续运行。
- **统一时间和状态**。返回带时区的 UTC 时间，使用 `agent_taskboard.adapters.base` 中的 `classify_state(...)`、`usage_bucket()`、`add_usage()` 和 `finish_usage()`。只记录实际用量，缺失的数字和价格保留为空。

### 2. 在 `pyproject.toml` 注册入口点

```toml
[project.entry-points."agent_taskboard.adapters"]
my-agent = "my_atb_adapter.plugin:MyAgentAdapter"
```

安装到与 `atb` 相同的 Python 环境后，`load_adapters()` 会自动发现插件。用以下命令核实。

```bash
atb doctor --json
atb sessions --adapter my-agent --json
```

## 排查 CI 失败

Ubuntu 测试 Python 3.11–3.14，`macos-15` 与 `windows-latest` 测试 Python 3.13。
单个任务限时 30 分钟。PR 的新提交会取消旧运行，推送到 `main` 的运行会保留。重试前先查看任务。

```bash
gh run view <run-id> --json jobs
gh run view <run-id> --log-failed
```

- **执行器容量不足**。任务为 `cancelled`、`steps: []`、执行器名称为空，且没有失败日志。`.github/workflows/ci-retry-infra.yml` 对符合条件的首次取消自动重试一次。若仍无容量，可用 `gh run rerun <run-id> --failed` 仅重试失败或取消的任务。
- **实际失败或超时**。若状态为 `failure`、已有失败步骤或执行中超时，请在 `TZ=UTC` 和 `TZ=Asia/Shanghai` 下分别复现并排查。

## 工作树扫描预览与界面测试

运行 `python3 scripts/build_scan_demo.py --out dist/preview/index.html` 生成双语预览。
脚本在临时仓库中构造五个工作树，验证一处提交冲突、一处待提交重叠和一处可自动合并的重叠后再生成页面。
用 `--ref BRANCH` 让预览里的安装命令指向尚未合并的分支。打开 HTML 无需服务器。

可选的浏览器检查只在开发环境中安装 Playwright。CI 在 Ubuntu Python 3.13 任务中执行这些检查。

```bash
python3 -m pip install playwright==1.66.1
python3 -m playwright install chromium firefox
python3 scripts/browser_smoke.py chromium firefox
```

标签构建和发行步骤见[发布流程](docs/release.zh-CN.md)。
