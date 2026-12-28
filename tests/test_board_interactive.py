"""Offline board contract, including the HTML a script-blocking viewer receives."""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from xml.etree.ElementTree import Element

from agent_taskboard import doctor, render
from tests.test_board_theme import _extract_root_vars


class BoardParser(HTMLParser):
    """Build a small tree and reject mismatched tags rather than repairing them."""

    def __init__(self, source):
        super().__init__()
        self.stack = [Element("document")]
        self.feed(source)
        self.close()
        if len(self.stack) != 1 or [e.tag for e in self.stack[0]] != ["html"]:
            raise AssertionError("Incomplete HTML document")
        self.root = self.stack[0][0]

    def handle_starttag(self, tag, attrs):
        if len(dict(attrs)) != len(attrs):
            raise AssertionError(f"Duplicate attribute on {tag}")
        # HTMLParser uses None for valueless attributes. In the DOM they
        # exist with an empty string, including hidden and data-theme-toggle.
        element = Element(tag, {name: value or "" for name, value in attrs})
        self.stack[-1].append(element)
        if tag not in ("meta", "input"):
            self.stack.append(element)

    def handle_data(self, data):
        parent = self.stack[-1]
        parent.text = (parent.text or "") + data

    def handle_endtag(self, tag):
        if self.stack.pop().tag != tag:
            raise AssertionError(f"Unbalanced closing tag: {tag}")


def task(tid, status, **overrides):
    return dict({
        "id": tid, "status": status, "agent": "Codex", "branch": "feature/Search",
        "title": "Fix cache", "ahead": None, "behind": None, "changed_files": None,
        "dirty": None, "violations": None, "idle_seconds": None, "idle_text": None,
        "test": None, "ready": None, "missing": False, "blockers": [],
    }, **overrides)


TASKS = [
    task("T010", "todo"),
    task("T002", "doing", idle_seconds=7200, idle_text="2h", ahead=10, behind=2,
         changed_files=9, dirty=0, violations=4, test="stale", agent="Rae"),
    task("T200", "review", idle_seconds=9000, ready=True, test="ok"),
    task("T003", "rework", idle_seconds=7199, ahead=2, behind=9),
    task("T020", "done"),
    task("T021", "dropped"),
    task("T011", "review", ready=False, test="fail"),
]
PAIR = {"a": "T002", "b": "T003", "files": ["a.py", "b.py"]}
CONFLICTS = {"conflicts": [PAIR], "mergeable": [PAIR], "pending": [PAIR], "drift": []}


def board(tasks=TASKS, conflicts=CONFLICTS, **kwargs):
    summary = {k: sum(t["status"] == k for t in tasks)
               for k in ("todo", "doing", "review", "rework", "done", "dropped")}
    return render.render_board_html(tasks, summary, conflicts, generated_at="2026-12-27 12:00", **kwargs)


