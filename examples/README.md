# Examples / 示例与集成模板

Ready-to-run examples and drop-in templates for adopting `agent-taskboard` (`atb`) in your repositories.

这里收录了可直接运行的演示脚本、配置模板与 CI 集成示例，方便快速上手或接入团队仓库。

> See also / 相关文档: [README.md](../README.md) · [中文说明](../README.zh-CN.md) · [Workflow Guide](../docs/guide.md) · [中文指南](../docs/guide.zh-CN.md)

## Index / 目录一览

| File / 文件 | Purpose (EN) | 用途（中文） |
| --- | --- | --- |
| [`walkthrough.sh`](walkthrough.sh) | Self-contained end-to-end CLI demo in a throwaway git repo | 临时仓库端到端完整演示脚本（不改动本仓库与 `$HOME`） |
| [`workspace.toml`](workspace.toml) | Multi-repo workspace config for `atb serve --workspace` & `atb workspace` | 多仓库工作区配置示例（供 Web 控制台与 `atb workspace` 使用） |
| [`runners.toml`](runners.toml) | Opt-in `[runners.<agent>]` presets for `.taskboard/config.toml` & `atb run` | 可选无头 Agent Runner 配置示例（粘贴至 `.taskboard/config.toml`） |
| [`github-actions/taskboard-lint.yml`](github-actions/taskboard-lint.yml) | Drop-in GitHub Actions workflow (`atb lint` + `atb doctor` + step summary) | 开箱即用的 GitHub Actions 巡检模板（`atb lint` + `atb doctor` + 摘要） |

---

## 1. [`walkthrough.sh`](walkthrough.sh) — End-to-End Walkthrough / 端到端完整演示

Runs the full `atb` lifecycle inside an isolated temporary directory (`mktemp -d`, with isolated `HOME`, git config, cache, and empty agent stores) so it never modifies your repository or personal environment. Covers `init`, templates, `new`, `lint`, `start`, scope violation `check` & `diff --stat`, `status --stale`, `next`, `conflicts`, `review` / `rework` / `prompt` / `dispatch`, `done --merge --reviewed`, `pr`, `hooks`, `board --html`, `gc`, `doctor`, `stats`, `sessions`, `export`, `mcp`, `run --list-presets`, `top --once`, and `archive`.

在隔离临时目录中完整跑通 `atb` 核心链路（创建、lint、worktree 分发、范围校验、冲突检测、返工、审查合并、PR 摘要、巡检与归档），退出时自动清理。

```bash
bash examples/walkthrough.sh
```

---

## 2. [`workspace.toml`](workspace.toml) — Multi-Repo Workspace / 多仓库工作区配置

Declares `[[repos]]` entries for managing multiple `atb init`-initialized repositories from one console or CLI view:

- `path`: supports `~` expansion; relative paths resolve from the workspace file's directory.
- `name`: optional (defaults to the directory basename) and must be unique.
- Security: `atb serve --workspace` switches repositories strictly by declared `?repo=<name>` and never accepts arbitrary filesystem paths over HTTP.

声明多个已执行 `atb init` 的本地仓库，在同一个 Web 控制台或终端视图中统一查看与切换（`?repo=<name>` 仅按白名单名称解析，不接受任意路径）。

```bash
# Option A: copy and edit the example template
mkdir -p ~/.config/atb
cp examples/workspace.toml ~/.config/atb/workspace.toml

# Option B: auto-discover initialized repos under ~/code
atb workspace init ~/code --out ~/.config/atb/workspace.toml

# Inspect cross-repo status or open the multi-repo Web Console
atb workspace status --file ~/.config/atb/workspace.toml
atb serve --workspace ~/.config/atb/workspace.toml --open
```

---

## 3. [`runners.toml`](runners.toml) — Opt-in Headless Runners / 可选 Agent Runner 配置

By default `atb` is strictly manual (hand off prompts via `atb prompt`). Paste only the `[runners.<agent>]` blocks you want (`claude`, `codex`, `opencode`, `gemini`, `aider`) into `.taskboard/config.toml` to enable `atb run <ID>` inside each task's isolated git worktree:

- Auto shell-quoted placeholders: `{prompt_file}`, `{worktree}`, `{branch}`, `{id}`, `{title}`.
- `timeout`: execution limit in seconds (default `1800`).
- Captured prompts and logs are stored under `.taskboard/agent-runs/` (gitignored).

`atb` 默认纯手动交接；按需将本文件中的 `[runners.<agent>]` 片段复制到 `.taskboard/config.toml` 后，即可用 `atb run` 在任务独立 worktree 中无头启动对应 Agent（所有占位符自动 shell 转义，日志写入已忽略的 `.taskboard/agent-runs/`）。

```bash
# View built-in presets directly from the CLI
atb run --list-presets

# After pasting desired [runners.<agent>] sections into .taskboard/config.toml:
atb run T001 --dry-run    # render prompt and preview command without executing
atb run T001              # execute the configured runner in T001's worktree
```

---

## 4. [`github-actions/taskboard-lint.yml`](github-actions/taskboard-lint.yml) — GitHub Actions CI Integration / GitHub Actions 集成

Drop-in read-only workflow (`permissions: contents: read`) that runs on `pull_request` changes touching `.taskboard/**` plus manual `workflow_dispatch`:

1. Installs `agent-taskboard` via `pip` (pin `ATB_PACKAGE`, e.g. `agent-taskboard==0.2.0`, for reproducible CI).
2. Fetches the configured `target` branch ref on detached PR checkouts so `atb doctor` validates `.taskboard/config.toml` cleanly.
3. Runs `atb lint --json` and `atb doctor --json`, emitting workflow annotations and a Markdown report to `$GITHUB_STEP_SUMMARY`.
4. Customizable via `env:` toggles (`ATB_PACKAGE`, `STRICT_WARNINGS` to fail on lint warnings, `LINT_ALL_SHEETS` to lint all sheets beyond `todo`, and `FAIL_ON_DOCTOR`).

复制到团队仓库即可在改动 `.taskboard/**` 的 PR 上自动运行 `atb lint --json` 与 `atb doctor --json`，并在 GitHub Actions 页面生成 Markdown 检查摘要（支持通过 `env:` 固定版本、开启严格告警拦截或检查全部任务单）。

```bash
# Copy the workflow into your own repository
mkdir -p .github/workflows
cp examples/github-actions/taskboard-lint.yml .github/workflows/taskboard-lint.yml
git add .github/workflows/taskboard-lint.yml
git commit -m "ci: add agent-taskboard lint and doctor workflow"

# Run the same checks locally before opening a PR
atb lint --json
atb doctor
```
