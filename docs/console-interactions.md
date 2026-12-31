# Working with the live task board

[中文操作说明](#中文操作说明) · [Console API](api.md)

Open a disposable board with `atb serve --demo --low-resource --open`. For an
initialized repository, omit `--demo`. Press `?` to see shortcuts. The view
buttons work with a pointer, a keyboard or a touchscreen.

| Goal | How to do it |
| --- | --- |
| Find work | Press `/` to filter the current view. Combine words, a branch, `@agent` and `#status`. In the demo, try `@opencode #review`. |
| Jump to a task | Press `⌘K` or `Ctrl+K`, then paste `T003` or `.taskboard/tasks/T003.md`. Use the arrow keys and Enter. Escape closes the panel. |
| Run a command | Type `> table` or pick the commands group. Use the repository group in a workspace. Active tasks come first, and the default group reserves space for commands. |
| Choose a theme | Type `> contrast` to go straight to high contrast. Use `> theme` to see all four modes or press `T` outside the palette to cycle. |
| Review a long history | Press `V` to cycle through list, board and table. Use the table headers to sort. Dates are inclusive. Each page shows up to 25 rows. |
| Move work | Drag a card to a legal column, use its move button or press `Alt+↓` on the focused card. On a phone, swipe across columns or use the status buttons. |
| Restore a filter | Clear filters and choose **Undo** in the notification. This only restores the previous filters. It never reverses a repository change. |
| Create from a note | In **New task**, drop or choose one UTF-8 `.md`, `.markdown` or `.txt` file up to 16 KiB. Check the local preview, then append it to the description or discard it. |
| Reuse dependencies | Paste task IDs, including comma-separated IDs or recognized sheet paths. Remove a tag to remove that ID. Unknown references remain visible for correction. |

![Tasks sorted by status with a date range](assets/console-task-table.png)

These screenshots use the eight sample tasks in the demo.
See the [Kanban board](assets/console-dark-board.png) and
[move menu](assets/console-move.png).

### What changes on disk

- Search, sorting, filtering and moving between columns read the current snapshot.
  Table dates use the recorded calendar day for date-only values and the browser's
  timezone for full timestamps. Undated rows sort last and are left out of date
  ranges. Returning to list or board suspends the date filter.
- Choosing a target for start or review invokes the existing task action.
  Rework requires feedback. Moving a review to done opens the existing readiness
  and local merge confirmation. The menu is unavailable on read-only boards.
- The file preview is plain text. Only the description you submit is sent in
  the task creation request. Review it for secrets. Nothing is stored as an
  attachment. A task body still counts toward the existing request size limit.
- The command menu can open a task outside the current filters. Press `/` to
  narrow a list, or use `⌘K` / `Ctrl+K` to jump across it. In **All**, up to six
  tasks are shown. In **Tasks**, refine the query for matches beyond the first 32.
- The console remembers the last view. A URL ending in `?view=list`, `?view=board`
  or `?view=table` selects that view on load. When browser storage is blocked,
  changing language, view or theme updates those options in the URL instead.
  Save unfinished drafts before reloading the page.
- Changing views or motion preferences does not start another stream,
  poller or background index.

## Coordination inbox

Open **Coordination inbox** beside the task count, use `> inbox` in the
command palette or add `?inbox=1` to the console URL. Try the demo above.

1. Select `T003`. Codex and Gemini have a committed conflict in
   `src/api/routes.py`. Follow `T004` to see the other side.
2. Choose **Waiting** and select `T008`. It needs `T002`. Follow that link
   even if the assignee filter hides `T002`. The inbox clears its own
   filters for the jump and leaves the main board alone. If every step
   has one unfinished prerequisite, jump straight to the earliest one.
   Branches, missing tasks and cycles prevent this shortcut.
3. Preview a brief and check its contents. **Copy brief** copies the
   preview, including any task titles, assignees and file paths shown.
   Escape closes the preview, then the inbox. No message is sent.

Counts refer to open tasks. Each gets one main reason. Git conflicts,
uncommitted overlaps, missing data and dependency problems take priority
over local readiness. Clean committed overlaps do not trigger an alert.
Look for other evidence, including the last recorded test, under the
suggested step. Check that test's revision and remote status yourself.

The view uses the existing task snapshot. It starts no scan, timer or extra
event stream. A task's assignee may have stopped working. Open the task
to check its history. When a newer task list arrives before Git checks, or
the live connection fails, the brief disappears until a full read succeeds.
With `?live=0`, reload the page to refresh a manual snapshot.
This view is unavailable in session-only `--observe` mode.

## Checking a pull request

1. In **Coordination inbox**, follow `T008` to `T002` and choose **PR checks**.
   The demo runs offline. CI passed on its second attempt, while Web still
   has a failed keyboard check. Use Enter on the history summary to expand or collapse it.
2. On a writable local board, open **PR checks** in a task drawer. Confirm the
   linked PR or paste a full github.com PR URL for this lookup only. Choose
   **Read from GitHub**. The console uses the local `gh` account. Opening the
   drawer, loading the assets and viewing a sample make no GitHub requests.
3. Open **Compare a notification's commit** and enter only its 7–40 hex digits.
   This comparison stays on the page. A matching prefix alone is inconclusive.
   Match the remote commit to the recorded and local commits. A warning means
   the result applies only to the displayed remote revision. Follow **View run**
   for the complete job list. A cancelled job with no runner and zero steps
   doesn't tell us why it was cancelled. **Cancelled · failure recorded**
   flags a failed job inside a cancelled run. It counts once toward review
   and the handoff includes the failure.
4. Expand **Preview handoff** and review the text before copying. It can
   contain private project and job names. It excludes task notes and logs.
   Escape returns to the task without erasing an unfinished note. Changing
   tasks, a connection loss or a changed task link clears the snapshot.

[Command and limits](guide.md#inspect-a-pr-commit) · [API](api.md#pr-checks)

## Motion and feedback

**Motion** sits next to the task count. **Auto** follows Resource saver.
With the saver on, a short highlight follows your view selection and the
switch and copy icon still respond. **Full** adds animated changes to the
layout and numbers. Try it with the saver on to keep analytics paused.
**Off** skips animation. The system's reduced-motion setting always wins.

The console remembers a choice in this browser. To preview Full once, append
`?motion=full` to the console address, or `&motion=full` after other options.
This URL alone leaves your stored motion setting intact.

- On a wide screen, **Done** shows completed tasks as a share of all task
  rows, before filters. With 75 done, adding one new task changes the ring
  from 100% to 99% while the completed count stays at 75. An empty board
  has no percentage. Compact screens keep the counts and bars.
- Dragging **T003** from **Review** over **Rework** in the demo shows a
  temporary slot in task ID order. Release to see the confirmation. Cancel
  to keep the original status. Completed tasks use descending ID order.
  If a drop would land outside the recent six, the preview says so.
- A clock means a copy is pending. A check appears after the clipboard
  accepts the text. On failure, read the error and retry using the same
  button. Closing a drawer cancels a handoff still waiting for text.

## 中文操作说明

用 `atb serve --demo --low-resource --open` 打开临时示例。进入已初始化的仓库后去掉
`--demo` 即可使用真实任务。按 `?` 查看快捷键。

| 想做什么 | 操作 |
| --- | --- |
| 快速定位 | 按 `/` 输入任务编号、标题、分支，或组合 `@Agent #状态`。示例项目可试 `@opencode #review`。 |
| 直接打开 | 按 `⌘K` 或 `Ctrl+K`，输入 `T003` 或粘贴 `.taskboard/tasks/T003.md`。方向键选中，回车打开，Esc 关闭。 |
| 只搜操作 | 在命令面板输入 `> table` 或 `> 表格`。多仓库模式也可以在这里切换仓库。 |
| 切换主题 | 输入 `> 高对比` 直接启用高对比主题，输入 `> 主题` 查看四种选项。在面板外按 `T` 轮换。 |
| 筛查历史 | 按 `V` 轮换列表、看板和表格。点列头排序，重复点击反向。日期包含首尾两天，每页最多 25 行。 |
| 移动任务 | 拖动卡片、点卡片右上角的移动按钮，或聚焦后按 `Alt+↓`。手机上可左右滑动或点状态按钮跳列。 |
| 找回筛选 | 清除筛选后，点通知里的“撤销”。只恢复筛选条件，不会对仓库做回滚。 |
| 从文稿新建 | 在“新建任务”里拖入或选择一个不超过 16 KiB 的 UTF-8 文本文件，支持 `.md`、`.markdown` 和 `.txt`。核对后追加到正文，或放弃预览。 |
| 复用依赖 | 可粘贴任务编号和路径，支持中英文逗号、空格和换行。点标签移除，未识别的编号会提示核对。 |

![用命令面板查找任务和操作](assets/console-commands.png)

以上截图来自含 8 个示例任务的演示仓库。还可以查看[看板全貌](assets/console-dark-board.png)和[移动菜单](assets/console-move.png)。

**写入边界**　开始、提交审查会执行已有操作。返工仍需说明，完成仍需核对就绪状态并确认本地合并。只读模式隐藏移动入口。文件在浏览器内以纯文本预览，创建任务时才发送最终正文。不会存储原文件。提交前请检查正文中是否含有敏感信息，整份请求仍受服务端大小限制。

**日期与视图**　只有日期的记录保留原日，带时间的记录按浏览器时区换算。无日期的任务排在最后，指定日期范围时不显示。切换到列表或看板会暂时停用日期筛选。网址末尾可指定 `?view=table`、`?view=board` 或 `?view=list`。浏览器禁用本地存储时，更改语言、主题、视图会同步更新网址中的选项。刷新网页前请先保存草稿。

**搜索与节能**　命令面板可跨当前筛选找任务。“全部”显示最多 6 项任务，“任务列表”最多 32 项，继续输入可缩小范围。切换视图或动效不增加事件流或轮询。

## 协作台

在任务总数旁点「协作台」，或在命令面板输入 `> 协作台`。也可以在看板网址末尾加 `?inbox=1`。用上方的演示仓库试一遍。

1. 选择 `T003`。Codex 和 Gemini 在 `src/api/routes.py` 的提交有冲突。点 `T004` 查看另一方。
2. 选择「等前置」里的 `T008`，可以看到它还在等 `T002`。即使被负责人筛选隐藏，也能点编号跳到 `T002`。跳转会清除协作台自身的筛选，下方看板保持原样。若每一层只有一个未完成的前置任务，可直接跳到最早的一项。遇到分叉、缺失或循环时逐项核对。
3. 点「预览交接」，核对任务标题、负责人和文件路径后再点「复制摘要」。只复制预览文字，由你自行转发。按 Esc 可依次收起预览和协作台。

数量按未完成且未放弃的任务计算。每项展示一个主要原因。提交冲突、未提交重叠、检查缺失和前置异常会排在本地就绪判断之前。提交能自动合并的重叠不会触发警报。建议下方列明其他依据，包括上次本地测试。请另行确认测试对应的版本、远端 CI 和审批。

协作台复用已有任务快照，不增加扫描、定时器或事件流。负责人来自任务单，实际进度请查任务历史。收到新任务列表但 Git 检查还没回来，或实时连接中断时，摘要会收起，直到完整读取成功。`?live=0` 下是手动快照，需要刷新页面。仅观察会话的 `--observe` 模式不提供协作台。

## 核对 PR

1. 在演示协作台从 `T008` 跳到 `T002`，点「PR 检查」。演示完全离线。CI 第二次通过，Web 仍有一项键盘操作检查失败。用回车展开或收起尝试记录。
2. 本机可写看板的任务详情里也有「PR 检查」。先确认关联的 PR，尚未关联时可临时粘贴完整的 github.com PR 地址。点「从 GitHub 读取」才会使用本机 `gh` 账号，打开面板不会查询。
3. 点「核对通知中的提交号」，只输入 7–40 位提交号。本页直接比对，不上传。短前缀相符时可用完整提交号确认。再核对远端提交、登记提交和本地分支。出现版本提示时，结果仅适用于所示远端提交。点「查看运行」核实所有作业。作业取消前没有分配运行机、执行了零步，具体原因仍需另查。「取消 · 有失败记录」表示整次运行取消，但发现了失败作业。这次运行计入需核对的数量，交接摘要也会保留失败记录。
4. 打开「预览交接摘要」再决定是否复制。内容可能含私有仓库名和作业名，省去任务备注和日志。按 Esc 返回任务并保留备注草稿。切换任务、断线或关联变化时清空本次结果。

[命令与范围](guide.zh-CN.md#核对-pr-提交) · [接口说明](api.md#pr-checks)

## 动效与反馈

任务总数旁的「动效」默认选「自动」。开启低占用模式时，视图选中项、开关和复制图标保留简短反馈。「完整」增加布局过渡和数字滚动，不开启会话与统计读取。「关闭」直接显示结果。系统开启“减少动态效果”时始终优先。

浏览器会记住你在菜单里的选择。只想预览一次，可在地址末尾加 `?motion=full`。如果已有其他参数，用 `&motion=full`。仅打开预览链接不会更改已保存的动效设置。

- 宽屏的「完成」圆环按全部任务计算，不受筛选影响。比如 75 项全部完成时新增 1 项待办，完成数仍为 75，圆环从 100% 变为 99%。空看板不显示百分比，窄屏保留计数和进度条。
- 在演示看板把 T003 从「审查中」拖到「返工」，虚线框会按任务编号预告位置。松开后可取消，任务仍在原列。「完成」按编号倒序排列，默认只展示最近 6 项。如果任务会落入折叠区，预览会提示。
- 时钟表示正在复制，剪贴板写入成功后才出现对勾。失败时可用原按钮重试。关闭抽屉后，尚未返回的交接文本不会写入剪贴板。

## Design references

These are references for the interactions. The console uses the existing local
HTML, CSS and JavaScript stack. No additional runtime package, CDN or sign-in
step is required.

| Reference | Adaptation |
| --- | --- |
| [Sonner](https://sonner.emilkowal.ski/toast) | Dismissible messages and a one-click action on filter reset |
| [cmdk](https://github.com/pacocoursey/cmdk) | Keyboard navigation, command aliases and grouped results |
| [input-otp](https://github.com/guilhermerodz/input-otp) | One ordinary input for typing and pasting, with separate visual tokens for dependency IDs |
| [NumberFlow](https://number-flow.barvian.me/) | Roll only changed digits over 260 ms. Keep the percentage sign fixed and expose the final label immediately. |
| [Liquid Glass React](https://github.com/rdev/liquid-glass-react) | Use a translucent highlight under the selected view. Keep its text sharp and the background still. |
| [Motion](https://motion.dev/docs/react-layout-animations) | Move a shared selection indicator from its current position. Translate visible neighbors for 175 ms when the drop target changes. |
| [Animate UI](https://animate-ui.com/docs/primitives/radix-ui/switch) | Move the switch thumb within its track. Keep the focus target in place for asynchronous actions. |
| [React Bits](https://github.com/DavidHDev/react-bits) | Stagger a few headers by 16 ms after a deliberate view switch. Keep each heading readable as one string. |
| [Magic UI](https://magicui.design/docs/components/animated-circular-progress-bar) | Show a small progress ring and confirm a successful copy at its source. |
| [Bézier Easing](https://github.com/gre/bezier-easing) | Use native easing curves for a soft stop (`.2,.75,.25,1`) or a small overshoot (`.22,.9,.31,1.13`). |
| [Embla Carousel](https://www.embla-carousel.com/docs/api/options) | Touch scrolling and snap points for task columns |
| [dnd kit](https://github.com/clauderic/dnd-kit) | Preview the destination without changing stored tasks. Keep the same write checks for keyboard, touch and drag. |
| [DayPicker](https://daypicker.dev/docs/selection-modes) | Inclusive date range with native date inputs |
| [react-dropzone](https://react-dropzone.js.org/) | File picker, drop target, validation and local review |
| [TanStack Table](https://github.com/TanStack/table) | Sorted and paged rows derived from a shared data set |
| [Floating UI](https://floating-ui.com/docs/tooltip) | Anchored hints and menus that change sides near the viewport edge |