class InteractiveBoardTests(unittest.TestCase):
    def test_theme_overrides_match_system_palettes_and_shell_budgets(self):
        for lang in ("zh", "en"):
            source = board([], {"conflicts": [], "mergeable": [], "drift": []}, lang=lang)
            root = BoardParser(source).root
            css = root.findtext("head/style")
            script = root.findtext("body/script")
            self.assertLess(len(script.encode()), 3500)
            self.assertLess(len((css + script).encode()), 12000)
            self.assertLess(len(source.encode()), 14000)
            self.assertEqual([(s.attrib, s.text) for s in root.iter("script")], [({}, render._BOARD_JS)])
            self.assertNotIn('data-filter="stalled"', source)
            self.assertFalse(root.findall(".//dd[@class]"))
            for token in ("http://", "https://", "@keyframes", "backdrop-filter", "innerhtml",
                          "eval(", "linear-gradient", "radial-gradient", "box-shadow",
                          "border-radius: 999px", "#0e1116", "#161b22", "#58a6ff", "#f6f8fa",
                          "#0969da", "rgba(207, 34, 46"):
                self.assertNotIn(token, source.lower())
            for token in ('-apple-system, BlinkMacSystemFont, "SF Pro Text", system-ui, sans-serif',
                          "font-variant-numeric: tabular-nums", "border-radius: 12px",
                          "border-radius: 6px", "tr.stall-row td:first-child::before",
                          "width: 3px", "overflow-x: auto"):
                self.assertIn(token, css)
            # The original theme suite pins the Apple colors. Both overrides must
            # repeat every token, after the system media query.
            roots = re.findall(r':root(\[data-theme="\w+"\])?\s*\{([^}]+)\}', css)
            self.assertEqual([r[0] for r in roots], ["", "", '[data-theme="dark"]', '[data-theme="light"]'])
            self.assertRegex(css, r'@media \(prefers-color-scheme: light\)\s*\{\s*:root\s*\{')
            palettes = [_extract_root_vars(r[1]) for r in roots]
            self.assertEqual(palettes[:2], palettes[2:])
            for colors in palettes:
                self.assertEqual(set(colors), {"--bg", "--panel", "--panel-2", "--fg", "--muted",
                                               "--faint", "--border", "--accent", "--ok", "--warn", "--bad"})

    def test_bilingual_controls_and_full_snapshot_counts(self):
        for lang, labels, chips, search, count, empty, themes, sort in [
            ("zh", "任务总数 活跃 待审查 可合并 可能卡住 冲突", "全部 进行中 返工 待审查 待办 已完成 已废弃 可能卡住",
             "搜索任务、Agent、分支或状态", "显示", "无匹配任务", "主题：自动 主题：深色 主题：浅色", "按状态排序"),
            ("en", "Total tasks|Active|Review|Ready|Stalled|Conflicts",
             "All Doing Rework Review Todo Done Dropped Stalled",
             "Search tasks, agents, branches or statuses", "Showing", "No matching tasks",
             "Theme: Auto|Theme: Dark|Theme: Light", "Sort by Status"),
        ]:
            root = BoardParser(board(lang=lang)).root
            self.assertEqual([x.text for x in root.iter("dt")], labels.split("|" if lang == "en" else " "))
            values = list(root.iter("dd"))
            self.assertEqual([int(x.text) for x in values], [7, 2, 2, 1, 1, 1])
            self.assertEqual([x.get("class") for x in values], [None] * 4 + ["stall-count-alert", "conflict-bad"])
            toolbar = root.find('.//div[@class="toolbar"]')
            self.assertIn("hidden", toolbar.attrib)
            self.assertEqual(toolbar.find('input[@type="search"]').get("placeholder"), search + " (/)")
            filters = toolbar.findall("button[@data-filter]")
            self.assertEqual([b.get("data-filter") for b in filters],
                             "all doing rework review todo done dropped stalled".split())
            self.assertEqual([b.text for b in filters], chips.split())
            self.assertEqual([b.get("aria-pressed") for b in filters], ["true"] + ["false"] * 7)
            toggle = toolbar.find("button[@data-theme-toggle]")
            self.assertEqual(toggle.get("aria-label"), "切换主题" if lang == "zh" else "Switch theme")
            self.assertTrue(all(b.get("class") == "filter-btn" for b in filters))
            self.assertEqual([toggle.get("data-" + key) for key in ("auto", "dark", "light")],
                             themes.split("|" if lang == "en" else " "))
            counter = toolbar.find("span[@data-board-count]")
            self.assertEqual(counter.get("data-count-fmt"), count + " {shown} / {total}")
            self.assertEqual(counter.text, count + " 7 / 7")
            self.assertEqual(root.findtext(".//p[@data-empty][@hidden]"), empty)
            self.assertEqual(root.findall(".//th/button")[1].get("aria-label"), sort)
            self.assertEqual(len(root.findall('.//div[@class="table-wrap"]/table/tbody/tr')), 7)
            self.assertFalse(root.findall(".//tr[@hidden]"))
            self.assertIn("T002 <-> T003: a.py, b.py", root.findtext(".//li"))

    def test_sort_keys_and_search_fields(self):
        root = BoardParser(board()).root
        heads = root.findall(".//th")
        self.assertEqual([h.get("data-sort-col") for h in heads], list(map(str, range(12))))
        self.assertEqual([h.get("data-sort-type") for h in heads],
                         ["natural", "num"] + ["text"] * 3 + ["num"] * 7)
        for h in heads:
            self.assertEqual(h.get("aria-sort"), "none")
            self.assertIsNotNone(h.find('button[@type="button"][@class="sort-btn"]'))
        rows = root.findall(".//tbody/tr")
        self.assertEqual([r.get("data-status") for r in rows], [t["status"] for t in TASKS])
        self.assertEqual([r.get("data-stalled") for r in rows], list("0100000"))
        for term in ("T002", "doing", "进行中", "Rae", "Fix cache", "feature/Search"):
            self.assertIn(term, rows[1].get("data-search"))
        keys = [[cell.get("data-sort") for cell in row] for row in rows]
        self.assertEqual(keys[0], ["T010", "3", None, None, None] + [""] * 7)
        self.assertEqual(keys[1], ["T002", "0", None, None, None, "10,2", "9", "0", "4", "7200", "1", ""])
        self.assertEqual([k[1] for k in keys], list("3021452"))
        self.assertEqual([k[10:] for k in (keys[2], keys[-1])], [["2", "1"], ["0", "0"]])

    def test_missing_branch_and_url_text(self):
        row = task("T009", "review", missing=True, title="See https://example.org/a")
        del row["branch"]
        source = board([row])
        self.assertNotIn("https://", source)
        cells = BoardParser(source).root.find(".//tbody/tr")
        self.assertEqual(cells[3].text, row["title"])
        self.assertEqual(cells[4].get("class"), "missing")
        self.assertEqual(cells[4].text, "缺失")

    def test_missing_branch_and_normalized_search_in_snapshot(self):
        private = "private/acquisition-name"
        message = f"branch {private!r} does not exist"
        conflicts = {"errors": [{"tasks": ["T", "U"], "message": message},
                                {"tasks": ["U"], "message": "unrelated error"}]}
        for lang, label in [("zh", "缺失"), ("en", "missing")]:
            source = board([task("T", "review", missing=True, branch=private, ready=False,
                                 blockers=[{"code": "missing_branch", "message": message}],
                                 title="Fix\ncache    cafe\u0301")], conflicts, lang=lang)
            self.assertNotIn(private, source)
            root = BoardParser(source).root
            row = root.find(".//tbody/tr")
            self.assertEqual(row[4].text, label)
            self.assertIn(f"Fix cache café Codex {label} review", row.get("data-search"))
            reason = "分支或 worktree 缺失" if lang == "zh" else "Branch or worktree missing"
            self.assertEqual(row[-1].get("title"), f"missing_branch: {reason}")
            self.assertEqual([item.text for item in root.iter("li")],
                             [f"T <-> U: {reason}", "U: unrelated error"])

    def test_malformed_fields_and_conflicts_are_safe_to_export(self):
        controls = "\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
        tasks = [task(str(i), value, test=value, ready=False, blockers=[{}, None],
                      title="A" + controls + "B\ud800", branch="safe\u202ename",
                      ahead=0, behind=False, changed_files=False, dirty=float("nan"),
                      idle_seconds=True, violations=float("inf"))
                 for i, value in enumerate(({}, float("nan"), None, []))]
        conflicts = {"conflicts": [{**PAIR, "files": [None]}], "mergeable": None,
                     "drift": [{"task": "T", "files": [None, 42]}], "pending": None,
                     "errors": [{"tasks": [1], "message": "oops"}]}
        for data in (conflicts, None, {"conflicts": None}):
            source = board(tasks, data)
            source.encode("utf-8")
            self.assertFalse(set(controls).intersection(source))
            root = BoardParser(source).root
            if data is conflicts:
                self.assertEqual([x.text for x in root.iter("li")],
                                 ["T002 <-> T003: ", "T: 42", "1: oops"])
            rows = root.findall(".//tbody/tr")
            self.assertEqual([r.get("data-status") for r in rows], ["{}", "nan", "", "[]"])
            for row in rows:
                self.assertEqual(row[3].text, "AB?")
                self.assertEqual(row[4].text, "safename")
                self.assertEqual([c.get("data-sort") for c in row[5:11]], [""] * 6)
                self.assertEqual(row[11].text, "✗ blocked")

    def test_empty_snapshot_has_its_own_visible_message(self):
        for lang, label, filtered in [("zh", "暂无任务", "无匹配任务"), ("en", "No tasks yet", "No matching tasks")]:
            source = board([], None, lang=lang)
            self.assertNotIn(filtered, source)
            empty = BoardParser(source).root.find(".//p[@data-empty]")
            self.assertEqual(empty.text, label)
            self.assertNotIn("hidden", empty.attrib)

    def test_wrapping_and_selected_control_contrast(self):
        css = BoardParser(board()).root.findtext("head/style")

        def rule(selector):
            match = re.search(re.escape(selector) + r"\s*\{([^}]+)\}", css)
            self.assertIsNotNone(match, selector)
            return dict(re.findall(r"([\w-]+):\s*([^;]+);", match[1]))

        self.assertEqual(rule("table")["white-space"], "nowrap")
        wrapped = rule("td:nth-child(4), td:nth-child(5)")
        self.assertEqual(wrapped["white-space"], "normal")
        self.assertEqual(wrapped["overflow-wrap"], "anywhere")
        self.assertEqual(wrapped["max-width"], "28rem")
        self.assertEqual(rule("\ntd:nth-child(5)")["max-width"], "22rem")

        def luminance(color):
            rgb = [v / 255 for v in bytes.fromhex(color[1:])]
            linear = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in rgb]
            return sum(c * w for c, w in zip(linear, (.2126, .7152, .0722), strict=True))

        def contrast(a, b):
            low, high = sorted((luminance(a), luminance(b)))
            return (high + .05) / (low + .05)

        selected = '.filter-btn[aria-pressed="true"]'
        chip = rule(selected)
        self.assertEqual(chip["background"], "var(--accent)")
        self.assertEqual(chip["border-color"], "var(--accent)")
        light = rule(':root[data-theme="light"] ' + selected)
        self.assertIn("@media (prefers-color-scheme: light) {\n  :root:not([data-theme]) " + selected, css)
        self.assertEqual(rule(":root:not([data-theme]) " + selected)["color"], light["color"])
        header = rule('th[aria-sort="ascending"] .sort-btn, th[aria-sort="descending"] .sort-btn')
        self.assertEqual(header["color"], "var(--fg)")
        self.assertEqual(header["text-decoration"], "underline")
        self.assertEqual(header["text-decoration-color"], "var(--accent)")
        self.assertEqual(rule("tbody tr:hover, th")["background"], "var(--panel-2)")
        for mode, fg in (("dark", chip["color"]), ("light", light["color"])):
            colors = rule(f':root[data-theme="{mode}"]')
            self.assertGreaterEqual(contrast(fg, colors["--accent"]), 4.5)
            self.assertGreaterEqual(contrast(colors["--fg"], colors["--panel-2"]), 4.5)

    def test_escaped_content_and_identical_static_script(self):
        source = board()
        self.assertEqual(source.encode(), board().encode())
        script = BoardParser(source).root.findtext("body/script")
        for payload in ('</script><img src=x onerror=1>', '" autofocus onfocus="alert(1)',
                        "<svg onload=1>", "' & <script>alert(2)</script>"):
            row = task(payload, payload, agent=payload, title=payload, branch=payload, ready=False,
                       blockers=[{"code": payload, "message": payload}])
            pair = {"a": payload, "b": payload, "files": [payload]}
            conflicts = {"conflicts": [pair], "pending": [pair], "mergeable": [pair],
                         "drift": [{"task": payload, "files": [payload]}],
                         "errors": [{"tasks": [payload], "message": payload}]}
            hostile = render.render_board_html([row], {payload: payload}, conflicts, lang="en",
                                               upstream_text=payload, generated_at=payload)
            self.assertNotIn(payload, hostile)
            self.assertIn(html.escape(payload, quote=True), hostile)
            root = BoardParser(hostile).root
            self.assertEqual([s.text for s in root.iter("script")], [script])
            self.assertEqual(root.findtext('.//p[@class="board-upstream"]'), payload)
            cells = root.find(".//tbody/tr")
            self.assertEqual(cells.get("data-status"), payload)
            self.assertEqual([cells[i].text for i in (0, 2, 3, 4)], [payload] * 4)
            self.assertEqual(cells[0].get("data-sort"), payload)
            self.assertEqual(cells[-1].get("title"), f"{payload}: {payload}")
            self.assertTrue(all(payload in item.text for item in root.iter("li")))
            for element in root.iter():
                self.assertNotIn(element.tag, ("svg", "img"))
                self.assertFalse(any(k.startswith("on") or k in ("autofocus", "src", "href")
                                     for k in element.attrib))

    def test_cli_export_and_legacy_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            env = dict(os.environ, HOME=tmp, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                       PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))

            def run(*args):
                result = subprocess.run(args, cwd=repo, env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)

            run("git", "init", "-q", "-b", "main")
            cli = (sys.executable, "-m", "agent_taskboard")
            run(*cli, "init")
            run(*cli, "new", "Snapshot test", "--agent", "codex", "--allow", "src/**")
            for flag in ("--out", "--html"):
                output = repo / (flag + " board.html")
                run(*cli, "board", flag, str(output), "--lang", "en")
                root = BoardParser(output.read_text(encoding="utf-8")).root
                self.assertEqual(root.findtext(".//tbody/tr/td"), "T001")
                self.assertEqual(root.findtext(".//dd"), "1")
                self.assertEqual(root.findtext(".//span[@data-board-count]"), "Showing 1 / 1")
                self.assertTrue(root.findtext("body/script"))

    def test_locked_import_budgets(self):
        counts = doctor._startup_modules()
        self.assertEqual([counts[k] for k in ("cli_parser", "mcp_server", "mcp_scan",
                                              "top_tui", "adapters_load")], [6, 3, 3, 11, 3])
        self.assertIs(counts["sqlite3_loaded"], False)


