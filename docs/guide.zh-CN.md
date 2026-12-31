# 多 Agent 协作指南

`atb`（agent-taskboard）面向“一个主会话协调多个 AI 编程 Agent 并行干活”的场景。本文按协调者一天的真实流程，串联从建单、盯进度、审查到清理与追溯的完整操作。

安装见 [README.zh-CN.md](../README.zh-CN.md)，6 个端到端实战工作流见 [多 Agent 实战菜谱](recipes.zh-CN.md)（英文版见 [recipes.md](recipes.md)），英文指南见 [guide.md](guide.md)，数据模型见 [DESIGN.md](../DESIGN.md)，可直接运行的演示脚本见 [walkthrough.sh](../examples/walkthrough.sh)。

## 扫描现有工作树

`atb scan [--target REF] [--lang en|zh] [--json] [--summary | --html FILE] [--fail-on conflict|overlap|never]`

在你信任的仓库的任一工作树中运行 `atb scan`。无需执行 `atb init`，也无需建单、安装钩子、登录或启动助手。扫描从当前目录定位仓库，忽略继承的 `GIT_DIR`、`GIT_WORK_TREE` 和 `GIT_INDEX_FILE` 等指向单个检出的变量，使用各工作树自己的索引。扫描覆盖 Git 已登记的主工作树、关联工作树和 detached HEAD。单独克隆的仓库及没有检出的其他分支不在扫描列表里。

```bash
atb scan --lang zh
atb scan --target origin/main --lang zh
atb scan --summary --lang zh
atb scan --html worktrees.html --lang zh
atb scan --json --fail-on overlap
```

