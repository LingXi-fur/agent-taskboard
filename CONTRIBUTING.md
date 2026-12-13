# Contributing / 贡献指南

Chinese version: [`CONTRIBUTING.zh-CN.md`](CONTRIBUTING.zh-CN.md).

Thanks for helping improve `atb`! Keep it small, local and dependency-free.
感谢你改进 `atb`！请保持它小巧、纯本地、零依赖。

## Zero dependencies / 零依赖原则

Only the Python standard library and the `git` CLI may be used. Do not add
third-party Python dependencies, and do not call model APIs at runtime.
只使用 Python 标准库与 `git` 命令行。不要引入第三方 Python 依赖，也不要在运行时调用模型 API。

## Run the tests / 运行测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
```

Please make sure the suite passes under both time zones:
请确保测试在两个时区下都通过：

```bash
TZ=UTC PYTHONPATH=src python3 -m unittest discover -s tests
TZ=Asia/Shanghai PYTHONPATH=src python3 -m unittest discover -s tests
```

## Try the walkthrough / 试用端到端演示

```bash
bash examples/walkthrough.sh
```

This creates a throwaway git repository under a temp directory and exercises
the main commands without touching this repo.
该脚本会在临时目录中创建一个一次性 git 仓库，跑一遍主要命令，不会改动本仓库。

## `atb` manages its own tasks / `atb` 自己管理自己的任务

Development of `atb` is tracked with `atb` itself: every task lives under
`.taskboard/tasks/` as a task sheet (TOML header + Markdown body). Read a few of
them for real examples of `allow`/`deny` scopes, dependencies and acceptance
checklists.
`atb` 的开发任务本身就用 `atb` 管理：每个任务都是 `.taskboard/tasks/` 下的一份任务单
（TOML 头部 + Markdown 正文）。可以直接翻阅这些任务单，作为 `allow`/`deny` 范围、
依赖与验收清单的真实示例。

## Reading a red CI run / CI 红了怎么判断与重跑

CI runs Python 3.11–3.13 on Ubuntu plus Python 3.13 on `macos-15` and
`windows-latest` (`timeout-minutes: 30`, with `concurrency` cancelling older
runs of the same pull request; pushes to `main` are never cancelled). When a run turns red, inspect its jobs before
rerunning:
CI 在 Ubuntu 上跑 Python 3.11–3.13，并在 `macos-15` 和 `windows-latest` 上各跑一个
Python 3.13 job（单 job 超时 30 分钟；同一个 PR 有新提交时自动取消旧运行，推送到 `main` 的运行从不取消）。CI 变红时，先检查各 job 状态再决定是否重跑：

```bash
gh run view <run-id> --json jobs
gh run view <run-id> --log-failed
```

- **Runner-capacity cancellation (infrastructure)** — a job is `cancelled` with
  zero steps executed (`steps: []`, empty runner name) and `--log-failed` is
  empty (annotations show *"not acquired by Runner"*). `.github/workflows/ci-retry-infra.yml`
  automatically retries such first-attempt runs once; if the retry still hits
  capacity, rerun only the cancelled jobs manually:
  **Runner 容量不足导致的取消（基础设施问题）**——job 状态为 `cancelled`、未执行任何步骤
  （`steps: []`、未分配 runner）且 `--log-failed` 为空（注释提示 *"not acquired by Runner"*）。
  `.github/workflows/ci-retry-infra.yml` 会在首次遇到此类问题时自动重跑一次；若重跑仍遇容量不足，可手动只重跑失败/取消的 job：

  ```bash
  gh run rerun <run-id> --failed
  ```

- **Real failure or timeout** — any job is `failure`, has a failed step, or ran
  steps before timing out or being cancelled. Do not mask it by rerunning
  blindly; inspect `--log-failed` and reproduce locally under both `TZ=UTC` and
  `TZ=Asia/Shanghai`.
  **真实失败或超时**——任意 job 状态为 `failure`、存在失败步骤，或已开始执行步骤后才超时/取消。不要盲目重跑掩盖问题，先看 `--log-failed` 并在本地同时用 `TZ=UTC` 和 `TZ=Asia/Shanghai` 复现排查。
