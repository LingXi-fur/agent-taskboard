"""PR drawer checks for the isolated demo. No requests to GitHub or to a real task."""

from playwright.sync_api import expect


def sample_check(page, capture, assert_fits, *, touch=False):
    """Start on T002 in the inbox, end on the same item with the drawer closed."""
    shortcut = page.locator('.inbox-actions [data-key="checks"]')
    back = page.locator("#check-pr")
    count = """performance.getEntriesByType('resource')
        .filter(e => new URL(e.name).pathname.startsWith('/pr-checks.')).length"""
    assert page.evaluate(count) == 0
    if touch:
        shortcut.tap()
    else:
        shortcut.press("Enter")
    panel = page.locator("#pr-checks")
    expect(panel).to_contain_text("本地示例")
    assert page.evaluate(count) == 2
    expect(page.locator(".checks-read")).to_have_count(0)
    expect(page.locator(".checks-run")).to_have_count(2)
    expect(page.locator(".checks-history li")).to_have_count(2)
    expect(page.locator(".checks-history")).to_contain_text("0 步")
    expect(page.locator(".checks-evidence")).to_contain_text("Chromium")
    expect(page.locator("#detail-foot")).to_be_hidden()
    assert_fits(page, "#pr-checks")
    assert_fits(page, ".checks-source")
    assert_fits(page, "#check-pr")
    assert panel.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    capture(page, "checks-mobile" if touch else "checks-sample")
    if touch:
        page.locator(".checks-history summary").tap()
        expect(page.locator(".checks-history li").first).to_be_hidden()
        back.tap()
        page.locator("#detail-close").tap()
    else:
        expect(back).to_be_focused()
        back.press("Shift+Tab")
        expect(page.locator(".checks-history summary")).to_be_focused()
        page.keyboard.press("Tab")
        expect(back).to_be_focused()
        page.keyboard.press("Escape")
        expect(panel).to_be_hidden()
        expect(back).to_be_focused()
        page.keyboard.press("Escape")
        expect(shortcut).to_be_focused()
    expect(page.locator("#detail-sec")).to_be_hidden()


