# 发布 agent-taskboard

[English](release.md) · [发布工作流](../.github/workflows/release.yml)

**推送版本标签就会启动发布。** 维护者选定审查通过的提交，只推送对应的标签。
GitHub Actions 负责构建并发布到 PyPI 和 GitHub，无需再用 Twine 上传或手动创建 GitHub Release。

| 触发方式 | 结果 |
|---|---|
| 推送 `v*.*.*` 标签 | 校验标签、构建、发布到 PyPI，创建或更新 GitHub Release。 |
| 手动 `workflow_dispatch`，`publish_pypi: false`（默认） | 即使选择标签也只验证和构建。可下载 `release-dist` 检查产物。 |
| 手动 `workflow_dispatch`，`publish_pypi: true` | 与推送标签使用同一发布流程。分支或格式错误的标签无法通过校验。 |

发布时，`GITHUB_REF` 必须是 `refs/tags/vX.Y.Z`，其中版本号由三段数字组成。
`X.Y.Z` 必须同时匹配 `pyproject.toml` 的 `[project].version` 和
`src/agent_taskboard/__init__.py` 的 `__version__`。

## 1. 准备并审查发布提交

- 同步两处版本号。将[更新日志](../CHANGELOG.md)中的双语条目移至
  `## [X.Y.Z] - YYYY-MM-DD`，填入实际发布日期。上方保留空的
  `## [Unreleased]`，更新底部版本比较链接。
- 确认 PyPI Trusted Publishing 已绑定本仓库、`release.yml` 和 `pypi` 环境。
  仅 PyPI 发布任务请求 `id-token: write`，仅 GitHub Release 任务请求 `contents: write`。
- 检查两份 README 的链接，避免把本地构建产物纳入 Git。
  执行以下检查，并确认 Linux、macOS、Windows 上的 [CI](../.github/workflows/ci.yml) 均通过。

```bash
PYTHONPATH=src python3 -m agent_taskboard --version
TZ=UTC PYTHONPATH=src python3 -m unittest discover -s tests
TZ=Asia/Shanghai PYTHONPATH=src python3 -m unittest discover -s tests
bash examples/walkthrough.sh
```

预演时，在 **Actions → Release → Run workflow** 选择发布分支，保持发布选项关闭。
下载并检查 wheel 和 sdist，确认没有混入 `.taskboard/`、测试、示例或本地缓存。

## 2. 推送一个版本标签

在 `main` 上已验证的发布提交处，从项目元数据读取版本。
推送前，请核实打印出的版本号。

```bash
version=$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml","rb"))["project"]["version"])')
echo "v$version"
git tag -a "v$version" -m "Release v$version"
git push origin "refs/tags/v$version"
```

`verify-and-build` 使用 Ubuntu 和 Python 3.13。发布时先校验标签，然后在两个时区跑测试，
构建 sdist 和 wheel，执行 `twine check --strict`，在干净的虚拟环境中安装 wheel 并核对
`atb --version`。两份发行包和 `SHA256SUMS.txt` 一起存入 `release-dist`。

## 3. 分别核实两项发布结果

构建完成后，两个发布任务独立运行，需要分别检查。

- **PyPI** 在 `pypi` 环境中通过 OIDC 可信发布。若环境要求审批，请完成审批。
  仅上传 wheel 和 sdist。在 [PyPI](https://pypi.org/project/agent-taskboard/) 核对版本与哈希。
- **GitHub Release** 先校验哈希，再把本次 Release 中 sdist 的下载地址和 SHA-256
  传给 [gen_homebrew_formula.py](../scripts/gen_homebrew_formula.py)。
  附件包括 wheel、sdist、`SHA256SUMS.txt` 和 `agent-taskboard.rb`。
  新建发布页时从更新日志提取对应版本的说明，缺失时使用 `Release vX.Y.Z`。
- 把四个附件下载到空目录，执行 `sha256sum --check SHA256SUMS.txt`
  （macOS 使用 `shasum -a 256 -c SHA256SUMS.txt`）。清单覆盖两个发行包。
  另行核对配方里的 URL 和 sdist 摘要。对于文件名已包含匹配版本的 PyPI 或 GitHub Release
  源码包，生成器会省略冗余的 `version`。Homebrew tap 由维护者另行更新。

## 失败重试

优先仅重跑失败的任务，以复用同一次构建。已有 GitHub Release 保留原说明，
通过 `gh release upload --clobber` 替换附件。PyPI 会跳过已有文件名。
重新构建可能产生不同字节，公告前请核对哈希。若已发布的文件有误，请发布新的补丁版本，
不要移动已发布标签或复用版本号。
