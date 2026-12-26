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
- Resource saver and the system reduced-motion setting skip rolling digits.
  Switching views does not start another stream, timer or background index.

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

**搜索与节能**　命令面板可跨当前筛选找任务。“全部”显示最多 6 项任务，“任务列表”最多 32 项，继续输入可缩小范围。切换视图不增加事件流或轮询。低占用模式和系统“减少动态效果”都会关闭数字滚动。

## Design references

These are references for the interactions. The console uses the existing local
HTML, CSS and JavaScript stack. No additional runtime package, CDN or sign-in
step is required.

| Reference | Adaptation |
| --- | --- |
| [Sonner](https://sonner.emilkowal.ski/toast) | Dismissible messages and a one-click action on filter reset |
| [cmdk](https://github.com/pacocoursey/cmdk) | Keyboard navigation, command aliases and grouped results |
| [input-otp](https://github.com/guilhermerodz/input-otp) | One ordinary input for typing and pasting, with separate visual tokens for dependency IDs |
| [NumberFlow](https://number-flow.barvian.me/) | Change only the digits that differ, with a static fallback |
| [Embla Carousel](https://www.embla-carousel.com/docs/api/options) | Touch scrolling and snap points for task columns |
| [dnd kit](https://github.com/clauderic/dnd-kit) | Multiple input methods for the same workflow transitions |
| [DayPicker](https://daypicker.dev/docs/selection-modes) | Inclusive date range with native date inputs |
| [react-dropzone](https://react-dropzone.js.org/) | File picker, drop target, validation and local review |
| [TanStack Table](https://github.com/TanStack/table) | Sorted and paged rows derived from a shared data set |
| [Floating UI](https://floating-ui.com/docs/tooltip) | Anchored hints and menus that change sides near the viewport edge |