def lookup_check(page, capture, assert_fits):
    """Exercise the real postJSON/abort path with a deferred in-page response.

    Every POST in this fixture is intercepted. Demo mode stays on at the server.
    The caller navigates to a new document after this check.
    """
    page.locator("#inbox-toggle").click()
    page.locator('#inbox [data-key="wait"]').click()
    page.locator('#inbox [data-key="link-T002"]').click()
    page.locator('#inbox [data-key="open"]').click()
    back = page.locator("#check-pr")
    expect(back).to_be_enabled()
    expect(back).to_be_visible()
    draft = page.locator("#detail-note-input")
    draft.fill("do not lose this")
    page.evaluate("""() => {
      const original = window.fetch;
      state.demo = false;
      renderDetailHeader(state.detail);
      window.probes = [];
      window.fetch = (url, opts) => {
        if (opts?.method !== 'POST') return original(url, opts);
        if (new URL(url, location.href).pathname !== '/api/v1/tasks/T002/pr-checks' ||
            opts.headers['X-ATB-Token'] !== state.actionToken) throw new Error('Unexpected POST');
        probes.push({body: JSON.parse(opts.body), signal: opts.signal});
        return new Promise(resolve => {
          window.reply = (data, status=200) => resolve(new Response(JSON.stringify(data), {status}));
        });
      };
      Object.defineProperty(navigator, 'clipboard', { configurable: true,
        value: { writeText: async text => { window.pasted = text; } } });
    }""")
    back.click()
    field = page.locator(".checks-source input")
    feedback = page.locator(".checks-feedback")
    read = page.locator(".checks-read")
    field.fill("https://github.com.example.org/a/b/pull/77")
    field.press("Enter")
    expect(feedback).to_contain_text("完整")
    assert page.evaluate("probes.length") == 0
    url = "https://github.com/org/project/pull/77"
    field.fill(url)
    read.click()
    expect(read).to_have_attribute("aria-busy", "true")
    read.evaluate("el => el.click()")
    assert page.evaluate("probes.map(p => p.body)") == [{"url": url, "linked": False}]
    page.evaluate("reply({error: 'timeout', detail: 'private diagnostic'}, 502)")
    expect(feedback).to_contain_text("超时")
    expect(feedback).not_to_contain_text("private")
    expect(read).to_have_text("从 GitHub 读取")
    field.press("Enter")
    data = {
        "url": url, "head": "a"*40, "state": "open", "linked": False,
        "checked_at": "2026-12-15T04:30:00+00:00", "total": 0, "runs": [],
    }
    page.evaluate("value => reply(value)", data)
    expect(feedback).to_contain_text("暂无")
    field.fill(url + "1")
    expect(page.locator(".checks-report")).to_be_empty()
    back.click()
    expect(draft).to_have_value("do not lose this")
    page.evaluate("""url => {
      const source = {pr_url: url, review_head: "b".repeat(40)};
      Object.assign(state.tasks.find(row => row.id === state.detail.id), source);
      Object.assign(state.detail, source);
      renderDetailHeader(state.detail);
    }""", url)
    back.click()
    expect(field).to_have_count(0)
    assert page.evaluate("probes.length") == 2
    read.press("Enter")
    assert page.evaluate("probes[2].body") == {"url": url, "linked": True, "review_head": "b"*40}
    data.update(linked=True, review_head="b"*40, local_head="c"*40, partial=True, total=12, runs=[
        dict(id=123, name="CI <img src=x>", event="push", attempt=2, outcome="failed", job="Chromium",
             step="Keyboard focus", limited=True, history=[
                 dict(attempt=1, outcome="unassigned", unassigned=1, runner_job="macOS"),
                 dict(attempt=2, outcome="failed")]),
        dict(id=124, name="Build", event="push", attempt=1, outcome="cancelled",
             job="Linux", step="Check package", history=[]),
        dict(id=125, name="Obsolete", event="push", attempt=1, outcome="cancelled", history=[]),
    ])
    page.evaluate("value => reply(value)", data)
    expect(feedback).to_contain_text("1 次重试")
    expect(page.locator(".checks-warning")).to_contain_text("cccccccc")
    cards = page.locator(".checks-run")
    expect(feedback).to_contain_text("2 项需核对")
    expect(cards.first.locator("h4")).to_have_text("CI <img src=x>")
    expect(cards.nth(1)).to_have_attribute("data-outcome", "cancelled")
    expect(cards.nth(1).locator(".checks-badge")).to_have_text("取消 · 有失败记录")
    expect(cards.nth(1).locator(".checks-evidence")).to_contain_text("Check package")
    expect(cards.nth(2).locator(".checks-badge")).to_have_text("取消")
    expect(cards.nth(2).locator(".checks-evidence")).to_have_count(0)
    expect(page.locator("#pr-checks img")).to_have_count(0)
    expect(cards.first.locator("a")).to_have_attribute("href", "https://github.com/org/project/actions/runs/123")
    assert_fits(page, ".checks-warning")
    capture(page, "checks-snapshot")
    compare = page.locator(".checks-brief").first
    compare.locator("summary").press("Enter")
    sha = compare.locator("input")
    for value, expected in [("123", "7–40"), ("F"*7, "不同"), ("A"*7, "前缀相符"), ("a"*40, "完整提交号一致")]:
        sha.fill(value)
        expect(compare.locator("[role=status]")).to_contain_text(expected)
    assert page.evaluate("probes.length") == 3
    compare.locator("summary").press("Enter")
    page.locator(".checks-brief").last.locator("summary").press("Enter")
    preview = page.locator(".checks-brief pre").text_content()
    assert "取消 · 有失败记录" in preview and "Check package" in preview
    assert "3/12" in preview and "Keyboard focus" in preview and "a"*40 in preview
    assert "do not lose" not in preview and "未核对" in preview and "未分配" in preview
    page.locator(".checks-brief button").click()
    expect(page.locator(".checks-brief").last.locator("[role=status]")).to_have_text("已复制")
    assert page.evaluate("pasted") == preview
    page.set_viewport_size({"width": 320, "height": 740})
    assert_fits(page, ".checks-brief pre")
    assert page.locator("#pr-checks").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    page.set_viewport_size({"width": 1320, "height": 880})
    read.click()
    expect(page.locator(".checks-report")).to_be_empty()
    page.evaluate("setLiveState('stale')")
    expect(back).to_be_disabled()
    assert page.evaluate("probes.length === 4 && probes[3].signal.aborted")
    page.evaluate("value => reply(value)", data)
    expect(page.locator("#pr-checks")).to_be_hidden()
    expect(draft).to_have_value("do not lose this")
    page.evaluate("setLiveState('off')")
    back.click()
    expect(read).to_be_visible()
    expect(page.locator(".checks-report")).to_be_empty()
    page.evaluate("""() => {
      state.tasks.find(row => row.id === state.detail.id).review_head = "d".repeat(40);
      setLiveState("syncing");
    }""")
    expect(page.locator("#pr-checks")).to_be_hidden()
    expect(back).to_be_disabled()
    expect(draft).to_have_value("do not lose this")
    assert page.evaluate("probes.length") == 4
    print("PR checks: bounded reads, retry history, version change, draft, copy and cancellation passed", flush=True)
