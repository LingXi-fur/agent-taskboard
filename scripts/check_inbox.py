"""Run against the demo board. No clipboard access outside the fixture."""

from playwright.sync_api import expect

MODEL_CHECK = """({buildInbox: rows, firstPrerequisite: first}) => {
  const make = (id, depends = [], props = {}) => ({ id, status: "review", ready: true, depends, ...props });
  const data = [
    make("A"), make("B", ["A", "A"]), make("C", ["B"], {test: "fail"}),
    make("D", ["F"]), make("E", ["UNKNOWN"]), make("F", ["D"]), make("G", ["D"]),
    make("H", [], {status: "done"}), make("I", ["H"], {status: "todo"}),
    make("J", ["K"]), make("K", [], {status: "dropped"}), make("L", [], {ready: null}),
    make("M"), make("N"), make("O"), make("P"), make("Q"), make("R", ["R"]),
  ];
  const checks = {
    mergeable: [{a: "A", b: "B"}],
    conflicts: [{a: "M", b: "N", files: ["x"]}],
    pending: [{a: "N", b: "O", files: ["y"]}],
    errors: [{tasks: ["P"]}], drift: [{task: "Q", files: ["z"]}],
  };
  const {result, items} = rows(data, checks);
  const expect = (ok, msg) => { if (!ok) throw new Error(msg); };
  for (const [id, reason] of Object.entries({
    A: "review", B: "waiting", C: "waiting", D: "cycle", E: "invalid", F: "cycle",
    G: "cycle", I: "todo", J: "invalid", L: "blocked", M: "conflict", N: "conflict",
    O: "pending", P: "incomplete", Q: "drift", R: "cycle",
  })) expect(items.get(id)?.reason === reason, id + " expected " + reason);
  expect(!items.has("H") && !items.has("K") && result.length === 16, "closed tasks");
  expect(items.get("C").flags.has("failed") && items.get("B").group === "wait", "preserve test");
  expect(items.get("A").next.join() === "B" && !items.get("A").pairs.length, "clean pair");
  expect(items.get("N").pairs[1].files[0] === "y", "verdict belongs to the right peer");
  const chain = Array.from({length: 1200}, (_, n) => make(String(n), n ? [String(n - 1)] : []));
  const linear = rows(chain);
  expect(linear.result[0].row.id === "0", "unblock others before waiting");
  expect(linear.result.filter(i => i.group === "wait").length === 1199, "dependency chain");
  expect(first(linear, "1199").depth === 1199 && first(linear, "1199").id === "0", "jump");
  const fork = rows([...data, make("S", ["A", "B"]), make("T", ["S"]), make("U", ["J"])]);
  for (const id of ["A", "D", "G", "S", "T", "U"]) expect(!first(fork, id), "unsafe jump " + id);
}"""


def inbox_check(page, capture, assert_fits):
    def key(name):
        return page.locator(f'#inbox-view [data-key="{name}"]')

    def assets():
        return page.evaluate("""performance.getEntriesByType("resource")
            .filter(e => new URL(e.name).pathname.startsWith('/inbox.')).length""")

    toggle = page.locator("#inbox-toggle")
    info = page.locator(".inbox-info")
    assert assets() == 0
    toggle.press("Enter")
    expect(info).to_have_attribute("data-task", "T003")
    expect(page.locator(".inbox-next")).to_have_attribute("data-reason", "conflict")
    expect(page.locator(".inbox-evidence")).to_contain_text("src/api/routes.py")
    expect(key("all")).to_contain_text("6")
    expect(page.locator(".inbox-item")).to_have_count(5)
    assert_fits(page, ".inbox-info")
    page.locator("#inbox").evaluate("el => el.scrollIntoView({block:'center',behavior:'instant'})")
    capture(page, "inbox")
    assert assets() == 2
    page.evaluate("async () => (" + MODEL_CHECK + ")(await import('/inbox.js'))")

    # Neither queue navigation nor the draft needs a second board read.
    reads = []

    def track(req):
        if "/api/v1/" in req.url:
            reads.append(req.url)

    page.on("request", track)
    key("nextPage").click()
    expect(page.locator(".inbox-item")).to_have_count(1)
    key("previous").press("Enter")
    key("agent").select_option("antigravity")
    key("wait").press("Enter")
    expect(info).to_have_attribute("data-task", "T008")
    expect(page.locator(".inbox-evidence")).to_contain_text("T002 · opencode")
    expect(key("link-T002")).to_have_text("先看 T002 ↗")
    key("link-T002").press("Enter")
    expect(info).to_have_attribute("data-task", "T002")
    expect(key("open")).to_be_focused()
    expect(key("agent")).to_have_value("")
    expect(page.locator(".inbox-next")).to_have_attribute("data-reason", "review")
    expect(page.locator(".inbox-evidence")).to_contain_text("T008")
    key("row-T003").click()
    page.evaluate("""() => {
      window.briefs = [];
      Object.defineProperty(navigator, "clipboard", {
        configurable: true, value: {writeText: value => new Promise((resolve, reject) => {
          briefs.push(value);
          window.allowBrief = resolve;
          window.rejectBrief = () => reject(new Error("denied"));
        })},
      });
      document.queryCommandSupported = () => false;
    }""")
    key("preview").press("Enter")
    brief = page.locator(".inbox-brief pre").inner_text()
    assert "T003" in brief and "T004" in brief and "src/api/routes.py" in brief
    assert not page.evaluate("briefs.length")
    key("copy").press("Enter")
    expect(key("copy")).to_have_attribute("aria-busy", "true")
    page.evaluate("rejectBrief()")
    expect(key("copy")).to_have_attribute("data-copy-state", "error")
    key("copy").press("Enter")
    page.evaluate("allowBrief()")
    expect(key("copy")).to_have_attribute("data-copy-state", "ok")
    assert page.evaluate("briefs") == [brief, brief]
    page.evaluate("delete navigator.clipboard; delete document.queryCommandSupported")
    key("copy").press("Escape")
    expect(page.locator(".inbox-brief")).to_have_count(0)
    key("preview").press("Escape")
    expect(toggle).to_be_focused()
    page.keyboard.press("Control+k")
    field = page.locator("#cmdk-input")
    field.fill("> inbox")
    field.press("Enter")
    expect(info).to_be_visible()
    page.remove_listener("request", track)
    assert assets() == 2 and not reads, reads
    page.evaluate("""() => {
      window.churn = new MutationObserver(() => { window.inboxChanged = true; });
      for (const id of ["inbox", "inbox-toggle"])
        churn.observe(document.getElementById(id), {attributes: true, childList: true, subtree: true});
      setLiveState("off");
      setLiveState("off");
    }""")
    assert not page.evaluate("churn.disconnect(); Boolean(window.inboxChanged)")
    key("open").click()
    expect(page.locator("#detail-heading")).to_have_text("Refactor user profile serializer")
    page.locator("#detail-close").click()
    page.locator("#inbox-close").click()
    expect(page.locator("#inbox")).to_be_hidden()
    print("Inbox: lazy loading, dependencies, conflict evidence and clipboard retry passed", flush=True)