- `--target REF` 指定本地已有的比较目标。默认检测主工作树的分支，包括 `trunk` 和 `develop`。请核对输出首行的比较目标。远端跟踪引用需要自行更新。
- `--lang en|zh` 设置终端和离线报告的初始语言。`--json` 输出[结构化快照](api.md#atb-scan---json)。`--html FILE` 同时新建报告，不覆盖已有文件。将报告保存在仓库外可以避免引入未跟踪文件。
- 公开反馈可以使用 `--summary`（可配合 `--json`）或在报告里点 **只复制统计**。两者都统计全部结果，不受筛选影响，省略工作树名、路径、分支和提交编号。**复制详情** 会包含当前筛选结果的名称与路径。HTML 内含完整数据，因此 `--summary` 不能与 `--html` 同用。
- `--share` 是 `--summary` 的别名。
- 默认 `--fail-on conflict` 在提交冲突或索引包含未解决条目时返回 1。`--fail-on overlap` 还会在未提交重叠和可自动合并的重叠出现时返回 1。`--fail-on never` 抑制退出码 1。检查不完整始终返回 2，其他情况为 0。
- `CONFLICT` 表示 Git 确认存在提交冲突或索引中有尚未解决的冲突。`PENDING` 表示至少一方的改动仍处于暂存、未暂存或未跟踪状态。先协调文件归属。`CLEAN OVERLAP` 表示 Git 能自动合并相应提交，仍需验证合并后的功能。

`git merge-tree` 逐对检查已提交的版本。它可能在 Git 对象库生成未引用的对象，工作树文件、索引、分支和提交保持原样。扫描期间如果还有人改代码，请再次检查。扫描不涵盖忽略文件、语义冲突、三个及以上分支依次合并后的最终结果。分享 JSON 或 HTML 前，请检查其中的分支名和文件路径。

已有任务单时，`atb conflicts` 只检查活跃任务。未提交重叠会显示在 `atb review`、`atb top` 和 Web 控制台中，作为提醒。实时控制台会检查活跃分支的最新提交、改动路径和重复保存，多标签页共用结果。空闲后只有 Git 发生变化时，可能需要几秒才显示。点击实时状态可立即读取。

### 动手前先查一个文件

```bash
atb scan --demo --html sample.html --fail-on never --lang zh
atb scan --file src/cart.ts --lang zh
atb scan --lines --current --html review.html --lang zh
atb scan --file src/cart.ts --watch 8 --cycles 5 --json
```

`--demo` 在临时目录里创建 5 个工作树，分别展示一对提交冲突、一对未提交重叠和一对可自动合并的修改。在仓库外也能运行。打开 `sample.html`，点击 `src/cart.ts` 旁的「交接」。加 `--file src/cart.ts` 可只看购物车文件。完整示例有一处真实提交冲突，默认返回 1，可用 `--fail-on never` 关闭。示例的目标分支固定，没有任务单。

`--file 路径` 只接受用正斜杠分隔的仓库相对路径，精确匹配。即使你还没有改动，也能查看哪些工作树已改过此文件。`--current` 将成对检查限定到包含当前工作树的组合，清单仍保留其他工作树。筛选会影响退出码，合并前请再跑一次不加筛选的全量扫描。

`--lines` 增加行级提示。使用 `--file`、`--with-tasks` 或 `--watch` 时会自动开启。假设双方分别改动第 9–12 行和第 11–14 行，重叠处是**共同祖先版本中的第 11–12 行**。即使有人在文件开头插入内容，也不直接套用当前文件的行号。插入点单独标记，可以位于第一行之前。

| 提示 | 怎么做 |
|---|---|
| 修改位置重叠 | 先协调共同涉及的部分，其他位置可以继续。 |
| 改动相邻 | 一起检查边界，相邻改动也可能产生冲突。 |
| 改法一致 | 商量由谁提交，避免重复劳动。 |
| 位置分开 | 可以分别推进，合并后还要一起验证。 |
| 仅确认路径重叠 | 无法可靠定位，手动核对双方版本。 |

提交冲突以 Git 结果为准，行级提示不会改写判定。每次优先分析未提交改动，最多分析 80 个「工作树对和文件」组合。若超过上限，用 `--file` 缩小范围。二进制、新增、删除、非常规文件、多个合并基准、同一文件同时有暂存和未暂存版本、文件超过 512 KiB 或任一方改动超过 120 处时，可能只能提示路径。Git 属性、过滤器和差异算法也会影响定位。

### 起草交接说明

```bash
atb scan --file src/cart.ts --with-tasks --lang zh
atb scan --file src/cart.ts --with-tasks --handoff ID --owner W2 --lang zh
```

将 `ID` 和 `W2` 换成上次扫描给出的发现编号和可选工作树。省略 `--owner` 就是共同复核。普通 Git 仓库两条命令都去掉 `--with-tasks`，试用示例时两次都加 `--demo`。保持 `--target`、`--current` 和任务设置一致。

`--with-tasks` 优先使用主工作树中已配置的协调看板。若主工作树没有看板配置，则使用当前关联工作树自己配置的独立看板。扫描只关联分支唯一匹配的活跃任务（`doing`、`review`、`rework`）。若任务明确禁止修改或超出允许范围，该工作树不能作为建议负责人。仅在双方任务都能确定且只有一方在范围内时，才建议由这一方负责。若双方任务都不允许改这个文件，请先暂停编辑、共同核对分工。此时即使可以起草，也只能生成共同复核的草稿。未匹配或存在歧义时请自行核对分工。

`--handoff` 会重新扫描。若证据已变、扫描不完整或负责人不符合条件，请重新扫描后使用新编号。索引尚有未解决冲突、未提交改动无法可靠定位时，不提供交接草稿。退出码仍遵循原扫描规则，确认存在提交冲突时，即使草稿生成成功也可能返回 1。草稿不会自动发送、派单、执行测试或改代码。离线报告只预览生成当时的结果，转发前请复查。

`--watch [秒数]` 在前台运行，间隔 2–300 秒，默认 8 秒。首次输出后只在变化时输出。`--cycles N` 限制扫描次数，静默轮次也计入。`--json` 每条结果输出一行 JSON，`--summary` 只在计数变化时更新。停止时返回最后一轮的退出码，Ctrl-C 返回 130。监听不能同时导出 HTML 或起草交接说明。`--summary` 也不能与 `--with-tasks`、`--handoff` 同用。

## 接管已有工作树（`atb adopt`）

`atb adopt WORKTREE --agent AGENT [--title TITLE] [--allow GLOB ...] [--deny GLOB ...] [--depends ID ...] [--dry-run] [--lang en|zh] [--json]`

已有进行中的工作时，先执行 `atb init`，然后用接管代替 `atb new` 和 `atb start`。
路径可写绝对路径，也可相对于仓库根目录。新任务单优先保存相对于看板根目录的路径，以 `/` 分隔。旧的绝对路径和跨盘工作树仍可使用。`scan` 和 `adopt` 均设置 `GIT_NO_LAZY_FETCH=1`，便于离线检查。

```bash
atb adopt ../payments --agent codex --dry-run --lang zh
atb adopt ../payments --agent codex --title "支付重试" --allow "src/pay/**" "tests/**" --deny "tests/fixtures/**"
```

预演会检查从目标分支共同祖先以来的提交，以及已暂存、未暂存和未跟踪的文件。
目标分支缺失时会警告并以 HEAD 为基点。请仔细检查建议范围。没有变更时建议 `**`，
路径太多时会合并目录，最多保留 20 条规则。显式指定 `--allow` 会替换建议范围。
`--allow`、`--deny` 和 `--depends` 均可重复。标题默认取自分支名最后一段。

去掉 `--dry-run` 后会创建一张 `doing` 任务单，记录已有工作树路径，保留原分支、索引和文件。
只可接管已登记且位于本地分支上的关联工作树。主工作树、detached HEAD、目标分支和其他活跃任务占用的路径或分支均会被拒绝。
用 `--lang zh` 显示中文，或用 `--json` 获取[预演计划或接管结果](api.md#atb-adopt---json)。

## 角色

| 角色 | 职责 |
|---|---|
| 协调者（主会话） | 写任务单、划定范围、运行 `atb start`、转发 `atb prompt` / `atb dispatch`、盯进度、审查、打回、合并、用 `atb gc` 清理，并提交任务单状态变更。 |
| Agent 窗口 | 在交接文本给出的绝对 worktree 路径里工作，遵守 `allow` / `deny`，运行配置好的测试，在任务分支提交，并回报改动文件、测试结果、分支名和问题。不 push，不合并。 |

---

## 协调者一天的完整流程

下面每一段示例输出，均来自临时仓库 `demo-repo` 中实际运行 `examples/walkthrough.sh` 与临时 watch/review 脚本得到的真实终端输出。

### 0. 初始化仓库（`atb init`）

用 `atb init --detect` 查看首次初始化会选用的目标分支、技术栈、测试命令及配置文件是否已存在。它只输出文本，不修改文件。可用 `--lang zh`，请勿与 `--json`、`--hooks` 或 `--agent-rules` 合用。HEAD 游离时，优先使用本地已有的远端默认分支，识别过程无需联网。

```bash
atb init
atb init --target main --test "pytest -q" --agent-rules --hooks
atb init --agent-rules CLAUDE.md
```

首次运行 `atb init --lang zh` 会写入 `lang = "zh"`。`atb init --lang en` 切换为英文。对已有配置，只有显式传入 `--lang` 才会更新语言，其他设置保持原样。支持双语的命令优先使用 `--lang`，其次是 `ATB_LANG`，然后是 `.taskboard/config.toml` 中的 `lang`。三者都未指定语言时，默认语言并非英语的命令会依次检查 `LC_ALL`、`LC_MESSAGES`、`LANG`，仅当第一个非空值表示英语时切换到英语。其他情况沿用命令原有默认值。例如，在 `zh_CN.UTF-8` 下，`atb pr` 仍使用英文，`status` 保留原有的中英混合输出。显式将 `ATB_LANG` 设为空字符串只会跳过系统语言检测。

首次初始化默认选当前分支。若 `origin/HEAD` 等远端默认分支与当前分支不同，即使本地还没有该分支，终端也会显示警告。若要以该分支为目标，先从远端跟踪分支创建对应的本地分支。首次可用 `--target main` 和 `--test CMD` 覆盖检测结果，之后直接修改 `.taskboard/config.toml`。已有配置时，普通 `init` 跳过技术栈检测，`atb init --json` 仍返回 `detected_stack` 和配置中的 `test`。项目清单读取会跳过符号链接、管道和超过 64 KiB 的文件。

用 `--agent-rules [FILE]` 幂等更新协作规则（默认 `AGENTS.md`）。`atb init --agent-rules --hooks` 还会安装检查改动范围的 `pre-commit` 和防误推的 `pre-push` 钩子。

| 项目或标记 | 自动选择的测试命令 |
|---|---|
| Rust / Go | `cargo test` / `go test ./...` (`go.work` → 各模块路径) |
| Deno / Bun | `deno test` / `bun run test`, `bun test` |
| Node.js | `npm test`, `pnpm test`, `yarn test` |
| Vitest / Jest | `npx vitest run`, `pnpm exec vitest run`, `yarn vitest run` / `npx jest`, `pnpm exec jest`, `yarn jest` |
| Python · pytest / uv / Poetry / tox | `pytest`, `uv run pytest`, `poetry run pytest`, `tox` |
| Python · unittest | `python3 -m unittest discover -s tests`, `uv run python -m unittest discover -s tests`, `poetry run python -m unittest discover -s tests` |
| Gradle · POSIX / Windows / PATH | `./gradlew test` / `gradlew.bat test` / `gradle test` |
| Maven · POSIX / Windows / PATH | `./mvnw test` / `mvnw.cmd test` / `mvn test` |
| .NET / Swift / Zig | `dotnet test` / `swift test` / `zig build test` |
| CMake / Make | `ctest --output-on-failure` / `make test` |
| Ruby · RSpec / Rake | `bundle exec rspec` / `bundle exec rake test` |
| Elixir | `mix test` |
| PHP · Composer / Pest / PHPUnit | `composer test` / `./vendor/bin/pest` / `./vendor/bin/phpunit` |
| 纯文档或未识别的项目 | `test = ""` |

POSIX 包装脚本需要可执行权限。有效测试命令为空时，无需通过测试即可就绪，范围和工作树检查仍生效。任务单可以单独指定命令。测试按参数直接启动。需要 `&&` 或环境变量赋值时可用包装脚本，POSIX 下也可显式使用 `sh -c '...'`。输出超过 1 MiB 时，首尾各保留最多 512 KiB，中间显示截断提示，切分时保留完整的 UTF-8 字符。

### 1. 写任务单（`atb new`）

```bash
atb new "Update greeting message" --agent claude --allow "src/app.py" --allow "tests/**" --deny "src/core.py"
atb new "Localize greeting" --agent opencode --allow "src/app.py" --allow "tests/**" --deny "src/core.py"
```

真实输出：

```text
/tmp/.../demo-repo/.taskboard/tasks/T001.md
/tmp/.../demo-repo/.taskboard/tasks/T002.md
```

`--allow` 和 `--deny` 均可重复传入通配符（`deny` 永远优先于 `allow`；`allow` 为空表示不限允许范围，但 `deny` 仍生效）。以 `/` 结尾的模式（如 `docs/`、`.github/workflows/`）等价于 `<dir>/**`，匹配该目录下任意深度的文件，`allow` 和 `deny` 均适用。开工前把 `.taskboard/tasks/TNNN.md` 里的 `## 验收` 清单补充完整。

要以已有任务单为样板新建，用 `--like T046`：

```bash
atb new "下一轮清理" --like T046 --dry-run
atb new "下一轮清理" --like T046 --add-allow "docs/**"
```

`--like` 继承样板的 `agent`、`allow`、`deny`、`test`，以及样板 body 中第一个 `## ` 标题之前的前言，并把前言里的样板编号按完整单词替换成新编号。显式 `--agent`、`--allow`、`--deny` 会整体替换继承值；`--add-allow` / `--add-deny` 追加。status、base、branch、created、depends 不继承——新单永远是 `todo`，只接受命令行 `--depends`。`--body` 替换前言后的默认 `## 背景` / `## 要做的事` / `## 验收` 骨架。`--dry-run` 打印完整任务单，不写文件也不占用编号（仍显示将使用的编号）；`--json` 输出会带 `like` 字段。

#### 命名任务模板（`--template` / `--list-templates`）

对于反复出现的任务类型（缺陷修复、文档更新、数据库迁移等），可在 `.taskboard/config.toml` 中配置 `[templates.<name>]` 命名模板（所有键均可选：`agent`、`allow`、`deny`、`test`、`body`）：

```toml
[templates.bugfix]
agent = "claude"
allow = ["src/**", "tests/**"]
deny = ["pyproject.toml"]
test = "pytest -q"
body = "## 背景\n\n复现并修复问题。\n\n## 验收\n\n- [ ] 回归测试通过\n"
```

查看已配置模板或按模板新建任务单：

```bash
atb new --list-templates
atb new --list-templates --json
atb new "修复分页边界条件" --template bugfix
atb new "修复鉴权异常" --template bugfix --add-allow "docs/**" --dry-run
```

- `--template NAME` 与 `--like` 互斥。显式传入 `--agent`、`--allow`、`--deny`、`--body` 时会覆盖模板默认值；`--add-allow` / `--add-deny` 在模板列表上追加。
- 无效的 `[templates.*]` 配置不会阻断其他无关命令，`atb new --list-templates` 会在 stderr 发出警告，`atb doctor` 也会明确标出。
- 命名模板同时暴露于 `GET /api/v1/templates`、`POST /api/v1/tasks`（`template` 字段）及 MCP 工具 `atb_new`（`template` 参数）。

#### 从 GitHub Issue 一键导入（`--from-issue` / `--issue-repo`）

通过本机 `gh` CLI（严格只读 `gh issue view`）直接把已有 GitHub Issue 转成带范围契约的任务单：

```bash
atb new --from-issue 42 --agent claude --allow "src/**" --allow "tests/**"
atb new --from-issue owner/repo#42 --template bugfix
atb new --from-issue https://github.com/owner/repo/issues/42 --agent codex --dry-run
atb new "自定义任务标题" --from-issue 42 --issue-repo owner/repo --agent claude
```

- **支持的引用格式**：`42`、`#42`、`owner/repo#42` 或 `https://github.com/owner/repo/issues/42`。需要显式指定或覆盖仓库时传入 `--issue-repo OWNER/REPO`。
- **自动填充任务单**：省略位置参数标题时自动填入 `#<num> <issue 标题>`；在正文自动写入来源 Issue 链接、标签与精简摘录，提取正文中代码块之外未勾选的 `- [ ] ...` 清单项（去重，最多 12 条）生成验收清单，并在 TOML 头部记录 `issue` / `issue_url`（同时输出在 `atb new --json` 中）。
- **严格只读且自由组合**：仅调用只读 `gh issue view`，可与 `--template`、`--like`、`--allow`/`--deny`、`--dry-run` 及显式 `--body`（覆盖生成正文同时保留 `issue` / `issue_url` 关联）无缝搭配。
- **衔接 `atb pr` 自动追加 `Closes #N`**：因任务单头部记录了 `issue` / `issue_url`，后续运行 `atb pr <ID>` 会自动在 PR Markdown 正文中追加 `Closes #42`（或 `Closes owner/repo#42`），并在 `--json` 中返回 `"closes"` 字段。

### 2. 开工建 worktree（`atb start`）

```bash
atb start T001
atb start T002
```

真实输出：

```text
started T001: branch=claude/update-greeting-message
worktree: /tmp/.../demo-repo-tasks/T001
base: 59af091421ef5cc50735a097e5453aa2dc994d25
status -> doing
task sheet updated (/tmp/.../demo-repo/.taskboard/tasks/T001.md); commit it yourself (not auto-committed)
started T002: branch=opencode/localize-greeting
worktree: /tmp/.../demo-repo-tasks/T002
base: 59af091421ef5cc50735a097e5453aa2dc994d25
status -> doing
task sheet updated (/tmp/.../demo-repo/.taskboard/tasks/T002.md); commit it yourself (not auto-committed)
```

`start` 只接受 `todo` 或 `rework`。它会校验 `depends`、记录基线提交、创建 `worktree_root/<ID>` 并把状态改成 `doing`（`rework` 复用已有 worktree 与分支）。适时把 `.taskboard/tasks/` 的变更提交到主分支，这样 `atb log` 能精确记录每次状态变化时间。

创建 worktree 前，`atb start` 会对任务跑与 `atb lint` 相同的检查并打印每个问题；默认只警告并继续。`--strict` 在 lint 发现问题时拒绝开工，`--no-lint` 跳过检查。`atb dispatch` 对其活跃任务执行同样的开工前 lint，支持相同的 `--strict` / `--no-lint`。`--json` 输出带 `lint` 字段（跳过时为 `null`）。

### 3. 生成并转发交接文本（`atb prompt` / `atb dispatch`）

```bash
atb prompt T001 --lang zh
atb prompt T001 --lang zh --copy
atb dispatch --lang zh
atb dispatch --lang zh --copy
```

以下示例使用含空格的 POSIX 路径。

```markdown
## 项目：demo-repo

### claude

| ID | 标题 | Agent | 状态 | 发这句话 |
|---|---|---|---|---|
| T001 | Update greeting message | claude | doing | 请执行 `cd '/tmp/team projects/demo-repo'`，再运行 atb prompt T001 --lang zh，按交接文本执行。全程中文，完成后不要 push、不要合并。 |

### opencode

| ID | 标题 | Agent | 状态 | 发这句话 |
|---|---|---|---|---|
| T002 | Localize greeting | opencode | doing | 请执行 `cd '/tmp/team projects/demo-repo'`，再运行 atb prompt T002 --lang zh，按交接文本执行。全程中文，完成后不要 push、不要合并。 |
```

`atb prompt` 会生成含绝对 worktree 路径、分支、`allow`/`deny` 范围、“不要 push / 不要合并”规则、测试命令、回报格式与任务单正文的完整交接文本（有 `## 返工` 小节时会自动置顶）。`atb dispatch --lang zh|en` 按窗口生成活跃任务转发清单。

两个命令都支持 `--copy`：直接把原本要打印的文本复制到剪贴板，终端只输出一行确认（macOS 用 `pbcopy`，Windows 用 UTF-16LE 的 `clip.exe` 或 PowerShell `Set-Clipboard`，Linux 依次尝试 `wl-copy` → `xclip` → `xsel`，交互式 SSH 会话支持 OSC 52）。没有可用剪贴板工具时退出码仍为 0，照常把全文打印出来并在 stderr 提示。`atb prompt ID --copy` 复制成功后还会在任务备注/历史里记一条带时间的“提示词已复制”，方便通过 `atb log ID` 回溯派活时间。

### 4. 盯进度（`atb watch`、`atb status`、`atb board`）

**纯人工看板**可在 `.taskboard/config.toml` 顶层设置 `sessions = false`，也可临时运行 `ATB_NO_SESSIONS=1 atb status`。环境变量还接受 `true`、`yes` 和 `on`。状态、审查、站会、统计和导出会跳过会话存储及用量采集，保留 Git 和任务检查。`atb sessions --json` 返回空列表和 `"disabled": true`。

`sessions = false` 也会关闭实时活动采集，但 HTTP 会话端点仍可单独扫描。需要整个进程都跳过会话扫描时，用 `ATB_NO_SESSIONS=1 atb serve` 启动 HTTP 服务。PowerShell 下先运行 `$env:ATB_NO_SESSIONS = "1"`，再运行 `atb serve`。

终端不足 85 列时，`status` 自动精简表格，`--stale` 会单独一行显示空闲时长和已知原因。可用 `--json` 查看完整内容。测试输出优先按 UTF-8 解码，失败时回退到本地编码。Linux 容器缺少 `/bin/ps` 时，执行器可通过 `/proc` 核实进程身份。

窗口干活期间，推荐在主会话终端运行 `atb watch`，既能抓到 Agent 刚开始改文件，也能第一时间抓住悄悄停住的窗口：

```bash
atb watch --stall 30 --activity --notify --timeout 3600
atb watch --loop --stall 30 --notify --notify-on all --lang zh
```

长时间值守可用 `atb watch --loop --stall 30`。首次扫描后，每轮只需先比较看板和 Git 元数据。任务单、备注、测试记录或已检出分支发生变化时，当轮就会重新扫描。仅新增备注不会单独发出通知。空闲且元数据未变的轮询不会启动 Git 进程。在关联工作树中启动时，会额外调用一次 Git 来核实元数据目录。

为发现未暂存的修改，距离上次完整扫描满 10 个轮询间隔或 30 秒（取较长者，默认 5 分钟）后会再次完整扫描。加上 `--activity` 可逐轮完整扫描。等待确认 `ready`、任务单解析失败或指纹不完整时也会继续扫描。达到 `--stall` 阈值时，会先复查工作区最新改动再决定是否告警。

在临时仓库中真实触发 `--activity`（未提交改动变化）和 `--stall`（无活动超阈值）时的输出：

```text
T001 未提交改动 0 → 2
T001 已 45m 无活动（阈值 30 分钟，未提交 2 个文件）
```

- **可审（`ready`）与测试失败（`test_fail`）事件**：当 `doing`/`rework` 任务分支出现新提交且工作区干净时，额外触发一次 `ready`（`可审`）事件，同一个提交只提醒一次；新记录到非零退出的 `atb check --test` 时触发 `test_fail` 事件。
- `--loop`：持续监听并实时流式输出进展，直到 `Ctrl-C` 中断（退出码 0）或达到 `--timeout`；与 `--json` 联用时每批事件以紧凑 NDJSON（每行一条 JSON、立即 flush）流式输出。
- `--notify`：除终端打印外同时发送系统通知（macOS 用 `osascript` 并将标题与正文作为参数传入而非拼接进脚本；Linux 用 `notify-send`，未安装时自动跳过；Windows 仅打印）。配合 `--lang zh|en`（默认 `zh`）切换桌面通知语言（如 `atb · T055 可审` / `atb · T055 ready for review`）。
- `--notify-on`：指定哪些事件发系统通知，逗号分隔，可选 `ready`、`review`、`stall`、`test_fail`、`activity` 或 `all`，默认只发 `ready`。
- `--activity`：工作区未提交文件数变化时立即报出，代表 Agent 已经开工。
- `--stall 30`：`doing`/`rework` 任务连续 30 分钟无新提交且无新文件 mtime 时报出（启动时已超阈值的任务会立刻报出，同一次运行内每个任务只报一次）。
- `atb watch` 发生变动或告警时返回退出码 0（`--loop` 已有输出或 `Ctrl-C` 退出也为 0），超时（`--timeout 3600`）且无变动返回 3。

随时用 `atb status` 或导出静态看板看全局进展：

```bash
atb status
atb board --html board.html --lang zh --stall 120
```

`atb board --out board.html` 与 `atb board --html board.html` 等效。
离线打开文件后，按 `/` 搜索任务 ID、标题、Agent、分支或状态。搜索时，换行和连续空格按一个空格处理，带重音的字母用等价的 Unicode 写法也能匹配。在编辑区内、使用输入法组字时或按住 Ctrl、Meta、Alt 时，`/` 不会触发搜索。

搜索可与状态或“可能卡住”筛选叠加。即使焦点在筛选按钮或列标题上，按 `Escape` 也能清空搜索并保留筛选条件。点击列标题排序，再点一次反向排序，缺失值始终排在最后。
点击“主题”可在自动、深色和浅色之间循环切换。

顶部统计始终覆盖整份快照。“活跃”包含进行中和返工的任务，“可能卡住”统计其中空闲时间达到阈值的任务，“冲突”统计存在真实冲突的任务对。禁用 JavaScript 时仍可阅读完整表格和冲突详情。重新运行命令即可更新快照。

`atb status` 真实输出（`READY` 列直接显示能否合并及首个阻断代码）：

```text
main: no upstream
ID    STATUS  AGENT     TITLE              BRANCH                      AHEAD/BEHIND  FILES  DIRTY  VIOL  IDLE  TEST  READY
T001  review  claude    Update greeting    claude/update-greeting      +1/-0         1      0      1     1s    —     ✗ scope_violation
T002  review  opencode  Localize greeting  opencode/localize-greeting  +1/-0         1      0      0     0s    ✓     ✓
todo: 0  doing: 0  review: 2  rework: 0  done: 0  dropped: 0
```

- `READY` 列仅针对 `review` 状态任务计算（含对目标分支的 `merge-tree` 冲突检测及与其他活跃任务的冲突检测）：可合并显示 `✓`，否则显示 `✗ <第一个 blocker 代码>`；其余状态（`todo`、`doing`、`rework`、`done`、`dropped`）一律显示 `—`（`ready` 为 `null`）。
- 在 `atb board --html` 中，`可合并` / `Ready` 列复用同一套判断，鼠标悬停可查看完整 `blockers` 列表（语言随 `--lang` 切换）。
- `atb status --json` 会在 `tasks` 的每一行增加 `ready`（`true` / `false` / `null`）和 `blockers` 字段，顶层键（`tasks`、`summary`）保持不变。
- **卡住的任务。** `doing` 任务的最近活动（文件/提交活动，或映射到它的最近一段 agent 会话结束时间）距今严格超过 `config.toml` 的 `stale_hours`（默认 `3`），且没有仍在增长的未提交文件时，判为卡住。此时 `IDLE` 列显示 `⚠ <空闲时长>`，仅在证据明确时附原因：`conflict markers in worktree: <文件>`（工作区有冲突标记）、`last session message is an agent question`（会话最后一句是 agent 提问）、`commits exist but no check --test record`（有提交但没跑过 `check --test`）。`atb status --stale` 只列这些任务；`--json` 为每个任务增加 `stale`、`stale_reason`、`file_activity_at`、`session_activity_at`。

#### 快速分诊（`atb next`）

当仓库里攒了几十个 `done` 任务后，`atb status` 需要逐行扫一遍。运行 `atb next`（只读，不对 `done` 任务做 git 查询）可以直接回答协调者的三个问题：

```bash
atb next
atb next --agent opencode
atb next --json
```

示例输出：

```text
待审：
  T049  gemini    prompt/dispatch --copy …  1 提交  1d 前   0 违规
  T047  opencode  gc: preview and clean m…  2 提交  17m 前  0 违规

在做：
  T057  gemini    lint: catch broken task…  未提交 5  空闲 15h
  T050  opencode  status: flag doing task…  0 提交    空闲 38m

可派：
  gemini: 5 在做 · opencode: 5 在做 · zcode: 0 在做
  T048  gemini  Release prep for 0.2.0 …
```

- **待审**：状态为 `doing` 或 `review`、分支已有提交且工作区干净的任务，按最后提交时间从早到晚排序（等得最久的排最前），显示提交数、距今等待时长和范围违规数。
- **在做**：`doing` 且尚无提交，或工作区存在未提交改动的任务，显示与 `atb status` `IDLE` 列一致的空闲时长。
- **可派**：状态为 `todo` 且 `depends` 全部为 `done` 的任务（按编号排序），同时汇总各 agent 当前 `doing` 数，方便决定往哪个窗口排队。
- 每段最多显示 10 行，空段显示“无”。支持 `--agent NAME` 只看单个 agent，以及 `--json` 输出结构化数据（`awaiting_review`、`in_progress`、`dispatchable`、`agent_doing`、`counts`）。

### 5. 窗口回报后检查范围与冲突（`atb check` 与 `atb conflicts`）

```bash
atb check T001
atb check T002 --test
atb conflicts
```

真实输出：

```text
# atb check T001（越界，退出码 1）
ahead: 1
behind: 0
changed files: 2
denied:
  - src/core.py
outside:
  (none)
uncommitted:
  (none)

# atb check T002 --test（通过，退出码 0）
ahead: 1
behind: 0
changed files: 2
denied:
  (none)
outside:
  (none)
uncommitted:
  (none)
test: exit 0 in 0.061s

# atb conflicts（存在真实冲突，退出码 1）
真实冲突:
  T001 <-> T002: src/app.py
同文件但能自动合并:
  (none)
基线漂移:
  (none)
无法判断:
  (none)
```

给 `atb check --test` 加上 `--isolate-home` 可以用一次性的临时 `HOME` 跑测试，避免污染本机配置，并标记测试向 `$HOME` 写入的文件。

#### 批量检查与批量同步（`atb check --all` 与 `atb sync --all`）

多个 Agent 并行干活时，可一条命令批量校验或同步所有活跃任务（`doing`、`review`、`rework`）：

```bash
atb check --all --test --strict --json
atb sync --all --dry-run --json
atb sync --all --rebase
```

- `atb check --all` 逐一检查已记录 `base` 和 `branch` 的活跃任务的改动范围（可叠加 `--test` / `--strict`），任一受检任务失败即以退出码 1 返回。
- `atb sync --all` 对所有活跃任务分支执行冲突预演（`--dry-run`）或同步（默认 `--rebase`，可选 `--merge`），单个分支遇冲突自动撤回且不影响其余分支；单任务 `atb sync ID` 与 `atb sync --all` 均支持 `--json`。

#### 终端 Diff 与范围徽章（`atb diff`）

在终端直接查看任务的彩色 unified diff 或精简 diffstat 表，每个文件自动标注 `[ok]`、`[OUTSIDE]`、`[DENIED]` 范围徽章（重命名文件同时校验新旧路径并取最严级别）：

```bash
atb diff T001                         # 彩色 unified diff（已提交 + 未提交）
atb diff T001 src/app.py              # 仅查看单个文件的 diff
atb diff T001 --stat                  # 带范围徽章的精简 diffstat 表
atb diff T001 --committed --max-lines 200
atb diff T001 --uncommitted --no-color
atb diff T001 --json                  # 结构化 JSON（每文件含 scope 字段）
```

- `--stat` 输出紧凑汇总表（状态、路径、`+新增`/`-删除` 及 `[ok]`/`[OUTSIDE]`/`[DENIED]` 徽章）。
- `--committed` 与 `--uncommitted` 互斥（默认同时展示已提交分支改动与未提交 worktree 改动）。
- `--no-color` 关闭 ANSI 颜色（非 TTY 输出或设置 `NO_COLOR` 环境变量时也会自动关闭）。
- `--max-lines N` 限制单个文件渲染的最大 diff 行数（默认 `400`）。

#### 回报骨架（`atb report`）

```bash
atb report T001
atb report T001 --json
atb report T001 --output out/T001-report.md
```

`atb report` 输出一份 Markdown 回报骨架：任务号/标题、分支、提交与 diffstat；范围检查复用 `atb check` 的 allow/deny 结果；测试段读取最近一次 `check --test` 的命令、时间和退出状态，没跑过写 **未运行**，绝不写"通过"；最后按任务单提取验收项，每条给出 `- [ ] 原文` 和空白的 `结果：____` / `证据：____`，并附一个空的"需要协调者决定的事"段落。提取规则：所有 `- [ ]` / `- [x]` 复选框，以及"验收"/`acceptance` 标题下的列表项；重复项保留第一次出现。提取不到就给出提示，不编造。`--json` 输出同样数据；`--output FILE` 写入文件。

### 6. 审查并解读“活动与历史”段（`atb review`）

```bash
atb review T001 --lang zh
```

真实输出（当 worktree 里还有 2 个未提交文件、且存在一次测试记录时）：

```markdown
# 审查：T001 Update greeting

> **注意：worktree 里还有 2 个未提交文件，审查的是已提交部分。**

- ID: T001
- Agent: claude
- 状态: review
- 分支: claude/update-greeting
- 基线: 60be446044211c788c7a098343f5049e27f834f4

## 检查结果

- 越界 (denied): 0
- 越界 (outside): 1
- 未提交改动: 2

## 最近一次测试

- ✓ 通过

## 活动与历史

- DIRTY（未提交数）: 2
- IDLE（无活动时长）: 0s
- 返工次数: 0
- 最近测试详情: 2026-11-18 13:39，exit 0（0.1s）
- 状态变化时间线:
  - 2026-11-18 13:39  ddf865c  todo → doing
  - 2026-11-18 13:39  uncommitted  doing → review
- doctor 异常: 无
```

如何解读新增内容：
- **顶部未提交提示**：只要工作区有未提交文件就会在最上方出现，提醒你下面 `diffstat` 审查的是已提交部分，未提交改动需让 Agent 提交或确认丢弃。
- **`DIRTY` 与 `IDLE`**：与 `atb status` 一致，反映当前未提交文件数与距离上次活动的时间。
- **`返工次数`**：任务单 `## 返工` 中累计被打回的次数。
- **`最近测试详情`**：直接读取 `.taskboard/runs/<ID>.jsonl` 的本地时间、退出码与耗时。
- **`状态变化时间线`**：列出最多最近 10 条状态变迁，便于判断任务卡了多久或流转了几轮。
- **`doctor 异常`**：只列出与当前任务直接相关的 `FAIL`（如该任务 worktree 缺失或所在分支不对），不会塞入无关的全局检查。

#### 结构化审查输出（`atb review ID --json`）

脚本或协调工具需要程序化判断“能否合并”时，可加 `--json`（可与 `--out FILE` 同用，并与 `--lang zh|en` 联动切换 `blockers[*].message` 语言，JSON 键名固定且使用 `sort_keys=True` 输出）。与 Markdown 版一样，`atb review --json` 会把 `doing`/`rework` 改为 `review`。

- **字段说明**：`id`、`title`、`agent`、`status`、`branch`、`base`、`scope`（`denied`、`outside`、`uncommitted`）、`test`（`result` + `last_run`）、`activity`（`dirty`、`idle_seconds`、`rework_count`、`status_history`）、`doctor_fails`、`diffstat`（`files` 列表 + `totals` 合计）、`conflicts`、`mergeable`、`drift`、`acceptance`（`[{"text", "checked"}]`）、`ready`（布尔值）、`blockers`（`[{"code", "message"}]`）。
- **Blocker 代码表**：

| 代码 | 含义 |
|---|---|
| `missing_branch` | 任务分支或 worktree 缺失或无法读取 |
| `scope_violation` | 已提交或未提交改动命中 `denied` 或超出 `allow` 范围 |
| `uncommitted` | worktree 仍有未提交改动 |
| `test_not_passed` | 已配置测试，但当前提交无有效的通过记录 |
| `merge_conflict` | 与目标分支（`merge-tree`）或活跃任务存在冲突（或目标引用不可读） |
| `doctor_fail` | 与本任务相关的 `doctor` `FAIL`（如 worktree 缺失或分支不一致） |

用 `jq` 筛出可合并任务的示例：

```bash
# 从 status --json 快速筛选已就绪任务
atb status --json | jq -r '.tasks[] | select(.ready == true) | .id'

# 或针对单个任务执行 review --json 判断（注意会把 doing/rework 转为 review）
atb review T002 --json | jq -r 'select(.ready) | .id'
```

#### 多任务交叉审查（`atb review --peer`）

需要让另一个 agent 窗口一次审一批任务时，把它们打包成一份自包含的审查单，而不是分别转发多份 review：

```bash
atb review --peer T052 T053 --spec docs/review-rules.md --result reviews/R7.md --out R7-sheet.md
atb review --peer --all-review --lang en
```

- `--peer` 只读：不改任务状态、不改任务单。每个任务列出分支、提交数、worktree 与任务单路径、对 `target` 的 `git merge-tree` 冲突检查，以及从任务单验收、规则小节提取的审查要点。
- `--all-review`（仅配合 `--peer`，不能与 ID 同用）选中 `atb next` 里“待审”的全部任务：状态 `doing` 或 `review`、领先目标分支至少一个提交、工作区干净。
- `--spec FILE` 指定审查者应先读的规则文件；`--result FILE` 指定审查者写结论的文件（之后可交给下文的 `atb done --reviewed`）。
- `--peer` 不支持 `--json`；`--out FILE` 把审查单写入文件。

#### 生成合并请求描述（`atb pr`）

`atb pr` 以严格只读方式汇总任务的提交记录、逐文件 diffstat、范围判定、最近一次测试结果、`git merge-tree` 合并预检、工作区干净状态、验收清单与可选进度备注，输出可直接发 PR 的 Markdown 正文：

```bash
atb pr T002
atb pr T002 --lang zh --copy
atb pr T002 --out pr-body.md --no-notes
atb pr T002 --json
```

- `atb pr` 只提示命令，由你手动执行。文本模式根据推送地址为 GitHub 提示 `gh pr create`，为 GitLab 提示 `glab mr create`，为 Gitea、Forgejo 和 Bitbucket 提示 `git push`。没有远端时会提示先配置。配置了上游时，GitHub 和 GitLab 的命令建议使用上游目标分支。JSON 的 `gh_command` 字段仍使用本地目标分支。
- **自动剥离内部返工记录**：正文里的 `## 返工` / `## Rework` 小节会被自动剔除，避免内部协调沟通泄露到公开 PR 中。
- **自动关联关闭 GitHub Issue（`Closes #N`）**：当任务单关联了 GitHub Issue（通过 `atb new --from-issue` 创建或头部带有 `issue` / `issue_url`）时，`atb pr` 会自动在 Markdown 正文追加 `Closes #42`（或 `Closes owner/repo#42`），并在 `--json` 中返回 `"closes"` 字段。
- **阻塞项高亮警示**：当分支未达可合并状态（`ready: false`）时，顶部自动插入 GitHub `> [!WARNING]` 警示块列出所有阻塞代码与说明。
- 选项：`--lang en|zh`（默认 `en`）、`--copy`（复制到剪贴板）、`--out FILE`（写入文件）、`--no-notes`（省略可折叠进度备注）、`--json`。
- 同步开放于 `GET /api/v1/tasks/{id}/pr?lang=en|zh`、Web 控制台任务详情抽屉的只读磨砂液态玻璃 **PR 描述预览弹窗**（点击「PR 描述」或按 `p`——内置实时「可合并 / 需处理」状态胶囊、可选 `Closes #N` 徽章、EN/中文 实时切换、阻塞项汇总、可复制建议 PR 标题、完整可滚动 Markdown 预览、可复制 `gh pr create` 命令栏及一键复制 Markdown / gh 命令按钮，严格只读）与 MCP 工具 `atb_pr`。

### 7. 打回返工或确认合并（`atb rework` / `atb done`）

```bash
# 不合格，打回返工
atb rework T001 --note "Revert changes to src/core.py and resolve conflict in src/app.py."

# 合格，合入目标分支
atb done T002 --merge
# 或合并、清理 worktree/分支并推送目标分支
atb done T002 --merge --clean --push
```

真实输出：

```text
rework T001: note appended
merged 'opencode/localize-greeting' into main with --no-ff
marked T002 done; task sheet updated — commit it yourself (never pushed)
```

测试记录包含任务提交（`head_sha`）和工作树是否有未提交改动。新增提交或上次测试时有本地改动，都需要在干净的任务分支上重新运行 `atb check T001 --test`。

默认情况下，`atb done --merge` 检查范围、未提交变更，并在有效测试命令非空时检查当前提交的测试通过记录。配合 `--clean` 可在合并后移除工作树和分支。合并默认留在本地（`--no-push`）。旧配置 `push_after_done` 已弃用，即使为 true 也会被忽略。显式加上 `--push` 时，如果跟踪配置不完整、有歧义，或推送地址数量不等于一个，命令会在合并前停止。

本地 `develop` 跟踪 `upstream/trunk` 时，默认推送到 `upstream` 的 `trunk` 分支。没有跟踪关系时，使用 `origin` 或唯一远端上的同名分支。若指定了推送远端，优先采用 `branch.<target>.pushRemote`，其次采用 `remote.pushDefault`。推送使用已核验的合并提交，并关闭自动跟随标签。推送被拒时保留本地合并。如果推送成功但期间本地目标分支发生移动，`atb` 会报告已推送的提交，保留任务原状态和工作树。

### 8. 清理遗留 worktree 与分支（`atb gc`）

合并时没加 `--clean`、手动合并或改成 `dropped` 的任务会残留 worktree 与本地分支。`atb gc` 只检查 `done` 和 `dropped` 任务（绝不碰 `todo` / `doing` / `review` / `rework`）。

```bash
atb gc            # 默认只预览（dry-run）
atb gc --apply    # 真正执行安全清理
```

真实输出：

```text
T002 [done] -> remove: ready to remove worktree and branch (worktree=/tmp/.../demo-repo-tasks/T002, branch=opencode/localize-greeting)
dry-run only; re-run with --apply to remove eligible items

T002 [done] removed worktree and branch (worktree=/tmp/.../demo-repo-tasks/T002, branch=opencode/localize-greeting)
removed 1, skipped 0, failed 0
```

- **默认只预览**：不加 `--apply` 绝不删文件或分支，每个候选都会给出 `remove`、`skip: dirty`、`skip: unmerged` 或 `skip: missing`。
- **永不强删分支**：`atb gc --apply` 只用 `git worktree remove`（有未提交改动就拒绝）和 `git branch -d`（绝不用 `-D`）。`dropped` 任务若有未合并提交，即使加 `--include-unmerged` 也只删除干净的 worktree，分支继续保留由人工确认。

#### 非 atb 创建的 worktree（`atb gc --foreign`）

agent 和子代理也会自己建 worktree，这些 worktree 没有任务单管理。`--foreign` 检查仓库里所有不归 `.taskboard/` 任务单管理的 worktree，也支持没有 `.taskboard/` 的仓库：

```bash
atb gc --foreign --repo /path/to/repo --target main
atb gc --foreign --repo /path/to/repo --ignore-untracked 'ui/world/node_modules' --apply
```

- `--repo` 默认为当前仓库；`--target` 默认为仓库的默认分支（先看远端 HEAD，再看 `main`/`master`，最后看主 worktree 的分支）。
- 每个 worktree 给出固定分类：`merged`、`unmerged`、`tracked_dirty`、`untracked`、`locked`、`detached`、`prunable`、`main` 或 `current`。
- 只有同时满足以下条件才可删除：分支已合并进目标、没有已跟踪改动、所有未跟踪路径都命中 `--ignore-untracked`（可重复的 glob 或目录前缀）、没有锁。主 worktree 和当前所在 worktree 永远不动。
- 默认只预览；`--apply` 只用 `git worktree remove`（绝不加 `--force`）和 `git branch -d`（绝不用 `-D`）。未合并分支一律不删。由于 `git worktree remove` 会拒绝任何未跟踪文件，apply 会先删除命中忽略模式的未跟踪路径；已跟踪文件绝不触碰。
- `--json` 输出 `mode`、`repo`、`target`、`ignore_untracked`、`worktrees`（分类、动作、理由、已跟踪/未跟踪计数、锁/detached/prunable 标记）和 `summary`（总数、可删数、各分类计数）。该模式不接受任务 ID，也不接受 `--include-unmerged`。

### 9. 一次性只读环境体检（`atb doctor`）

```bash
atb doctor
```

运行 `atb doctor --perf` 可只读检查运行开销。用 `atb doctor --perf --json` 可获取 `runtime_budget` 对象，查看运行时依赖、5 个控制台资源的原始和 gzip 体积、启用的背景滤镜和空闲动画数量、启动导入模块数与耗时、空闲轮询指纹状态，以及系统支持时的进程峰值 RSS。一个隔离的 Python 进程会为每个入口重新导入包，整个探测限时 5 秒。测量失败不影响体检状态和退出码。默认命令和 Web API 均跳过这项检查。

`Lazy imports` 行的 `adapters` 是列出适配器时导入的内部模块数，`sqlite3=deferred` 表示这一步未加载 SQLite。对应的 JSON 字段是 `runtime_budget.startup_modules` 下的 `adapters_load` 和 `sqlite3_loaded`，无法测量时为 `null`。内置适配器先检查存储路径，再按需加载解析器。用 `atb sessions --adapter codex` 指定内置适配器还会跳过插件扫描。

`atb doctor`、`atb gc` 和 `atb export` 会批量查询本地分支。遇到仅大小写不同的分支名时，会让 Git 按给定拼写核实。若分支名无法按 UTF-8 解码，则放弃该批结果，改为逐个查询。

`atb gc` 一次查出已合并的分支，优先使用与标签同名的本地目标分支，并逐个检查工作树状态。移除工作树前，`atb gc --apply` 会重新检查本地修改，并确认待删除的分支仍已合入目标分支。清理外部工作树时，这些检查也会在删除 `--ignore-untracked` 指定的文件之前完成。

使用 Git 2.41 及以上版本时，`atb export` 和 `atb scan` 会批量统计领先和落后的提交数，旧版 Git 则逐个计算。导出时，进行中的任务共用一次目标分支查询。若差异或提交数查询失败，导出会重新核实任务分支的最新提交。扫描时，分离 HEAD 或分支已移动的工作树仍按最初记录的提交逐个计算，只有提交对及其顺序都相同时才复用合并基点。

真实输出（在 walkthrough 执行 `atb gc --apply` 之前运行）：

```text
OK    git: git 2.54 (>= 2.38)
OK    config: config loaded (target=main, worktree_root=/tmp/.../demo-repo-tasks)
OK    sheets: 2 task sheet(s) valid
OK    active: all 1 active task(s) healthy
WARN  leftovers: 1 done/dropped task(s) still have worktree or branch: T002 (hint: run: atb gc)
OK    orphans: no orphan worktrees under /tmp/.../demo-repo-tasks
```

`atb doctor` 完全只读，逐项检查 git ≥ 2.38、配置与父目录可写性、任务单解析与依赖、活跃任务 worktree/分支一致性、`done`/`dropped` 残留（复用 `gc`）、孤儿 worktree、`.gitignore` 安全性（含存在 runner 日志或 `[runners.*]` 配置时的 `.taskboard/agent-runs/` 忽略卫生检查）、`.taskboard/archive/` 目录完整性与归档数量、`[budgets.*]` 与 `[templates.*]` 配置合法性、已配置的 `[runners.<agent>]` 只读诊断（校验命令语法、占位符与引号，非法时报 `WARN` 并附修复提示；通过 `shutil.which` 严格只读检测可执行文件是否在 `PATH` 上——全部存在报 `OK`、缺失时报 `INFO` 以保持 CI 与 `--demo` 零告警零失败，未配置 runner 时静默跳过）、可选 git 钩子状态（`atb hooks`）以及本机各会话适配器。存在 `FAIL` 时退出码 1，否则 0。

### 10. 按时间线追溯任务历史（`atb log`）

即使 `atb gc --apply` 已经把任务分支和 worktree 删干净，`atb log` 依然能还原全过程：

```bash
atb log T002
```

真实输出：

```text
T002 Localize greeting [done]
2026-11-18 13:29  4e2baf9  todo → doing
2026-11-18 13:29  测试 exit 0（0.1s）
2026-11-18 13:29  2192ef1  doing → review
2026-11-18 13:29  e7d5acc  review → done
2026-11-18 13:29  已合并（621ccb1）
返工记录：0 条
```

加 `--verbose` 可附带每次测试输出的最后 5 行，加 `--json` 可输出结构化事件列表。

#### 任务备注（`atb note`）

agent 和协调者都可以给任务留简短状态，无需改任务单：

```bash
atb note T002 "测试已绿，等审"
atb note T002 @status.md --by coordinator
atb note T002              # 列出备注
atb note T002 --json --lang en
```

备注存放在看板根目录下的 `.taskboard/notes/<ID>.jsonl`。主工作树已配置协调看板时，所有关联工作树共用该看板的备注。否则，使用当前关联工作树的独立看板存放备注。`--by` 指定作者（默认取任务单的 `agent`）；`@FILE` 从 UTF-8 文件读正文。备注会出现在 `atb log` 时间线里，`atb review` 显示最近三条。

### 11. 看 CI 是不是真红（`atb ci`）

收到 GitHub "CI failed" 邮件时，很多时候并不是代码坏了，而是 hosted runner（尤其是 macOS）没分配到被取消，或者被同分支更新的运行取代。`atb ci` 完全只读，调用本机 `gh` 查询当前仓库（或 `--repo OWNER/NAME`）默认分支最近的 CI 运行，自动把每次运行分为 `ok`、`real-failure`、`runner-capacity`、`superseded`、`running`、`unknown`。

```bash
atb ci --limit 10
atb ci --repo LingXi-fur/tokens --limit 10 --json
```

真实输出：

```text
main 当前：绿
时间              工作流                      分支  触发          结论     分类
2026-12-10 06:08  CI Retry (Runner Capacity)  main  workflow_run  skipped  ok
2026-12-10 05:54  CI                          main  push          success  ok
2026-12-09 20:33  CI Retry (Runner Capacity)  main  workflow_run  skipped  ok
2026-12-09 20:26  CI Retry (Runner Capacity)  main  workflow_run  success  ok
2026-12-09 20:11  CI                          main  push          success  ok (rerun ×1, first: runner-capacity)
2026-12-09 20:03  CI Retry (Runner Capacity)  main  workflow_run  success  ok
2026-12-09 19:55  CI                          main  push          failure  real-failure [test (windows-latest, 3.13) / Run unit tests (TZ=UTC)]
2026-12-09 19:12  CI                          main  push          failure  runner-capacity
2026-12-09 18:54  CI                          main  push          failure  runner-capacity
2026-12-09 18:15  CI                          main  push          success  ok
```

- **顶部结论行**：按各 workflow 的最新一次运行汇总当前状态（`main 当前：绿` / `main 当前：红（真失败）` / `main 当前：红（仅 runner 容量）`）。
- **重跑标注**：同一次运行有多个 attempt 时显示最终分类，并标注 `(rerun ×N, first: <首次分类>)`，一眼看出之前的失败邮件能不能忽略。
- **混合失败判定**：只要有任何 job/step 真失败，即使同次运行里混有 runner 容量取消，也一律判为 `real-failure`，并列出最多 3 个失败的 `job / step`。
- **只读与出错提示**：绝不触发 rerun 或 cancel；未安装 `gh`、未登录、断网或不在 git 仓库且未给 `--repo` 时，给出清晰提示并以退出码 2 退出，不抛堆栈。

#### 核对 PR 提交

使用完整的 github.com 链接和本机 `gh` 账号。账号需要能读取该 PR 及其 Actions。

```bash
atb ci --pr https://github.com/OWNER/REPO/pull/42
atb ci --pr https://github.com/OWNER/REPO/pull/42 --limit 5 --json
```

每行对应 PR 当前提交上的一次工作流运行。重试归入同一行。同一提交上由其他事件触发的运行仍独立显示，一次重试成功不会掩盖另一个工作流的失败。可点原始运行核对作业详情。结果不覆盖分支保护、外部检查、模拟合并产生的其他提交和审批。

默认读取 10 次运行，可选 1–20。最多读取两次运行的作业历史，先查失败项，再查重试。还有名额时，核对只尝试过一次就取消的运行。发现失败作业时保留取消结论，另标「有失败记录」。历史不全或列表为空时无法断定通过。结束前再次核对 PR 的提交和状态。`--pr` 与 `--repo`、`--branch` 分开使用。

如需把 PR 关联到任务，可在任务单的 TOML 头部填写 `pr_url` 和可选的 `review_head`（40 位小写十六进制提交号）。[网页](console-interactions.md#核对-pr)也支持临时查询，链接不落盘。查询不会改动任务或重跑工作流。

---

## 状态机

以下是当前 `main` 的实际流转行为（`cmd_start`、`cmd_review`、`cmd_rework`、`cmd_done`；状态定义见 `sheet.py`，活跃状态见 `checks.py`）：

```mermaid
stateDiagram-v2
    [*] --> todo: atb new
    todo --> doing: atb start
    rework --> doing: atb start
    doing --> review: atb review
    rework --> review: atb review
    doing --> rework: atb rework
    review --> rework: atb rework
    rework --> rework: atb rework
    review --> done: atb done
    doing --> done: atb done --force
    todo --> dropped: manual status edit
    doing --> dropped: manual status edit
    review --> dropped: manual status edit
    rework --> dropped: manual status edit
    done --> [*]
    dropped --> [*]
```

说明：

- `atb check` 和 `atb prompt` 不改变任务单状态。
- `atb review` 会把 `doing` 或 `rework` 改为 `review`。
- `dropped` 是合法状态（放弃任务时可手动把任务单改成 `status = "dropped"`）。
- `done --merge` / `done --clean` 额外要求：主 worktree、当前处于目标分支、没有会被覆盖的未提交文件，有效测试命令非空时还需当前提交的测试通过记录。

## 命令速查

| 命令 | 用途 |
|---|---|
| `atb scan [--target REF] [--lang en\|zh] [--json] [--summary \| --html FILE] [--fail-on conflict\|overlap\|never]` | 无需初始化即可检查现有工作树。 |
| `atb init [--lang en\|zh] [--target B] [--test CMD] [--agent-rules [FILE]] [--hooks] [--json]` | 创建 `.taskboard/`（自动探测分支与测试命令），可选写入 `AGENTS.md`/`CLAUDE.md` 协作规则并一键安装 worktree 感知 git 钩子（`--hooks`）。 |
| `atb new ["标题"] (--agent X \| --like ID \| --template NAME \| --list-templates) [--from-issue REF] [--issue-repo OWNER/REPO] [--allow G]... [--deny G]... [--add-allow G]... [--add-deny G]... [--depends ID]... [--body @FILE\|-] [--copy-to DIR] [--dry-run] [--no-lint] [--json]` | 创建 `todo` 任务单（或用 `--list-templates` 列出 `[templates.<name>]` 模板）；`--from-issue REF`（`42`、`#42`、`owner/repo#42` 或 GitHub Issue URL，可选 `--issue-repo OWNER/REPO`）通过 `gh` 只读导入标题、背景链接与 `- [ ]` 验收项并写入 `issue`/`issue_url` 供 `atb pr` 自动生成 `Closes #N`；`--like ID` 与 `--template NAME`（互斥）可预填 agent/allow/deny/test/正文（`--add-allow`/`--add-deny` 追加，`--allow`/`--deny` 替换），`--dry-run` 只打印不落盘；`--body` 从 UTF-8 文件或 stdin 写入正文，`--copy-to DIR` 额外复制到 `DIR/ATB_TASK_<ID>.md`。创建后默认自动跑 `atb lint`，`--no-lint` 可关闭。 |
| `atb adopt WORKTREE --agent AGENT [--title TITLE] [--allow GLOB ...] [--deny GLOB ...] [--depends ID ...] [--dry-run] [--lang en\|zh] [--json]` | 预演或接管已有的关联工作树。 |
| `atb edit ID [--body @FILE\|-] [--title T] [--agent A] [--add-allow G] [--remove-allow G] [--add-deny G] [--remove-deny G] [--copy-to DIR]` | 不用手改 TOML 直接编辑任务单（增删选项可重复）。 |
| `atb list [--status S] [--json]` / `atb show ID [--json]` | 查看任务单。 |
| `atb start ID [--base REV] [--force] [--strict \| --no-lint] [--json]` | 创建/复用 worktree，状态改为 `doing`。 |
| `atb prompt ID [--lang zh\|en] [--copy] [--json]` | 输出完整交接文本（分支落后目标时加"开工前先运行 atb sync ID"）；`--copy` 复制到剪贴板并在任务历史里记录一条备注。 |
| `atb dispatch [--json] [--lang zh\|en] [--copy] [--strict \| --no-lint]` | 按窗口生成活跃任务转发清单（`--copy` 复制到剪贴板）。 |
| `atb watch [--interval S] [--timeout S] [--stall MIN] [--activity] [--loop] [--notify] [--notify-on LIST] [--lang zh\|en] [--json]` | 监听状态/提交/可审/测试失败/新增任务变化或 stall/activity 告警（`--loop` 持续监听并在 `--json` 下输出流式 NDJSON）；支持中英桌面通知（`--notify-on` 可选 `ready`/`review`/`stall`/`test_fail`/`activity`/`all`，默认 `ready`）。 |
| `atb check (ID \| --all) [--test] [--strict] [--isolate-home] [--format FORMAT] [--json]` | 范围检查单个任务或 `--all` 全部活跃任务；可选在隔离的临时 `HOME` 运行测试。 |
| `atb diff ID [FILE] [--stat] [--committed \| --uncommitted] [--no-color] [--max-lines N] [--json]` | 终端彩色 unified diff 或 `--stat` 汇总表，自动标注 `[ok]` / `[OUTSIDE]` / `[DENIED]` 范围徽章。 |
| `atb pr ID [--lang en\|zh] [--copy] [--out FILE] [--no-notes] [--json]` | 严格只读生成带验证证据的合并请求 Markdown 描述（自动剥离返工记录、为关联 Issue 任务单自动附加 `Closes #N`、阻塞时插入 `[!WARNING]`、按托管平台提示命令，绝不 push）。 |
| `atb hooks (install \| uninstall \| status \| run [pre-commit\|pre-push]) [--pre-commit-only] [--no-push-guard] [--append \| --force] [--json]` | 可选的 worktree 感知 git `pre-commit` 范围守卫与 `pre-push` 防误推钩子（主 worktree 零开销直通）。 |
| `atb report ID [--json] [--output FILE]` | 从任务单生成可填写的 Markdown 回报骨架，含范围检查与最近测试记录。 |
| `atb status [--json] [--stale]` | 看板指标、`DIRTY`、`IDLE`（卡住的 `doing` 任务带 `⚠` 和原因）、最近测试、`READY`（`ready`/`blockers`）、上游未推送状态；对落后目标的前三个任务给出 `atb sync` 建议；`--stale` 只列卡住的任务。 |
| `atb top [--interval SECONDS] [--lang en\|zh] [--once] [--stale-only] [--no-color]` | 纯标准库终端实时交互看板（严格只读；支持 `↑/↓`/`j/k` 选任务、`d`/`Enter` 任务详情面板（范围/依赖/Issue/测试/阻塞/备注）、`u` 实时 24h 每日站会摘要浮层、`s` 仅卡住、`r` 工作树雷达、`p` 暂停或恢复、`R`/`Space` 刷新一次、`l` 中/英、`?` 帮助、`Esc` 关闭浮层、`q`/`Ctrl-C` 退出；`--once` 或非 TTY 下优雅输出单帧快照）。 |
| `atb next [--agent NAME] [--json]` | 只读速览：待审、在做、可派三组任务，附各 agent 在做数量。 |
| `atb standup [--since SPEC] [--agent NAME] [--lang en\|zh] [--format text\|markdown] [--copy] [--json]` | 严格只读生成每日多 Agent 进展简报（汇总 `--since` 窗口内已交付、可合并、被阻塞、进行中/返工含卡住告警与最新备注、可派发 `todo` 及跨任务冲突），支持终端文本、可直接发 GitHub/Slack 的 Markdown（`--format markdown`、`--copy`）与 JSON。 |
| `atb conflicts [--json]` | 文件重叠、merge-tree 冲突和基线漂移。 |
| `atb review ID [--out FILE] [--lang zh\|en] [--json]` | 生成增强审查表或结构化 JSON（含 `ready`/`blockers`）；会把 `doing`/`rework` 变为 `review`。 |
| `atb review --peer (ID... \| --all-review) [--spec FILE] [--result FILE] [--out FILE] [--lang zh\|en]` | 只读：把多个任务打包成一份交叉审查单（merge-tree 冲突检查、提交数、路径、验收/规则要点），不改任何状态。 |
| `atb rework ID --note TEXT`（或 `@file`） | 打回并追加返工记录。 |
| `atb done ID [--merge] [--clean] [--reviewed FILE \| --force] [--push \| --no-push]` | 校验并收尾；`--merge` 用与 `review --json` 相同的 blocker 拒绝不 ready 的任务（`--force` 列出并忽略，或配置 `require_ready_for_done = false` 只警告）；`--reviewed FILE` 在互审结论判定可合并时允许 `doing`/`review` 收尾，其余 blocker 照常生效；可选清理与非强推。 |
| `atb sync (ID \| --all) [--rebase \| --merge] [--dry-run] [--json]` | 在单个或 `--all` 全部活跃任务 worktree 内同步目标分支（默认 `--rebase`；脏 worktree 拒绝、冲突自动 abort 复原、`--dry-run` 用 merge-tree 预测）。 |
| `atb run ID [--cmd TEMPLATE \| --preset NAME] [--start] [--check] [--lang zh\|en] [--timeout SECONDS] [--dry-run] [--json]` | 可选无头 Agent 启动器：在独立 worktree 执行并记录日志至 `.taskboard/agent-runs/`，可选自动跑 `check --test`。 |
| `atb run ID (--status \| --tail \| --cancel) [--json]` | 查看运行状态、日志或取消运行。用 `atb run --list-presets [--json]` 查看模板。 |
| `atb mcp [--repo PATH \| --demo] [--scan-only] [--read-only] [--print-config [CLIENT]]` | 输出客户端配置或启动 stdio MCP 服务。可仅开放两个扫描工具。 |
| `atb mcp (--install CLIENT \| --uninstall CLIENT) [--scope project\|user] [--target FILE] [--apply] [--json]` | 预览或写入客户端配置变更。 |
| `atb mcp-config [--format v1\|v2] [--repo PATH \| --demo] [--read-only] [--scan-only]` | 生成 OpenCode 客户端配置，默认为 v2。 |
| `atb stats [--since YYYY-MM-DD] [--agent NAME] [--json] [--lang zh\|en]` | 按 agent 汇总产出、返工率、周期与测试健康度。 |
| `atb sessions [--since SPEC] [--adapter NAME] [--redact] [--json] [--lang zh\|en]` | 只读观察本机 Antigravity / Claude Code / Cline & Roo Code / Codex / Cursor / Gemini CLI / OpenCode / Windsurf 会话并对应到任务。 |
| `atb gc [ID...] [--apply] [--include-unmerged] [--json]` / `atb gc --foreign [--repo PATH] [--target BRANCH] [--ignore-untracked PATTERN]... [--apply]` | 预览或安全清理 `done`/`dropped` 任务遗留的 worktree 和分支；`--foreign` 检查非 atb 创建的 worktree。 |
| `atb archive [ID ...] [--before DATE] [--older-than DAYS] [--keep-recent N] [--apply] [--list] [--restore ID] [--lang en\|zh] [--json]` | 默认 dry-run 预览：安全将符合条件的 `done`/`dropped` 任务单移入 `.taskboard/archive/`，支持 `--list` 查看归档与 `--restore ID` 恢复。 |
| `atb workspace (init [DIR ...] [--out FILE] [--max-depth N] [--force] \| status [--file FILE]) [--lang en\|zh] [--json]` | 自动扫描已初始化仓库生成 `workspace.toml`（`init`），并输出跨仓库汇总表与按优先级排序的待处理队列（`status`）。 |
| `atb doctor [--perf] [--json]` | 一次性只读环境体检（含模板配置、已配置 `[runners.*]` 语法校验与 `PATH` 可用性检测、git 钩子、`.taskboard/agent-runs/` `.gitignore` 卫生、`.taskboard/archive/` 目录完整性及每个会话 adapter 状态）。 |
| `atb lint [ID ...] [--format FORMAT] [--json]` | 只读检查任务单（默认检查所有 `todo` 任务单）：编号写错、allow 路径不存在、规则段文件不在 allow 内、allow/deny 重叠、缺少验收项、依赖不存在、allow 为空。有 `error` 时退出 1，否则 0。 |
| `atb log ID [--json] [--verbose]` | 按时间顺序查看单任务状态变迁、返工、测试和合并记录。 |
| `atb note ID [TEXT\|@FILE] [--by NAME] [--json] [--lang zh\|en]` | 追加一条简短任务备注；省略 TEXT 则列出备注；备注出现在 `atb log` 时间线，`atb review` 显示最近三条。 |
| `atb export --json [--since YYYY-MM-DD] [--max-days N] [--no-cache]` | 带 schema 版本的只读 JSON 导出：任务、原生 agent 会话 ID 与 token 用量（见 `docs/export.zh-CN.md`）。 |
| `atb board (--html FILE \| --out FILE) [--stall MINUTES] [--lang zh\|en]` | 导出单文件静态 HTML 看板（默认 `zh`，卡住阈值默认 `120` 分钟）。 |
| `atb serve [--port 8766] [--host 127.0.0.1] [--poll SECONDS] [--open] [--demo] [--workspace FILE] [--read-only] [--observe] [--redact] [--enable-antigravity] [--low-resource]` | 启动本地交互控制台（液态玻璃顶栏含 SSE 实时连接胶囊、门禁看板拖拽、`+ 新建任务` GitHub Issue 快速导入、Linear/Raycast 键盘导航 `j`/`k`/`Enter`/`a`/`p`/`⌘K`/`/`/`v`/`n`/`s`/`c`/`t`/`?`/`Esc`、只读磨砂液态玻璃 PR 描述预览弹窗 `p`、零活跃/全完成液态玻璃空态主卡片、归档管理弹窗、一键批量检查与同步预演、抽屉内安全配置化 Runner 预演/启动与「运行中…」实时状态、可点击 GitHub Issue 卡片、按 `s` / `⌘K` 打开每日站会摘要弹窗、内联 Diff、依赖 DAG、升级版 `--demo` 演示仓库、窄屏响应式布局）和 JSON API v1（只用标准库，无 CDN）；`--observe` 只显示本机 agent 会话；`--redact` 完全隐藏会话消息摘要。 |
| `atb ci --pr URL [--limit N] [--json] [--lang zh\|en]` | 只读核对 PR 当前提交上的 GitHub Actions。 |
| `atb ci [--repo OWNER/NAME] [--branch NAME] [--limit N] [--json] [--lang zh\|en]` | 只读查询本机 `gh` 的近期 CI 运行，区分 `real-failure`（列最多 3 个失败 job/step）、`runner-capacity`、`superseded`、`running`、`ok`、`unknown` 并标注 rerun 首次结果。 |
| `atb completion zsh\|bash\|fish\|powershell` | 动态生成命令行补全脚本（支持实时任务号补全）。 |

所有命令均支持 `--help`。用 `atb --version` 查看已安装的版本。

## 正文、ready 门禁、统计、同步、会话与控制台

- **不用手改正文。** `atb new "修登录" --agent opencode --body @task.md`
  （或 `--body -` 从 stdin）一步写入 Markdown 正文；写入时会规范化为
  `+++` 后恰好一个空行、文件以单个换行结尾。`atb edit T001 --body
  @new.md --add-allow "tests/**" --remove-deny "docs/**" --title "新标题"`
  不碰 TOML 就能改元数据和范围；`done`/`dropped` 任务拒绝编辑。
  `--copy-to DIR`（`new`/`edit` 都支持）把任务单复制一份到
  `DIR/ATB_TASK_<ID>.md`，方便只能打开一个目录的编辑器；目录必须已存在。
- **照已有任务单新建。** `atb new "修复登出" --like T001` 从 T001 复制
  `agent`、`allow`、`deny`、`test` 和正文前言；`--allow`/`--deny` 整体替换
  复制来的列表，`--add-allow`/`--add-deny` 在其上追加。`--dry-run` 只打印
  完整任务单不落盘，`--no-lint` 跳过自动 `atb lint`。`init`、`new`、`list`、
  `show`、`start` 也都支持 `--json`，便于脚本调用。
- **`done --merge` 有门禁。** 与 `review --json` 完全同一套判定（越界、
  未提交、测试未过或缺失、合并冲突、doctor FAIL），有 blocker 就逐条
  列出并拒绝。有效命令为 `test = ""` 时跳过测试门禁。`--force` 照常合并并打印
  "已忽略的 blocker" 清单（仍保留允许完成 `doing` 任务的原语义）。
  `--reviewed FILE`（与 `--force` 互斥）读取互审结论 Markdown：该任务小节
  （如 `## T052：…`）的结论行写明可合并（如 `- **结论**：已小修可合并` 或
  `- **Verdict**: mergeable`，且没有要求返工）时，允许 `doing` 或 `review`
  任务收尾，并在任务单记录 `reviewed = "FILE#<审后提交>"`（结论未写审后提交时只记 `FILE`）；其余 blocker 照常生效。
  `config.toml` 设 `require_ready_for_done = false` 则只警告不拒绝。
- **`atb stats`** 回答"下一单给谁"：按 agent 显示完成/放弃/进行中、至少
  返工一次的任务占比、start→done 周期中位/P90、等待审查中位、最近一次
  测试失败率。缺历史的任务不计入周期，底部注明个数。
- **`atb sync T001`** 在任务 worktree 内更新任务分支：默认 rebase 到目标
  （`--merge` 改为合并）、有未提交改动时拒绝、冲突时自动 `--abort` 恢复
  原状并列出冲突文件、`--dry-run` 用 `git merge-tree` 预测。分支已在远端
  时只提醒 agent 自己执行 `git push --force-with-lease`，atb 从不推送它。
- **`atb sessions`** 只读观察本机已安装的 **8 款内置 Agent 适配器**：Antigravity（`ATB_ANTIGRAVITY_DIR`）、Claude Code（`ATB_CLAUDE_HOME`）、Cline / Roo Code（`cline`，读取 VS Code/Cursor/Windsurf 的 `User/globalStorage/{saoudrizwan.claude-dev,rooveterinaryinc.roo-cline}/tasks/`，支持 `ATB_CLINE_HOME` 覆盖）、Codex（`ATB_CODEX_HOME`）、Cursor（`ATB_CURSOR_HOME`）、Gemini CLI（`ATB_GEMINI_HOME`）、OpenCode（`ATB_OPENCODE_HOME`）与 Windsurf（`windsurf`，读取 `~/.codeium/windsurf/cascade/` 与 `Windsurf/User/workspaceStorage/*/state.vscdb`，支持 `ATB_WINDSURF_HOME` 覆盖），其他工具经 `agent_taskboard.adapters` 入口点注册。会话按工作目录或分支对应到任务，其余为自由会话。大的 JSONL 只读头尾，SQLite 存储（OpenCode、Antigravity、Cursor、Windsurf）均以严格只读模式（`mode=ro`）打开，不影响正在运行的应用。Antigravity 不记录工作目录，只能靠工具调用里的文件路径和任务时间窗口判断某一段属于哪个任务。`--redact` 完全隐藏消息摘要。
- **`atb serve`** 启动本地控制台（<http://127.0.0.1:8766>）：汇总条、按
  agent 的今日泳道、带证据标签的任务详情，SSE 实时刷新——纯标准库 Python
  加原生 JS/CSS，完全离线。加 `--redact` 会在 `/api/v1/sessions` 中完全隐藏
  会话消息摘要（与 `atb sessions --redact` 一致）；如需用 `--host` 绑定局域网
  地址，请填写实际网卡 IP 或主机名而非 `0.0.0.0`，以便远端请求的 `Host` 头匹
  配白名单。JSON API v1 契约见 `docs/api.md`。
- **`atb export --json`** 输出带 schema 版本的只读 JSON，供其他工具读取任务、
  原生 agent 会话 ID 和 token 用量（必须带 `--json`）。`--since YYYY-MM-DD`
  只保留最近活动在该本地日期及之后的任务，`--max-days N` 只扫描最近 N 天
  活跃的会话，`--no-cache` 让本次导出绕过解析缓存。字段说明见
  `docs/export.zh-CN.md`。
- OpenCode 从最新消息往前查找，仅在消息内没有正文时查询文本片段。本地缓存按会话
  保存最后一条消息的摘要、角色和按需读取的事件。数据库或预写日志（WAL）变化后
  会重新核验缓存。设置 `ATB_NO_CACHE=1` 可让所有命令停用缓存读写。

## 命令补全

`atb completion zsh|bash|fish|powershell` 直接从当前 CLI 解析器动态生成补全脚本，新增子命令和选项会自动同步，无需手工维护。

任务号参数（例如 `T047`）会实时读取 `.taskboard/tasks/` 下任务单的头部元数据（不跑 git、不扫描会话），并按子命令过滤：

- `atb start <Tab>` 只补全 `todo` 状态的任务；
- `atb review <Tab>`、`atb done <Tab>` 优先补全 `review` 和 `doing` 状态的任务（没有时回退到全部任务）；
- `atb show <Tab>`、`atb log <Tab>` 补全全部任务；
- 在 **zsh** 和 **fish** 中，每个任务号旁边会带上任务标题作为说明。

### zsh

方式一：在 `~/.zshrc`（`compinit` 之后）动态加载：

```zsh
autoload -Uz compinit && compinit
eval "$(atb completion zsh)"
```

方式二：保存为 `$fpath` 目录中的 `_atb` 文件（升级 `atb` 后重新生成即可）：

```zsh
mkdir -p ~/.zsh/completions
atb completion zsh > ~/.zsh/completions/_atb
# 在 ~/.zshrc 的 compinit 之前确保该目录位于 fpath 中：
# fpath=(~/.zsh/completions $fpath)
# autoload -Uz compinit && compinit
```

### bash

方式一：加入 `~/.bashrc`（macOS 登录 shell 可加入 `~/.bash_profile`）：

```bash
eval "$(atb completion bash)"
```

方式二：写入用户级 `bash-completion` 目录：

```bash
mkdir -p ~/.local/share/bash-completion/completions
atb completion bash > ~/.local/share/bash-completion/completions/atb
```

### fish

写入 Fish 的补全目录（新打开的终端自动生效）：

```fish
mkdir -p ~/.config/fish/completions
atb completion fish > ~/.config/fish/completions/atb.fish
```

### PowerShell

在 PowerShell 中保存并加载补全脚本。任务号按字面前缀匹配。

```powershell
atb completion powershell | Set-Content -Encoding utf8 ./atb-completion.ps1
. ./atb-completion.ps1
```

## 派单前检查任务单（`atb lint`）

新开的 agent 窗口没有历史上下文，完全按任务单做事；如果前言里的编号抄错、要改的文件漏在 `allow` 外、或 `allow` 与 `deny` 互相打架，agent 只能越界或停工。`atb lint` 是只读检查命令，用于在派单前把这些错误提前拦下来：

```bash
atb lint              # 检查所有 todo 状态的任务单
atb lint T048 T057    # 检查指定任务单（不限状态）
atb lint --json       # 输出结构化 JSON
```

- **输出格式**：每条问题占一行，格式为 `<级别> <ID> <规则名>: <说明>`（级别为 `error` 或 `warn`）。全部通过时打印 `ok: N task(s) checked, 0 error(s), 0 warning(s)`。
- **退出码**：存在任意 `error` 时退出码为 `1`；只有 `warn` 或全部通过时退出码为 `0`。
- **接入 `atb new`**：`atb new` 建完任务单后会自动对新单跑一遍 lint，有发现时打印到 `stderr`，不阻止创建（退出码仍为 `0`）。传入 `--no-lint` 可关闭。

### 规则一览

| 规则名 | 级别 | 检查内容 | 例子 |
|---|---|---|---|
| `id-mismatch` | `error` | 正文里的 `atb start`、`check`、`atb prompt`、`worktree .../ID`、`cd .../ID` 等命令中出现的任务编号必须等于本单 ID。 | `T057` 的前言里误写了 `atb start T056` 或 `cd .../agent-taskboard-tasks/T056`。 |
| `allow-missing-path` | `warn` | `allow` 里的非通配路径在 `base`（未设置 `base` 时用当前 `HEAD`）里不存在。如果正文里写了"新文件"或"新建"并提到这个路径，则不报。 | `allow = ["src/typo.py"]`，该文件在 `HEAD` 里不存在且正文未注明为新文件。 |
| `body-path-not-allowed` | `warn` | 正文 `## 规则`（或 `## Rules`）小节及"只改以下文件"中列出的反引号路径，不被当前 `allow`/`deny` 覆盖（直接复用 `scope.classify` / `scope.match`，跳过"不改/不要改"等禁止条款）。 | `## 规则` 写了 `` `docs/release.md` ``，但 `allow` 只有 `["src/**"]`。 |
| `allow-deny-overlap` | `error` | `allow` 中的条目被 `deny` 命中（复用 `scope.match`，或与 `deny` 相同）。用更窄的 `deny` 从更宽的 `allow` 通配符里挖洞（如 `allow = ["src/**"]`、`deny = ["src/secret.py"]`）属于 `deny` 优先的正常用法，不报错。 | `allow = ["CHANGELOG.md"]` 同时 `deny = ["CHANGELOG.md"]`，或 `allow = ["docs/guide.md"]` 同时 `deny = ["docs/**"]`。 |
| `no-acceptance` | `warn` | 正文缺少"验收"（或 `Acceptance`）小节，或小节内没有任何非空的 `- [ ]` 复选框或列表项。 | `## 验收` 里只写了散文，或只留着空的 `- [ ] ` 占位符。 |
| `depends-missing` | `error` | `depends` 中列出的任务编号在 `.taskboard/tasks/` 下不存在。 | `depends = ["T999"]` 但 `T999.md` 不存在。 |
| `empty-allow` | `warn` | `allow` 为空（未限制可改路径）。 | `allow = []`。 |

示例输出：

```text
error T058 id-mismatch: body references T057 instead of T058 (atb start T057)
warn T058 body-path-not-allowed: `docs/api.md` is not allowed by scope (outside)
```

## 交互式本地控制台、演示与多仓库工作区（`atb serve`）

任务总数旁的[协作台](console-interactions.md#协作台)能跨负责人查看前置关系，解释哪一项需要先协调，并提供交接预览。请点开任务详情核对审查条件。本地检查就绪时，前置任务和远端 CI 仍可能未完成。

在笔记本上可用 `atb serve --low-resource --open`。任务、备注和 Git 冲突仍会同步。打开任务总数旁的「低占用模式」开关可切换当前标签页的设置。

用 `--low-resource` 启动后，服务会先检查小型干净工作树是否变化，减少所有标签页重复执行的 `git status`。网页开关控制当前页的分析读取。[动效](console-interactions.md#动效与反馈)可单独设置。低占用模式下，打开新建任务时再读模板，打开新建或详情时再读 Agent 运行配置。审查与写入始终核对仓库当前状态。

完成数没变时，可以点任务总数旁的「最新备注」，打开最近有备注的活跃任务。可写且未脱敏的看板收到新备注后只更新对应的卡片，详情里的草稿会保留。

低占用模式暂停会话分析、空闲提醒、用量与预算、统计和时间线的自动读取。关掉开关后恢复分析。设置保存在当前标签页中，不更改仓库配置。主动执行站会等命令仍可能读取相关数据。仅观察会话的 `--observe` 模式不支持此开关。

默认模式和低占用模式都只在操作时播放界面动效。开启高对比度或系统「减少动态效果」后，数字和卡片直接显示最终状态。服务器按浏览器支持情况压缩资源，对脚本、样式和翻译分别校验。未变化的文件可返回 `304`。入口页和 API 响应不缓存。

无论使用哪种模式，隐藏实时页面都会关闭事件连接并暂停定时刷新。回到前台时会重新读取看板并保留未发送的备注。任务单和备注仍按 `--poll` 间隔检查。Git 没有变化时会降低探测频率，单独修改工作树可能稍晚出现。点击实时状态即可立即读取。

在 GitHub 的 **Actions → CI → Run workflow** 选择功能分支即可运行 [scripts/bench_board.py](../scripts/bench_board.py)。如需同机对照，在 `compare_commit` 填入兼容旧版的 40 位祖先提交 SHA。`board-cost` 使用 80 个模拟任务、3 个空闲标签页和多语言日志，每项接口耗时取 5 次读取的中位数。`tested-console` 保留本次测试的 `atb.pyz` 和测量 JSON 三天。CPU 用时和读取日志时的内存分配峰值仅代表该云端测试环境。完整套件另行运行。

按 `t` 在深色、柔光浅色和跟随系统三种主题之间切换。高对比度模式请使用 `?theme=contrast`。

```bash
atb serve --open                       # 启动本地交互式控制台并自动打开浏览器
atb serve --demo --open                # 零配置体验临时演示仓库（退出自动清理）
atb serve --workspace ~/.config/atb/workspace.toml --open
atb serve --read-only                  # 关闭写操作接口（纯只读控制台）
```

### 工作树雷达与交接工作台（Worktree Radar & Handoff Studio）

点击 Web 控制台顶栏的雷达按钮，按 `r`，或通过 `⌘K` 命令面板打开。

1. 逐个文件查看各工作树改动的重叠行区间，同时查看 Git 对合并冲突的判断。
2. 打开交接面板，选择共同复核或指定一个工作树牵头，再选择中文或英文。控制台会先核验扫描结果，再展示可复制的简报。若结果已过期，请重新扫描。系统不会自动发送消息。
3. 对于符合条件且尚未纳入看板的工作树，先预览分支和建议的修改范围，再一键接管，创建 `doing` 任务并保留本地改动。

`--read-only` 下可以扫描和复制简报。接管需要可写看板。`--observe` 模式不提供雷达。

### 健康检查与 MCP 配置工作台（Health & MCP Setup Studio）

点击 Web 控制台顶栏的健康检查按钮，按 `d`，或在 `⌘K` 命令面板中打开工作台。
先查看 `atb doctor` 的仓库诊断和 8 个 AI 会话适配器的状态，再选择 Claude Code、Codex、Cursor、OpenCode v1/v2 或 Antigravity，一键复制 MCP 客户端配置。
工作台在 `--read-only` 和 `--demo` 模式下均可使用，不会改写客户端文件。

### 实时进度和任务来源

[看板操作说明](console-interactions.md#中文操作说明)介绍了快捷键、表格筛选、触屏操作和本地文件预览。

在已初始化的仓库里用 `atb serve --poll 1 --open` 启动。在另一个终端执行 `atb note T001 "接口测试已通过"`，把编号换成自己的活跃任务。任务单和最近备注会先显示，Git 和会话检查随后补上。顶部时间是最近一次完整读取成功的时间。断线后保留现有数据并自动重试，点击时间也可以手动同步。

总数按任务单统计。新建一张待办任务会增加总数，完成数保持不变。提交代码不会自动建单或改变任务状态。点击总数可查看未关联的工作树数量。用 `atb scan --lines` 检查这些工作树。离线 HTML 只保留生成时的结果。

要让同事在本机查看关联的 PR，可在任务单头部设置 `pr_url = "https://github.com/owner/repo/pull/123"`。详情页会显示链接，服务不会访问 GitHub 推断合并状态。

在已登录本机 Antigravity 的环境，运行 `atb serve --enable-antigravity --open` 为当前单仓库会话启用 `agy`。只允许本机回环地址上的可写服务，保留已有同名配置。新建任务时选择 **Antigravity (agy)**。在详情中点击**预演命令**，展开查看交接文本。预览仅在本机生成，编辑后请重新预览。点击**运行 Agent** 才会读取最新任务单并派发。

- 在本机回环地址（`127.0.0.1`、`localhost`、`[::1]`）上，从主工作树启动的 `atb serve` 默认启用带一次性 CSRF Token 防护的交互操作（新建/编辑任务单——其中 `+ 新建任务` 弹窗内置 **GitHub Issue 快速导入栏**，输入 `#42`、`owner/repo#42` 或完整 Issue URL，调用只读 `POST /api/v1/issues/preview` / `gh issue view` 自动回填建议标题、背景/验收项并持久化已校验的 `issue`/`issue_url` 供 `atb pr` 自动追加 `Closes #N`，在 `--demo`/`--read-only` 下自动隐藏——开工建 worktree、同步目标分支与预演、运行 `check --test`、追加备注、提交审查、打回返工、本地 `done --merge`——绝不自动 push）。传入 `--read-only` 可关闭写接口；绑定非本机 `--host` 时会强制进入 `--read-only`，从关联 worktree 启动时也会自动进入只读模式（如需执行写操作或本地合并，请从主工作树启动）。
- **带工程门禁的看板拖拽（Guarded Kanban Drag-and-Drop）**：在可写看板视图中，直接拖拽任务卡片即可触发合法状态流转：`todo → doing` 自动开工建 worktree、`rework → doing` 恢复 worktree、`doing`/`rework → review` 提交审查、`doing`/`review → rework` 弹出必填返工意见弹窗（下次交接自动置顶）、`review → done` 弹出合并确认框并实时刷新就绪状态/阻塞项，确认后仅在本地 `--no-ff` 合并到目标分支（绝不 push）。非法拖拽（如从 `done` 拖出、跳过 `review` 直接合并、已开工退回 `todo`）会被自动拦截并弹出原因 Toast。
- 控制台配备悬浮液态玻璃顶栏与 **SSE 实时连接指示胶囊**（已连接 `/api/v1/stream` 时呈翡翠绿发光圆点，重连中为琥珀色）、列表、五列看板和可排序表格、激活态筛选汇总条（显示 `显示 X / 共 Y` 与一键重置）、看板与列表卡片上的前置依赖数徽章、任务抽屉内嵌可点击展开的 unified git diff 阅读器（逐文件标注 `范围内` / `超出范围` / `禁止路径` 范围徽章）、任务抽屉内点击即复制分支名卡片与**可点击的「关联 Issue」磨砂玻璃卡片**（严格校验仅允许 `https://github.com/<owner>/<repo>/issues/<n>` 安全链接并在新标签页以 `rel="noopener noreferrer"` 打开，非法/不安全 URL 自动清洗为 `null`）、只读磨砂液态玻璃 **PR 描述预览弹窗**（在详情抽屉内点击「PR 描述」或按 `p`，由 `GET /api/v1/tasks/{id}/pr?lang=en|zh` 驱动——内置实时「可合并 / 需处理」状态胶囊、可选 `Closes #N` 徽章、EN/中文 实时切换、阻塞项汇总、可复制的建议 PR 标题、完整可滚动 Markdown 预览、可复制 `gh pr create` 命令栏及一键「复制 Markdown」+「复制 gh 命令」按钮；严格只读，绝不推送或创建 PR）、纯 SVG 依赖关系图（DAG）、按 Agent 效能分析表、**每日站会摘要弹窗**（点击顶栏「站会摘要」按钮、按 `s` 键或在 `⌘K` 中运行「打开每日站会摘要」，支持 `12h`/`24h`/`3d`/`7d` 窗口切换、KPI 概览条、Markdown 预览与一键复制 Markdown）、**任务单归档管理液态玻璃弹窗**（点击顶栏「归档」按钮、按 `a` 键或 `⌘K` → 「打开归档管理」，可预览可归档/被跳过的已完成任务、通过 `POST /api/v1/archive` 一键归档，并通过 `POST /api/v1/archive/restore` 一键恢复）、**一键批量操作**（**批量检查** `POST /api/v1/batch/check` 与只读**同步预演** `GET /api/v1/batch/sync-preview`，工具栏与 `⌘K` 均支持触发）、窄屏响应式布局优化（`<= 720px`）以及 **Linear/Raycast 键盘优先导航**：三种任务视图均支持 `j`/`k` + `Enter` 移动聚焦并打开任务详情抽屉，`a` 打开归档管理，详情抽屉内按 `p` 打开只读液态玻璃 PR 描述预览弹窗、按 `c` 复制交接文本，配合 `⌘K` / `Ctrl+K`（命令面板）、`/`（搜索）、`v`（轮换列表、看板、表格）、`n`（新建任务）、`s`（每日站会摘要）、`t`（切换主题）、随中英切换实时刷新的 `?` 快捷键帮助与 `Esc`（关闭抽屉或弹窗）。
- **零活跃 / 全部完成优雅空状态**：当仓库没有活跃任务（全部任务已完成，或全新空看板）时，看板居中呈现 Apple 液态玻璃主卡片，全部完成态提供一键「新建任务」「展开已完成 (N)」「归档管理」按钮，空仓库态提供「创建第一个任务」按钮与可一键复制的 `atb new --from-issue` 快捷命令提示。
- **运行器控制**。在任务抽屉里预演或启动已配置的运行器，也可通过 `--enable-antigravity` 启用本地预设。向 `POST /api/v1/tasks/{id}/run` 传入 `cmd`、`command`、`cmd_override`、`preset` 或 `protocol` 会返回 400。演示模式只允许预演，同一任务重复启动返回 409。用 `GET /api/v1/tasks/{id}/run-log` 查询运行状态，用 `POST /api/v1/tasks/{id}/run/cancel` 停止运行。
- **任务编辑**。HTTP 和 MCP 在创建或编辑时都拒绝 `test` 字段。HTTP 编辑可传入 `expected_revision`。收到 409 版本冲突时，请重新读取任务单，核对其他人的修改后再提交。
- 若指定端口已被占用，`atb serve` 会给出清晰错误提示（`cannot listen on ... try --port <other>`）并以退出码 2 干净退出，不再输出 Python 堆栈。
- `--open` 在服务就绪后自动用系统默认浏览器打开控制台。
- `--demo` 创建一个完全隔离的临时演示仓库，内置全状态任务、依赖链路、卡住告警、越界阻塞、`git merge-tree` 真实冲突、已配置的 `[runners.*]` 安全命令预演（`dry_run: true`，阻断实跑）、`T002` 的 GitHub Issue `#42` → PR 自动附加 `Closes #42` 桥接演示、归档管理中同时包含可安全归档的 `T007` 与受前置依赖保护的 `T001`，以及隔离演示会话，退出后自动清理。
- `--workspace FILE` 读取 TOML 工作区配置（`[[repos]]` 的 `name` 与 `path`），在顶部展示各仓库的告警芯片（冲突、卡住、被阻塞、可合并）以及可点击的**跨仓库待处理队列**（按 `冲突 → 卡住 → 被阻塞 → 可合并` 排序，点击直接切换仓库并打开对应任务详情抽屉）。

## 每日多 Agent 站会摘要（`atb standup`）

多 Agent 并行推进一天或一个迭代后，运行 `atb standup` 以严格只读方式一键汇总已交付任务、可合并审查、被阻塞项、进行中/返工任务（附卡住告警与最新备注）、无阻塞待派发队列以及跨任务冲突：

```bash
atb standup                                     # 终端简报（默认最近 24h，英文）
atb standup --since 3d --lang zh                # 最近 3 天中文简报
atb standup --format markdown --lang zh --copy  # 生成 GitHub/Slack Markdown 并复制到剪贴板
atb standup --agent claude --since 12h --json   # 按单个 Agent 过滤并输出结构化 JSON
```

- `atb done` 会记录 `done_at`。站会依次采用 `done_at` 或 `completed_at`、最近一次转为 `done` 的时间、匹配的合并提交时间、任务单修改时间，最后才用创建时间。
- **选项说明**：
  - `--since SPEC` — 统计已交付（`done`）任务的时间窗口，支持 `12h`、`24h`、`3d`、`7d`、`YYYY-MM-DD` 或 ISO-8601 时间戳（默认 `24h`）。
  - `--agent NAME` — 仅统计指定 Agent 负责的任务。
  - `--lang en|zh` — 输出语言（默认 `en`）。
  - `--format text|markdown` — 输出紧凑终端文本（默认 `text`）或可直接粘贴到 GitHub/Slack 的 Markdown（`markdown`）。
  - `--copy` — 将渲染后的简报复制到系统剪贴板（无剪贴板工具时在 stderr 温和提示并照常输出）。
  - `--json` — 输出结构化 JSON（包含 `window`、`summary`、`shipped`、`ready`、`blocked`、`in_progress`、`up_next`、`waiting_on_deps`、`conflicts` 及渲染好的 `markdown`/`text`）。
- **同步支持 Web 控制台、HTTP API 与 MCP**：在 `atb serve` 中按 `s` 或通过 `⌘K` 打开每日站会摘要弹窗（支持 `12h`/`24h`/`3d`/`7d` 窗口切换与一键复制 Markdown）；也可请求 `GET /api/v1/standup?since=24h&lang=zh&agent=...`，或通过 MCP 工具 `atb_standup` 与资源 `atb://standup` 读取。

## 终端实时交互看板（`atb top`）

如果你希望全程留在终端里监控多 Agent 进度，无需打开浏览器，`atb top` 基于纯 Python 标准库（ANSI 转义序列 + POSIX `termios` / Windows `msvcrt`）提供严格只读的实时交互终端看板：

```bash
atb top                                # 启动实时交互看板（默认每 2 秒检查变化）
atb top --interval 1.5 --lang zh       # 中文界面，每 1.5 秒检查变化
atb top --stale-only                   # 仅显示卡住的 doing/rework 任务
atb top --once --no-color              # 输出单帧无色快照后立即退出（适合脚本与 CI）
```

每次定时检查看板配置、任务单、备注、事件、`.taskboard/runs/` 中的测试记录、`.taskboard/agent-runs/` 中的运行日志和 Git 元数据，包括关联工作树的索引。受监控的看板子目录中有超过 512 个条目，或关联工作树超过 128 个时，每次检查都会刷新。没有变化时，看板会跳过 Git 调用和当前浮层的数据采集。只有画面内容或终端尺寸变化时才会重绘。雷达和站会模块在打开相应浮层时才加载。

未暂存的修改有时不会改变索引。为捕获这类变化，看板每隔 15 个检查周期或 30 秒做一次完整刷新，取较长者。需要立即核对时可按 `R`。

- **交互快捷键**：
  - `↑` / `↓` 或 `j` / `k` — 上下选中任务，底部详情栏实时展示分支、阻塞代码、卡住原因与最近备注（打开任务详情面板期间同样可用于切换上下任务）
  - `d` / `Enter` — 显示或关闭完整**任务详情面板**（展示 `allow`/`deny` 范围、前置依赖 `depends`、关联 Issue、测试状态/耗时/命令、阻塞项/提醒/卡住原因与最近最多 3 条进度备注）
  - `u` — 显示或关闭实时 **24h 每日站会摘要**浮层（按 `l` 切换中英文）
  - `s` — 切换「仅显示卡住」过滤（同 `--stale-only`）
  - `r` — 打开**工作树雷达（Worktree Radar）**浮层，实时查看 Git 冲突、重叠行和可接管的工作树
  - `p` / `P` — 暂停或恢复自动检查。显示「已暂停」时仍可选择任务、筛选和打开浮层。
  - `R` / `Space` — 立即刷新一次看板及当前打开的站会摘要或雷达，保持原有暂停状态
  - `l` — 切换中文 / English 并刷新一次任务提示，暂停时也可用
  - `?` — 显示或关闭快捷键帮助浮层
  - `Esc` — 关闭当前打开的浮层（任务详情、每日站会摘要、工作树雷达或帮助）
  - `q` / `Ctrl-C` — 干净恢复终端屏幕与光标后退出
- **非 TTY 优雅降级**：传入 `--once` 或在非 TTY / 管道环境中运行时，自动输出一帧整洁快照并以退出码 0 退出（遵循 `--no-color` 与 `NO_COLOR`）。

## 安全归档已完成任务（`atb archive`）

长期演进的仓库会在 `.taskboard/tasks/` 下积累大量已完成任务单。`atb archive` 可以把符合条件的 `done`/`dropped` 任务单安全移入 `.taskboard/archive/`，保持活跃目录清爽高速：

```bash
atb archive                                         # 默认 dry-run 预览所有可归档的 done/dropped 任务
atb archive --older-than 30 --keep-recent 10        # 预览 30 天前的已完成任务，同时保留最新 10 个
atb archive --before 2026-06-01 --apply             # 归档 2026-06-01 之前创建的已完成任务
atb archive T001 T002 --apply --lang zh             # 归档指定的已完成任务
atb archive --list [--json]                         # 查看 .taskboard/archive/ 中已归档的任务单
atb archive --restore T001 [--json]                 # 将已归档任务单恢复回 .taskboard/tasks/
```

- **默认只预览（dry-run）**：不传 `--apply` 绝不创建目录或移动文件；即使传入 `--apply` 也只在本地移动文件，绝不自动 `git commit` 或 `git push`。
- **三重安全护栏**（不符合条件的任务会被安全跳过并说明原因）：
  1. 仅允许归档 `done`/`dropped` 任务——活跃任务（`todo`/`doing`/`review`/`rework`）一律拒绝。
  2. 仍存在残留 worktree 或本地 git 分支的任务一律拒绝（提示先运行 `atb gc --apply`）。
  3. 仍被任意未完成任务的 `depends` 引用的任务一律拒绝。
- **编号永不冲突**：`atb new`（`next_id`）分配新编号时会同时扫描 `.taskboard/tasks/` 与 `.taskboard/archive/`，因此新建任务不会复用已归档编号，`--restore ID` 恢复时也不会发生文件名冲突。

## 多仓库工作区指挥中心（`atb workspace`）

用一条 CLI 命令或单个 Web 控制台统一纳管本机多个已初始化的 `atb` 仓库：

```bash
# 自动扫描 ~/code 下的已初始化仓库并写入 ~/.config/atb/workspace.toml
atb workspace init ~/code
atb workspace init ~/code ~/work --max-depth 3 --out ./workspace.toml --force
atb workspace init ~/code --out -                   # 将生成的 TOML 直接打印到标准输出

# 查看跨仓库健康总览与按优先级排序的待处理队列
atb workspace status
atb workspace status --file ./workspace.toml --lang zh
atb workspace status --json
```

- **`atb workspace init [DIR ...]`**：从指定目录（默认当前目录）向下扫描至 `--max-depth` 层（默认 `2`），自动发现含 `.taskboard/config.toml` 的仓库，跳过 `.git`、`node_modules`、`.venv`、`venv`、`__pycache__`、linked git worktree 与软链接子目录；重名目录自动追加 `-2`、`-3` 去重。目标文件已存在时默认拒绝覆盖（需显式 `--force`）；`--out -` 直接将合法 TOML 打印到 stdout。
- **`atb workspace status [--file FILE]`**：读取 `--file`（默认 `~/.config/atb/workspace.toml`），对缺失或异常仓库自动隔离报错不中断全局扫描，输出逐仓库状态汇总（`active`、`review`、`todo`、`done` 与 `conflicts`/`stale`/`blocked`/`ready` 告警标志）以及按优先级排序的**跨仓库待处理队列**（`conflict → stale → blocked → ready`，最多 24 条）。将同一份配置传给 `atb serve --workspace FILE` 即可在浏览器中查看并一键跳转处理。

## 零依赖原生 MCP 服务（`atb mcp`）

CLI 构建参数解析器时无需加载运行器。`atb mcp --scan-only` 初始化及列出工具、资源、提示词时，均不加载扫描和交接模块。调用 `atb_scan` 时才加载扫描模块，无需加载 Web 控制台或会话适配器。

服务通过标准输入输出通信，只使用 Python 标准库。先生成并检查配置。若客户端的启动目录与项目不同，请显式指定仓库。

```bash
atb mcp --demo --print-config codex
atb mcp --repo /path/to/repo --scan-only --print-config claude
atb mcp --repo /path/to/repo --read-only --print-config cursor
```

### 安装或移除客户端配置

先预览目标路径和服务条目。确认后，在同一条命令末尾加上 `--apply`。移除时使用相同的客户端和路径。`install`、`uninstall` 和只读的 `status` 子命令都可用 `--client claude-code` 代替 `--client claude`。

```bash
atb mcp --install cursor --read-only
atb mcp --install cursor --read-only --apply
atb mcp --install codex --scope project --scan-only --json
atb mcp --uninstall cursor --apply
```

加粗路径为默认值。项目路径相对于仓库根目录。可用 `--repo PATH` 指定仓库。

| 客户端 | `--scope project` | `--scope user` |
|---|---|---|
| `claude` | **`.mcp.json`** | `~/.claude.json` |
| `cursor` | **`.cursor/mcp.json`** | `~/.cursor/mcp.json` |
| `opencode`, `opencode-v1` | **`opencode.json`** | `~/.config/opencode/opencode.json` |
| `codex` | `.codex/config.toml` | **`~/.codex/config.toml`** |
| `antigravity` | — | **`~/.gemini/antigravity/mcp_config.json`** |

- GUI 客户端可能没有终端的 PATH。用 `atb mcp install --client generic --config client.json --command "C:\My Tools\atb.exe" --dry-run --json` 预览，确认 `entry` 后加 `--apply` 并去掉 `--dry-run`。`--command PATH` 只接收可执行文件，默认 `atb`，也可使用 pipx 或虚拟环境的绝对路径。
- `atb mcp --install generic --config FILE --dry-run` 可预览 `mcpServers` JSON 变更。通用安装和移除必须指定 `--config` 或 `--target`。用户路径支持 Linux 的 `XDG_CONFIG_HOME` 和 Windows 的 `APPDATA` 绝对路径。
- `--target FILE` 可覆盖安装和移除路径，也适用于 Antigravity。项目范围在仓库外须指定 `--repo` 或 `--target`。安装参数与 `--print-config` 一致，演示模式仅写入 `mcp --demo` 启动参数。
- `--install` 和 `--uninstall` 默认只预览。加上 `--json` 可查看 `action`、`applied`、`backup_path` 和 `preview`。配置相同（`unchanged`）或待移除的条目不存在（`absent`）时不会写入。
- `--apply` 会在原子替换已有文件前，在同一目录创建 `.bak`、`.bak.1` 等备份。备份可能含密钥，请勿提交。仅接受不超过 1 MiB 的 UTF-8 普通文件。JSON 会重新排版，保留其他服务和设置。Codex 更新时保留注释和显式子表，移除时一并删除该服务的子表。请先将内联或点分键形式的 `mcp_servers` 改为独立表。

### 手动配置与服务权限

- `--print-config [CLIENT]` 输出配置后退出，支持 `claude`、`cursor`、`codex`、`antigravity`、`opencode`、`opencode-v1`、`all`。不指定配置操作时，由客户端启动 `atb mcp` 服务。
- `opencode` 默认生成 OpenCode 2 的 `mcp.servers` 配置，OpenCode 1 请改用 `opencode-v1`，服务条目直接置于 `mcp` 下。`all` 只展示各客户端的当前格式。将选中条目合并到已有配置时，请保留其他服务。
- 用 `atb mcp-config --format v2`（默认）或 `atb mcp-config --format v1` 也可生成对应版本的 OpenCode 配置。
- `--demo` 为这个服务创建 5 个临时工作树。试着用 `{"file":"src/cart.ts","details":true}` 调用 `atb_scan`。将返回的 `file` 和 `id` 作为 `file` 和 `finding` 交给 `atb_handoff`。结果会标明示例，服务退出时清理。演示时不要同时指定 `--repo`。
- `--repo PATH` 选择本地工作树，默认使用当前所在工作树。`--scan-only` 将仓库访问限定在 `atb_scan`、`atb_handoff` 和统计资源 `atb://scan`。尚未初始化看板时自动进入该模式，权限在本次启动期间固定。显式指定后，即使执行 `atb init` 再重启也只开放扫描。
- 在已有看板的工作树，`--read-only` 只开放 15 个只读工具，禁用 9 个写工具。看板默认开放 24 个工具。两种看板模式都支持 5 个固定资源及各任务单对应的资源。详见[工具清单和返回值](api.md#native-mcp-server-atb-mcp)。
- 如果客户端支持 MCP 提示词，选择 `atb_review_file`，将 `file` 设为仓库相对路径，中文用 `lang=zh`。演示仓库默认使用 `src/cart.ts`。预览模板不会扫描，使用模板时会请助手请求该文件的详细结果。
- `atb_scan` 默认只返回统计。确认允许客户端查看名称和路径后，再设置 `details=true`。如果多处同时改同一文件，想聚焦当前工作树，在 `atb_scan` 和 `atb_handoff` 两次调用中都加 `current_only=true`。需要关联任务时，两次调用都加 `with_tasks=true`。名称与草稿都属于仓库数据，转发前请核对范围和分工。`atb` 不会写入客户端设置。
- `atb_new` 支持 `template` 或 `from_issue`，可选 `issue_repo`。`atb_new` 和 `atb_edit` 均拒绝 `test` 字段，请在本地配置测试命令。

## 可选无头 Agent 启动器（`atb run`）

`atb` 默认保持手动复制交接文本（`atb prompt`）。如果你想让 `atb` 直接在任务的独立 worktree 中调用本机 Agent CLI 并将运行日志自动记录到 `.taskboard/agent-runs/`（已写入 `.gitignore`），可在 `.taskboard/config.toml` 中按需配置 `[runners.<agent>]` 或通过 `--cmd` 显式传入命令模板：

```bash
atb run --list-presets                 # 查看可直接粘贴的 [runners.<agent>] 预设模板
atb run T001 --preset antigravity --lang zh --dry-run --json  # 查看 prompt_preview，纯文本只显示命令等信息
atb run T001 --start --dry-run         # 仅预演，传入 --start 也不写入
atb run T001 --start --check           # 在隔离 worktree 执行 Agent 并在结束后自动跑 check --test
atb run T001 --cmd 'codex exec - < {prompt_file}' --lang zh --timeout 1800 --json
```

- `--list-presets` 打印 Claude Code、Codex、OpenCode、Gemini CLI、Antigravity 与 Aider 的 `[runners.<agent>]` 示例配置（纯可选，默认不自动执行任何外部命令）。
- `--preset NAME` 仅为这次运行选择内置预设，和 `--cmd` 互斥。任务负责人保持不变，运行记录显示选中的预设。
- `antigravity` 使用本机 `agy` 的标准输入，使用本机默认模型，采用规划模式。用 `agy models` 确认可用性。要切换模型，可复制 `--list-presets` 中的配置，保留 `protocol = "agy"` 并添加 `--model NAME`，之后使用配置运行任务。运行前检查本地交接预览，任务内容、路径和测试命令会发送给模型提供方，可能使用工具和账号额度。日志保留最终回答或简短错误。仅用于可信的仓库。`gemini` 预设单独调用 Gemini CLI。
- `--cmd TEMPLATE` 临时覆盖本次运行的命令模板；运行器会自动转义以下占位符 `{prompt_file}`、`{worktree}`、`{branch}`、`{id}`、`{title}`。
- `--start` 当任务处于 `todo` 或 `rework` 时先自动建好 / 恢复独立 worktree。
- `--check` 在 Agent 进程结束后自动运行范围校验与配置好的测试命令（`atb check --test`）。
- `--lang zh|en` 指定写入 `{prompt_file}` 的交接文本语言（默认 `en`）。
- `--timeout SECONDS` 覆盖单次运行的超时时间（默认 `1800` 秒）。
- `--dry-run` 只读，即使配合 `--start` 或 `--check` 也不会创建工作树、提示词文件、日志或测试记录。预演路径仅供参考。
- 在另一终端用 `atb run T001 --status` 查看是否正在运行，用 `atb run T001 --tail` 读取当前或最近一次日志的末尾。`atb run T001 --cancel` 停止当前进程组。
- 三种控制选项互斥，且不能与 `--dry-run`、`--list-presets`、`--start`、`--check`、`--cmd`、`--preset` 或 `--timeout` 同用。
- 占位符应裸写，例如 `codex exec - < {prompt_file}`。直接用引号包裹占位符会被拒绝。
- `--json` 输出结构化 JSON（包含最终命令、退出码、耗时、日志路径、日志尾部及可选 `check` 结果）。
- 已配置在 `.taskboard/config.toml` 中的 `[runners.<agent>]` 也可在 `atb serve` 任务详情抽屉中安全预演（`dry_run: true`）并启动（`POST /api/v1/tasks/{id}/run` 严格拒绝 HTTP 自定义命令覆盖、`--demo` 下禁止实跑，并轮询 `GET /api/v1/tasks/{id}/run-log` 直至结束）。
- `atb doctor` 只读诊断：在 `.taskboard/config.toml` 中配置了 `[runners.<agent>]` 时，`atb doctor` 会自动校验命令语法、占位符与引号（异常时报 `WARN` 并附修复提示），并通过 `shutil.which` 严格只读检查可执行文件是否在 `PATH` 上（全部存在报 `OK`，缺失时报 `INFO` 以保持 CI 与 `--demo` 零告警零失败；未配置任何 runner 时静默跳过）。

## 实时 Worktree 感知 Git 钩子（`atb hooks`）

默认情况下，`atb` 在验收阶段（`atb check`）捕获越界修改。如果你希望在 Agent 执行 `git commit` 或 `git push` 的**瞬间**就在任务 worktree 内实时拦截——同时完全不影响人类在主 worktree 的正常提交与推送——可按需安装轻量级 POSIX `/bin/sh` Git 钩子：

```bash
atb hooks install                      # 安装 pre-commit 范围守卫与 pre-push 防误推钩子
atb hooks install --pre-commit-only    # 仅安装 pre-commit 范围守卫
atb hooks install --no-push-guard      # 跳过 pre-push 钩子
atb hooks install --append             # 追加到已有自定义钩子之后链式执行
atb hooks install --force              # 强制覆盖已有非 atb 钩子文件
atb hooks status --json                # 查看钩子安装与可执行状态
atb hooks uninstall --pre-commit-only --json
atb hooks run pre-commit               # 直接执行钩子检查（由 shim 脚本调用）
atb hooks run pre-push
```

- **Worktree 感知、主仓库零开销**：安装到 `git rev-parse --git-path hooks`（遵循 `core.hooksPath`，否则使用所有 worktree 自动共享的 `<common-dir>/hooks`）。在**主 worktree**、与任务无关的人类 worktree 以及非活跃任务（`done`/`dropped`）中执行提交/推送时瞬间直通放行。
- **`pre-commit` 范围守卫**：按目录名或分支匹配当前活跃任务（`doing`/`rework`/`review`），扫描全部暂存路径（重命名与复制会同时检查新旧两侧路径），一旦命中 `denied` 或超出 `allow` 即阻断提交并给出处理提示（`git reset HEAD`、`atb edit <ID>`）。
- **`pre-push` 防误推保护**：阻断活跃任务 worktree 内的直接 `git push`，确保 Agent 通过 `atb review` / `atb done --merge` 走协调者流程而非擅自推送半成品分支。
- **安全链式共存与无损卸载**：检测到已有自定义钩子时默认拒绝覆盖，需显式传入 `--append`（保留前序钩子退出码并链式执行）或 `--force`。`atb hooks uninstall` 仅移除 `# >>> atb-hook:start` … `# <<< atb-hook:end` 托管块，完整保留自定义脚本。
- **紧急放行开关**：设置 `ATB_SKIP_HOOKS=1` 可临时绕过任一钩子；设置 `ATB_ALLOW_TASK_PUSH=1` 可在任务 worktree 内显式允许一次推送。钩子状态同步显示在 `atb doctor` 中。

## 示例模板、多 Agent 实战菜谱与 GitHub Actions PR 巡检集成

6 个可直接复制运行的端到端工程工作流见 [多 Agent 实战菜谱](recipes.zh-CN.md)（英文版见 [recipes.md](recipes.md)）。离线演示、工作区与运行器模板见[示例目录](../examples/README.md)。

- **检查所有 PR**。将 [`examples/github-action-atb-ci.yml`](../examples/github-action-atb-ci.yml) 复制到 `.github/workflows/`，把 `target` 设为看板的目标分支。工作流依次执行 `atb doctor`、`atb lint --format github` 和 `atb check --all --format github`，再根据 `atb status --json` 拦截未满足合并条件的待审任务。只读令牌可能无权查询 Actions 历史，因此 `atb ci --json` 的报告仅供参考。也可手动触发工作流。
  如果仓库提交了活跃任务单，请在 `atb doctor` 前为运行器准备对应分支和工作树。拉取完整历史不会自动创建工作树。有多个关联工作树时，可取消 `atb scan --fail-on conflict` 步骤的注释来拦截冲突。

- **仅检查改动任务板的 PR**。将 [`examples/github-actions/taskboard-lint.yml`](../examples/github-actions/taskboard-lint.yml) 复制到 `.github/workflows/taskboard-lint.yml` 后，每当 PR 改动 `.taskboard/**`（或手动触发 `workflow_dispatch`）即自动执行严格只读的 `atb lint --json` 与 `atb doctor --json`，发出 PR 告警注解并向 `$GITHUB_STEP_SUMMARY` 发布 Markdown 汇总表（支持通过 `ATB_PACKAGE`、`STRICT_WARNINGS`、`LINT_ALL_SHEETS` 与 `FAIL_ON_DOCTOR` 环境变量自定义）。

```bash
mkdir -p .github/workflows
cp examples/github-actions/taskboard-lint.yml .github/workflows/taskboard-lint.yml
```

### GitHub 注解与 SARIF 报告

`atb lint` 和 `atb check` 的 `--format` 可选 `text`（默认）、`json`、`github` 或 `sarif`。
`--json` 等同于 `--format json`，两者可同时使用。将 `--json` 与其他格式组合会以退出码 2 报错。

```bash
atb lint --format github
atb check T001 --format github
atb lint --format sarif > atb-lint.sarif
atb check --all --format sarif > atb-check.sarif
```

GitHub Actions 在任务单上标注 lint 问题、测试失败、任务检查错误和未提交改动，在每个越界文件上标注范围违规。
能确定位置时，两种格式都会标出任务单行号或越界文件中首个新增或修改的行号。已删除文件、二进制文件和位置不明确的改动不标行号。未指定编号时，`atb lint` 也会把格式错误或无法读取的任务单报告为错误。
定位只使用仓库相对路径。遇到不安全或有歧义的路径（如含反斜杠或控制字符），GitHub 注解省略 `file`。
SARIF 改为定位到任务单 `.taskboard/tasks/<id>.md`，仓库级错误或任务 ID 无效时定位到 `.taskboard/config.toml`。
没有发现问题时，GitHub 格式不输出内容，SARIF 2.1.0 报告的 `results` 为空数组。配置无效等预检错误会先输出报告，再以退出码 2 结束。

`atb check --all` 会警告无法读取或格式错误的任务单，以及缺少 `base`、`branch` 或工作树（worktree）的活跃任务。使用 `--strict` 时这些情况均导致失败，使用 `--test` 时缺失工作树也会导致失败。
要完整把关 PR，请同时运行 `atb doctor`，并用 `atb status --json` 拦截尚未满足合并条件的待审任务。

切换格式不影响退出码。只有警告时 lint 仍通过。未提交改动默认触发警告。加上 `--strict` 后检查失败，GitHub 和 SARIF 均报错。
范围越界或测试失败时，命令先输出报告，再以退出码 1 结束。只读模板中的 SARIF 示例默认注释，启用后只生成文件。
如需发布到 Code Scanning，请另设有上传权限的步骤，并确保检查失败后该步骤仍能执行。

## 发布与分发工具

标签校验、PyPI 可信发布和 Homebrew 附件见[发布流程](release.zh-CN.md)。手动运行时关闭发布选项只会验证和构建。