@unittest.skipUnless(shutil.which("node"), "Node is optional")
class BoardScriptTests(unittest.TestCase):
    def run_script(self, source, assertions, *, setup=""):
        root = BoardParser(source).root
        script = root.findtext("body/script")

        # Feed real row and header attributes to a minimal DOM without a browser dependency.
        def dataset(element):
            return {re.sub(r"-(.)", lambda m: m[1].upper(), key[5:]): value
                    for key, value in element.items() if key.startswith("data-")}

        fixture = {
            "rows": [{"dataset": dataset(row), "textContent": "".join(row.itertext()), "cells": [
                {"dataset": dataset(cell), "className": cell.attrib.get("class", ""),
                 "textContent": "".join(cell.itertext())} for cell in row
            ]} for row in root.findall(".//tbody/tr")],
            "heads": [dataset(head) for head in root.iter("th")],
            "filters": [dataset(btn) for btn in root.findall(".//button[@data-filter]")],
            "toggle": dataset(root.find(".//button[@data-theme-toggle]")),
            "count": dataset(root.find(".//span[@data-board-count]")),
        }
        harness = """
const assert = require('node:assert/strict');
const element = dataset => ({
  dataset, button: {disabled: true}, querySelector() { return this.button; },
  setAttribute(k, v) { this[k] = String(v); }, getAttribute(k) { return this[k]; }
});
const heads = data.heads.map(element), filters = data.filters.map(element);
const body = {rows: data.rows, append(row) {
  this.rows.splice(this.rows.indexOf(row), 1);
  this.rows.push(row);
}};
const input = {value: '', focus() { this.focused = true; }, blur() { this.focused = false; }};
const count = element(data.count), toggle = element(data.toggle), empty = {}, toolbar = {hidden: true};
const dom = {tbody: body, input, '[data-board-count]': count, '[data-empty]': empty,
  '[data-theme-toggle]': toggle, '.toolbar': toolbar, '[data-filter]': filters, '[data-sort-col]': heads};
const document = {documentElement: {dataset: {}}, querySelector: s => dom[s],
  querySelectorAll: s => dom[s], addEventListener(k, fn) { this[k] = fn; }};
const key = (key, target, flags = {}) => {
  let prevented = false;
  document.keydown({key, target, ...flags, preventDefault() { prevented = true; }});
  return prevented;
};
const ids = (rows = body.rows) => rows.map(row => row.cells[0].textContent);
const visible = () => ids(body.rows.filter(row => !row.hidden));
const search = value => { input.value = value; input.oninput(); };
const sort = col => heads[col].button.onclick();
const chip = status => filters.find(f => f.dataset.filter === status);
"""
        result = subprocess.run(["node", "-e", "const data = JSON.parse(require('fs').readFileSync(0));\n"
                                 + harness + setup + "\n" + script + assertions],
                                input=json.dumps(fixture), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_script_syntax_and_interactions_without_storage(self):
        source = board([*TASKS, task("T1000", "todo")])
        script = BoardParser(source).root.findtext("body/script")
        check = subprocess.run(["node", "--check"], input=script, capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stderr)
        setup = """
Object.defineProperty(globalThis, 'localStorage', {get() { throw Error('blocked'); }});
"""
        assertions = """
assert.equal(toolbar.hidden, false);
assert(heads.every(h => !h.button.disabled));
assert.equal(count.textContent, '显示 8 / 8');
key('/', {matches: () => true});
assert(!input.focused);
key('/', {matches: () => false});
assert(input.focused);
filters.find(f => f.dataset.filter === 'stalled').onclick();
assert.equal(count.textContent, '显示 1 / 8');
assert.equal(filters[0]['aria-pressed'], 'false');
input.value = 't010';
input.oninput();
assert.equal(empty.hidden, false);
assert.equal(count.textContent, '显示 0 / 8');
key('Escape', input);
assert.equal(input.value, '');
assert.equal(input.focused, false);
assert(empty.hidden);
filters[0].onclick();
input.value = 'rAE';
input.oninput();
assert.equal(count.textContent, '显示 1 / 8');
key('Escape', input);
heads[0].button.onclick();
assert.deepEqual(ids(), ['T002', 'T003', 'T010', 'T011', 'T020', 'T021', 'T200', 'T1000']);
heads[0].button.onclick();
assert.equal(ids()[0], 'T1000');
assert.equal(heads[0]['aria-sort'], 'descending');
heads[1].button.onclick();
assert.equal(heads[0]['aria-sort'], 'none');
assert.deepEqual(ids(), ['T002', 'T003', 'T200', 'T011', 'T010', 'T1000', 'T020', 'T021']);
heads[5].button.onclick();
assert.deepEqual(ids().slice(0, 2), ['T003', 'T002']);
heads[2].button.onclick();
assert.equal(ids().at(-1), 'T002');
for (const mode of ['dark', 'light', 'auto']) {
  toggle.onclick();
  assert.equal(document.documentElement.dataset.theme, mode === 'auto' ? undefined : mode);
  assert.equal(toggle.textContent, data.toggle[mode]);
}
"""
        self.run_script(source, assertions, setup=setup)

    def test_malformed_datasets_and_initialization_order(self):
        setup = """
delete count.dataset.countFmt;
delete body.rows[0].dataset.search;
delete body.rows[1].dataset.search;
delete body.rows[1].textContent;
Object.defineProperty(count, 'textContent', {
  set(value) {
    if (!this.initialized) {
      assert(toolbar.hidden);
      assert(heads.every(h => h.button.disabled));
      this.initialized = true;
    }
    this.value = value;
  },
  get() { return this.value; }
});
"""
        self.run_script(board(), """
assert(!toolbar.hidden);
assert.equal(count.textContent, '7 / 7');
for (const fmt of ['bogus', 'only {shown}', 'only {total}', '']) {
  count.dataset.countFmt = fmt;
  search('T010');
  assert.deepEqual(visible(), ['T010']);
  assert.equal(count.textContent, '1 / 7');
}
const original = ids();
for (const bad of ['-1','12','10000','1.5','NaN']) {
  heads[0].dataset.sortCol = bad;
  sort(0);
  assert.deepEqual(ids(), original);
  assert.deepEqual(visible(), ['T010']);
}
""", setup=setup)

    def test_missing_label_search_and_normalization(self):
        tasks = [task("A", "todo", missing=True, branch="private/acquisition-name", title="Fix\ncache"),
                 task("B", "review", title="Fix    cache"), task("C", "done", title="cafe\u0301")]
        for lang, label in [("zh", "缺失"), ("en", "missing")]:
            self.run_script(board(tasks, lang=lang), """
search('private/acquisition-name');
assert.deepEqual(visible(), []);
search(label);
assert.deepEqual(visible(), ['A']);
for (const q of ['fix cache', '  FIX  \\n cache ']) {
  search(q);
  assert.deepEqual(visible(), ['A','B']);
}
for (const q of ['café','CAFE\\u0301']) {
  search(q);
  assert.deepEqual(visible(), ['C']);
}
""", setup=f"const label = {json.dumps(label)};")

    def test_shortcuts_and_combined_filter_sort(self):
        self.run_script(board(), """
const plain = {matches: () => false};
for (const flag of ['ctrlKey','metaKey','altKey','isComposing']) {
  assert(!key('/', plain, {[flag]: true}));
}
search('fix');
for (const kind of ['input','textarea','select','[contenteditable]']) {
  const target = {matches: selector => selector.split(/, */).includes(kind)};
  assert(!key('/',target));
  key('Escape',target);
  assert.equal(input.value,'fix');
}
assert(!key('/',{isContentEditable: true}));
assert(!key('/',input));
assert(!input.focused);
assert(key('/',plain));
assert(input.focused);
key('Escape',input);
assert(!input.focused);
const review = chip('review');
review.onclick();
search('T0');
sort(0);
assert.deepEqual(visible(), ['T011']);
assert.equal(count.textContent, '显示 1 / 7');
assert.equal(body.rows.filter(r => r.hidden).length, 6);
key('Escape',review);
assert.equal(input.value,'');
assert.deepEqual(visible(), ['T011','T200']);
sort(0);
assert.deepEqual(visible(), ['T200','T011']);
assert.equal(count.textContent, '显示 2 / 7');
search('none');
key('Escape',heads[0].button);
assert.deepEqual(visible(), ['T200','T011']);
assert.equal(review['aria-pressed'],'true');
""")

    def test_numeric_precision_negative_and_missing_last(self):
        values = [None, 2**53 + 1, -1, 2**53, 0, -2, False, float("nan")]
        tasks = [task(str(i), "todo", changed_files=v, dirty=v, violations=v, idle_seconds=v)
                 for i, v in enumerate(values)]
        self.run_script(board(tasks), """
for (const col of [6,7,8,9]) {
  sort(col);
  assert.deepEqual(ids(), ['5','2','4','3','1','0','6','7']);
  sort(col);
  assert.deepEqual(ids(), ['1','3','4','2','5','0','6','7']);
}
const raw = ['NaN','Infinity','-0.5','-Infinity','0.3','bogus','','  '];
for (const row of body.rows) row.cells[6].dataset.sort = raw[row.cells[0].textContent];
sort(6);
assert.deepEqual(ids(), ['2','4','0','1','3','5','6','7']);
sort(6);
assert.deepEqual(ids(), ['4','2','0','1','3','5','6','7']);
""")

    def test_compound_test_and_ready_keys(self):
        tasks = [task("A", "todo", ahead=0, behind=10, test="stale"),
                 task("B", "todo", ahead=0, behind=1, test="ok", ready=True),
                 task("C", "todo", ahead=0, behind=3, test="fail", ready=False),
                 task("D", "todo", ahead=1, behind=0),
                 task("E", "todo", ahead=False, behind=1), task("F", "todo", ahead=0)]
        self.run_script(board(tasks), """
for (const [col,asc,desc] of [[5,'BCADEF','DACBEF'], [10,'CABDEF','BACDEF'], [11,'CBADEF','BCADEF']]) {
  sort(col);
  assert.equal(ids().join(''), asc);
  sort(col);
  assert.equal(ids().join(''), desc);
}
""")

    def test_empty_board_with_unavailable_or_invalid_theme_storage(self):
        for lang in ("en", "zh"):
            for storage in ("null", "{getItem: () => 'evil', setItem() {}}"):
                self.run_script(board([], None, lang=lang), """
assert(!toolbar.hidden && !empty.hidden);
assert(input.hidden && filters.every(f => f.hidden));
assert(heads.every(h => h.button.disabled));
assert(!key('/',{}));
assert(!input.focused);
assert.equal(document.documentElement.dataset.theme, undefined);
assert.equal(toggle.textContent, data.toggle.auto);
toggle.onclick();
assert.equal(toggle.textContent, data.toggle.dark);
""", setup=f"globalThis.localStorage = {storage};")

    def test_valid_theme_storage(self):
        for mode in ("light", "dark"):
            self.run_script(board(), """
assert.equal(document.documentElement.dataset.theme, saved);
assert.equal(toggle.textContent, data.toggle[saved]);
toggle.onclick();
assert.equal(saved, document.documentElement.dataset.theme || 'auto');
""", setup=f"let saved = '{mode}';" + """
globalThis.localStorage = {getItem: () => saved, setItem(k,v) {
  assert.equal(k, 'atb-board-theme');
  saved = v;
}};
""")

    def test_hidden_branch_redacted_across_other_tooltips_and_unmatched_errors(self):
        secrets = (
            "private/acquisition-name",
            "private/acquisition\u00a0name",
            "private/it's\"secret\u00a0branch",
            "private/保密\u00a0deal",
            "\u00a0",
            "private/acquisition\u00a0name\u00a0",
            "private/保密\u00a0deal\u00a0",
        )
        for secret in secrets:
            bases = [secret]
            if secret.strip() and secret.strip() != secret:
                bases.append(secret.strip())
            forms = []
            for base in bases:
                for variant in (base, repr(base), repr(base)[1:-1], ascii(base), ascii(base)[1:-1]):
                    if variant not in forms:
                        forms.append(variant)
            for form in forms:
                tasks = [
                    task("T001", "todo", missing=True, branch=secret),
                    task(
                        "T002",
                        "doing",
                        branch="feat/public",
                        ready=False,
                        blockers=[
                            {
                                "code": "doctor_fail",
                                "message": f"[active] T002 worktree saw token={form} instead of 'feat/public'",
                            }
                        ],
                    ),
                ]
                conflicts = {
                    "conflicts": [],
                    "mergeable": [],
                    "drift": [],
                    "errors": [
                        {"tasks": [], "message": f"unknown ref token={form}"},
                        {"tasks": ["T002"], "message": f"merge-tree failed against token={form}"},
                    ],
                }
                for lang, marker in (("zh", "缺失"), ("en", "missing")):
                    source = render.render_board_html(tasks, {"todo": 1, "doing": 1}, conflicts, lang=lang)
                    root = BoardParser(source).root
                    tooltip = root.findall(".//tbody/tr")[1].findall("td")[-1].attrib["title"]
                    error_items = [li.text or "" for li in root.findall(".//ul/li")]
                    self.assertNotIn(form, tooltip)
                    self.assertIn(marker, tooltip)
                    self.assertEqual(len(error_items), 2)
                    for err_text in error_items:
                        self.assertNotIn(form, err_text)
                        self.assertIn(marker, err_text)

    def test_branch_missing_and_blank_sort_last_in_both_directions(self):
        tasks = [
            task("A", "todo", missing=True, branch="aaa/hidden"),
            task("B", "todo", branch=""),
            task("C", "todo", branch="   "),
            task("D", "todo", branch="feat/zeta"),
            task("E", "todo", branch="feat/alpha"),
            task("F", "todo", branch="FEAT/beta"),
        ]
        source = board(tasks)
        rows = BoardParser(source).root.findall(".//tbody/tr")
        branch_cells = {row.findall("td")[0].text: row.findall("td")[4] for row in rows}
        self.assertEqual(branch_cells["A"].attrib.get("class"), "missing")
        self.assertIsNone(branch_cells["A"].attrib.get("data-sort"))
        self.assertEqual(branch_cells["B"].attrib.get("data-sort"), "")
        self.assertEqual(branch_cells["C"].attrib.get("data-sort"), "")
        self.assertIsNone(branch_cells["E"].attrib.get("data-sort"))
        self.assertIsNone(branch_cells["F"].attrib.get("data-sort"))
        self.run_script(source, """
sort(4);
assert.deepEqual(ids(), ['E', 'F', 'D', 'A', 'B', 'C']);
sort(4);
assert.deepEqual(ids(), ['D', 'F', 'E', 'A', 'B', 'C']);
""")

    def test_non_dict_task_entries_are_ignored_safely(self):
        source = render.render_board_html([1, None, "bad", task("T001", "todo")], {"todo": 1}, None)
        rows = BoardParser(source).root.findall(".//tbody/tr")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].findall("td")[0].text, "T001")
