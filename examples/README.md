# Examples / 示例

Run the offline demo from the repository root with Bash, Git and Python 3.11+.
It uses a temporary repository and an isolated home directory. No agent CLI or API key is needed.

在仓库根目录用 Bash、Git 和 Python 3.11+ 运行离线演示。脚本使用临时仓库和独立的主目录，退出时自动清理，无需安装智能体或配置密钥。

```bash
bash examples/walkthrough.sh
```

## Existing worktrees / 接入已有工作树

The demo runs `atb scan --json` before `atb init`. After initialization, it previews the scope of a linked worktree outside `worktree_root`, adopts it in place and runs `atb check <ID> --test` there.

演示先用 `atb scan --json` 扫描尚未初始化任务板的仓库。初始化后，用 `atb adopt` 预览推断出的修改范围，再原地接管外部工作树，最后在该工作树中运行测试。

```bash
atb scan --json
# After atb init / 初始化任务板后
atb adopt ../external-greeting --agent codex --dry-run --json
atb adopt ../external-greeting --agent codex
```

## Index / 目录

| File / 文件 | Usage | 用途 |
| --- | --- | --- |
| [`walkthrough.sh`](walkthrough.sh) | Follow tasks through review and merge. Inspect a local `echo` run with `--status` and `--tail`. | 演练任务审查与合并，用本地 `echo` 演示运行状态和日志查询。 |
| [`runners.toml`](runners.toml) | Copy selected presets into `.taskboard/config.toml`. Preview with `atb run T001 --dry-run`. | 按需复制运行器配置，用 `--dry-run` 预览命令。 |
| [`workspace.toml`](workspace.toml) | Set repository paths for `atb workspace status --file` or `atb serve --workspace`. | 填写多个仓库的路径，在终端或网页中查看任务。 |
| [`github-actions/taskboard-lint.yml`](github-actions/taskboard-lint.yml) | Copy into `.github/workflows/` to run `atb lint` and `atb doctor` on taskboard PRs. | 复制到工作流目录，自动检查改动 `.taskboard/**` 的 PR 并生成摘要。 |

[Workflow guide](../docs/guide.md) · [中文指南](../docs/guide.zh-CN.md)
