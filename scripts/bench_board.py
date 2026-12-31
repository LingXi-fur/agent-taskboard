"""Measure the live console on a synthetic repo in a dedicated CI process.

Run with PYTHONPATH set to the checkout's src directory. Set --baseline to
exercise an earlier server, using resource saver when available. No real board,
home session stores, task bodies or captured HTTP responses go into the report.
"""

from __future__ import annotations

import argparse
import gzip
import http.client
import json
import os
import statistics
import sys
import tempfile
import threading
import time
import tracemalloc
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from agent_taskboard import cli, config, demo, gitops, notes, runner, serve, sessions, sheet


def read_note_event(response, marker: str) -> dict:
    """Count a complete UTF-8 SSE frame, excluding separate refresh/heartbeat frames."""
    for _ in range(16):
        header = response.readline()
        if not header:
            raise AssertionError("stream closed before note arrived")
        if header.startswith(b":"):
            assert response.readline() == b"\n"
            continue
        data, end = response.readline(), response.readline()
        assert end == b"\n"
        if header not in (b"event: progress\n", b"event: notes\n"):
            continue
        payload = json.loads(data.removeprefix(b"data: "))
        rows = payload.get("tasks", payload.get("updates"))
        if any(r["id"] == "T005" and (r.get("latest_note") or {}).get("text") == marker for r in rows):
            return {
                "event": header.decode().split()[1], "rows": len(rows),
                "event_bytes": len(header + data + end),
            }
    raise AssertionError("no note in stream")


def measure_checkout_scale(counts: Counter) -> dict:
    """Isolate the status step. One registered tree below and above the scan cap."""
    with tempfile.TemporaryDirectory(prefix="atb-checkout-cost-") as tmp:
        root = Path(tmp).resolve()
        repo, tree = root / "repo", root / "checkout"
        repo.mkdir()
        env = gitops.git_env()
        env.update(GIT_AUTHOR_NAME="Demo", GIT_AUTHOR_EMAIL="demo@example.invalid",
                   GIT_COMMITTER_NAME="Demo", GIT_COMMITTER_EMAIL="demo@example.invalid")
        demo._git(repo, env, "init", "-q", "-b", "main")
        demo._git(repo, env, "commit", "-qm", "Synthetic base", "--allow-empty")
        gitops.worktree_add(tree, "feature", "main", cwd=repo)
        sample = {}
        prior = 0
        for size in (320, 900):
            for i in range(prior, size):
                target = tree / f"group-{i // 40}" / f"file-{i}.txt"
                if i % 40 == 0:
                    target.parent.mkdir()
                target.write_bytes(b"sample\n")
            prior = size
            demo._git(tree, env, "add", "--all")
            demo._git(tree, env, "commit", "-qm", "Synthetic files")
            if hasattr(serve, "QuietCheckouts"):
                cache = serve.QuietCheckouts(repo)
                cache.begin(gitops.worktree_list(cwd=repo), [tree])
                read = cache.entries
            else:
                read = gitops.uncommitted_entries
            assert not read(tree)
            before = counts.copy()
            times = []
            for _ in range(7):
                start = time.perf_counter()
                assert not read(tree)
                times.append(round((time.perf_counter() - start) * 1000, 3))
            sample[str(size)] = {
                "git": counts["git"] - before["git"],
                "scandir": counts["scandir"] - before["scandir"],
                "ms_median": statistics.median(times), "ms_samples": times,
            }
            # A first save of an existing clean file must invalidate reuse.
            target.write_bytes(b"modified\n")
            assert read(tree) == gitops.uncommitted_entries(tree) and read(tree)
            target.write_bytes(b"sample\n")
        return sample


def measure_transfer(server, baseline: bool) -> dict:
    """Read identical bytes before/after decoding, then revalidate as a browser would."""
    def read(path, headers):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=15)
        try:
            conn.request("GET", path, headers=headers)
            with conn.getresponse() as response:
                return response.status, response.headers, response.read()
        finally:
            conn.close()

    assets = [
        ("/", b"</head>"), ("/app.js", b"EventSource"), ("/style.css", b":root"),
        ("/locales/zh.json", b'"appTitle"'), ("/locales/en.json", b'"appTitle"'),
    ]
    if not baseline or "/interactions.js" in serve.STATIC_FILES:
        assets.extend([("/interactions.js", b"const BoardUI"), ("/interactions.css", b".task-table")])
    optional = []
    if not baseline or "/inbox.js" in serve.STATIC_FILES:
        optional = [("/inbox.js", b"export function buildInbox"), ("/inbox.css", b".inbox-list")]
    checks = []
    if not baseline or "/pr-checks.js" in serve.STATIC_FILES:
        checks = [("/pr-checks.js", b"export function mountChecks"), ("/pr-checks.css", b".checks-run")]
    raw, cold, repeat = {}, {}, {}
    for path, needle in assets + optional + checks:
        code, _, body = read(path, {})
        assert code == 200 and needle in body
        if path == "/" and getattr(server, "low_resource", False):
            assert b'name="atb-low-resource"' in body
        headers = {"Accept-Encoding": "gzip, deflate"}
        code, meta, wire = read(path, headers)
        zipped = meta.get("Content-Encoding") == "gzip"
        assert code == 200 and (gzip.decompress(wire) if zipped else wire) == body
        if path == "/":
            assert meta["Cache-Control"] == "no-store" and "ETag" not in meta
            if not baseline:
                assert zipped and len(wire) < len(body)
        if "ETag" in meta:
            headers["If-None-Match"] = meta["ETag"]
        status, _, data = read(path, headers)
        assert status in (200, 304)
        if status == 304:
            assert not data and path != "/" and "If-None-Match" in headers
        else:
            assert data == wire
        if not baseline and path != "/":
            assert zipped and len(wire) < len(body) and status == 304
        raw[path], cold[path], repeat[path] = len(body), len(wire), len(data)

    def zh(files):
        return sum(files[path] for path, _ in assets if path != "/locales/en.json")

    return {"asset_bytes": raw, "html_wire_bytes": cold["/"], "console_zh_bytes": zh(raw),
            "first_zh_bytes": zh(cold), "reload_zh_bytes": zh(repeat),
            "not_modified": sum(repeat[path] == 0 for path, _ in assets),
            "inbox_zh_bytes": sum(cold[path] for path, _ in optional),
            "inbox_not_modified": sum(repeat[path] == 0 for path, _ in optional),
            "pr_checks_bytes": sum(cold[path] for path, _ in checks),
            "pr_checks_not_modified": sum(repeat[path] == 0 for path, _ in checks)}


def measure(baseline: bool) -> dict:
    counts = Counter()
    collect = sessions.collect_sessions

    def track(event, args):
        if event == "subprocess.Popen" and args[0] == "git":
            counts["git"] += 1
        elif event == "os.scandir":
            counts["scandir"] += 1

    def scan(*args, **kwargs):
        counts["scans"] += 1
        return collect(*args, **kwargs)

    def cpu():
        times = os.times()
        return times.user + times.system + times.children_user + times.children_system

    with ExitStack() as stack:
        stack.enter_context(demo.isolated_git_environment())
        env = demo.create_demo_env()
        stack.callback(env.cleanup)
        stack.enter_context(patch.dict(os.environ, env.sessions_env))
        stack.enter_context(patch.object(sessions, "collect_sessions", scan))
        stack.enter_context(patch.object(cli, "_collect_sessions", scan))
        tasks = env.repo_root / ".taskboard/tasks"
        for n in range(9, 81):
            item = sheet.Sheet(id=f"T{n:03}", title=f"Completed {n}", agent="demo", status="done")
            (tasks / f"{item.id}.md").write_text(sheet.dump(item), encoding="utf-8")
        poll = 0.5
        server = serve.build_server(env.repo_root, port=0, poll=poll, read_only=False, demo=True)
        saver = hasattr(server, "low_resource")
        assert saver or baseline
        server.low_resource = saver
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stack.callback(thread.join, 5)
        stack.callback(server.server_close)
        stack.callback(server.shutdown)

        response_sizes = {}

        def request(path):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=25)
            try:
                conn.request("GET", "/api/v1/" + path)
                with conn.getresponse() as response:
                    if response.status != 200:
                        raise RuntimeError(f"response {response.status} for {path}")
                    body = response.read()
                    response_sizes[path] = len(body)
                    return json.loads(body)
            finally:
                conn.close()

        report = measure_transfer(server, baseline)
        sys.addaudithook(track)
        report["checkout"] = measure_checkout_scale(counts)
        mode = "paused" if saver else "deferred"
        request("overview" + ("?activity=paused" if saver else ""))
        board = request("tasks?activity=" + mode)
        detail = request("tasks/T002?activity=" + mode)
        assert len(board["tasks"]) == 80 and detail["issue"] == "#42"
        assert board["conflicts"]["conflicts"]
        report["tasks"] = len(board["tasks"])
        report["automatic_session_scans"] = counts["scans"]
        report["board_json_bytes"] = response_sizes["tasks?activity=" + mode]
        report["activity"] = mode
        if saver:
            assert board["activity_state"] == detail["usage_state"] == "paused"
            assert counts["scans"] == 0
        # Use each console mode for the list, and the identical full API for detail.
        # Count processes to measure repeated work without a timing threshold.
        paths = {
            "board": "tasks?activity=" + mode, "detail": "tasks/T002",
            # Use the same compact read for every baseline that supports it.
            "history": ("tasks/T002?activity=" + mode
                        if baseline and not hasattr(notes, "recent_notes") else "tasks/T002/notes"),
        }
        for kind, path in paths.items():
            runs, starts = [], []
            for _ in range(5):
                prior = counts["git"]
                start = time.perf_counter()
                data = request(path)
                runs.append((time.perf_counter() - start) * 1000)
                starts.append(counts["git"] - prior)
                if kind == "detail":
                    assert data["issue"] == "#42" and data["has_runner"]
                elif kind == "history":
                    assert data["notes"] == detail["notes"] and data["notes"]
                else:
                    assert len(data["tasks"]) == 80
            report[kind] = {"git_median": statistics.median(starts),
                            "ms_median": round(statistics.median(runs), 2),
                            "ms_samples": [round(x, 2) for x in runs]}

        # Compare one simultaneous refresh wave, independent of SSE traffic.
        barrier = threading.Barrier(3, timeout=10)

        def refresh():
            barrier.wait()
            return len(request(paths["board"])["tasks"])

        with ThreadPoolExecutor(max_workers=3) as pool:
            prior = counts["git"]
            futures = [pool.submit(refresh) for _ in range(3)]
            assert [job.result() for job in futures] == [80, 80, 80]
            report["concurrent_board_git"] = counts["git"] - prior

        # Build a multilingual log on disk. Measure allocations for the tail
        # reader only. This is neither process RSS nor a browser measurement.
        log = runner.agent_runs_dir(env.repo_root) / "T080-agent.log"
        log.parent.mkdir(exist_ok=True)
        chunk = "done • 完成 ✅\n" * 1024
        with log.open("wb") as handle:
            for _ in range(256):
                handle.write(chunk.encode("utf-8"))
        tracemalloc.start()
        try:
            tail = runner.read_last_run_log(env.repo_root, "T080")["log_tail"]
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert tail == chunk[-8192:]
        report["log"] = {"bytes": log.stat().st_size, "tail_chars": len(tail),
                         "peak_python_bytes": peak}
        if not baseline:
            assert peak < 1024 * 1024, "log tail allocations should be independent of file size"

        # A timed sample may straddle a probe. Count one uncached probe as
        # well, using identical checkouts with all active branches registered.
        cfg = config.load_config(env.repo_root)
        before = counts["git"]
        serve._worktree_checksum(env.repo_root, cfg)
        report["worktree_probe_git"] = counts["git"] - before
        if not baseline:
            # One worktree list and one status per active checkout.
            assert report["worktree_probe_git"] == 6

        # Probe an unchanged fixture twice, separately from the stream's cache.
        opts = {"quiet": serve.QuietCheckouts(env.repo_root)} if hasattr(serve, "QuietCheckouts") else {}
        first = serve._worktree_checksum(env.repo_root, cfg, **opts)
        before = counts["git"]
        second = serve._worktree_checksum(env.repo_root, cfg, **opts)
        report["repeat_probe_git"] = counts["git"] - before
        if not baseline:
            assert first == second
            # One worktree listing plus the checkout with a draft.
            assert 1 <= report["repeat_probe_git"] < report["worktree_probe_git"]

        # Exercise real, staggered SSE clients. Read a complete event and
        # leave each socket open during a common fixed idle window.
        streams = []
        for _ in range(3):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=15)
            stack.callback(conn.close)
            conn.request("GET", "/api/v1/stream?progress=1&delta=notes")
            response = conn.getresponse()
            stack.callback(response.close)
            assert response.status == 200 and response.readline().strip() == b"event: progress"
            data = json.loads(response.readline().removeprefix(b"data: "))
            assert len(data["tasks"]) == 80 and not response.readline().strip()
            streams.append(response)
            time.sleep(0.10)
        time.sleep(1.5)
        before = counts["git"]
        start_cpu, start = cpu(), time.perf_counter()
        time.sleep(15)
        duration = time.perf_counter() - start
        report["idle"] = {
            "tabs": 3, "poll_seconds": poll, "elapsed_seconds": round(duration, 3),
            "git_calls": counts["git"] - before, "cpu_seconds": round(cpu() - start_cpu, 3),
        }
        marker = "One new note · 交接已更新"
        notes.append_note(env.repo_root, "T005", marker, "demo")
        frames = [read_note_event(stream, marker) for stream in streams]
        assert all(frame == frames[0] for frame in frames)
        report["note"] = {**frames[0], "tabs": len(frames)}
        if not baseline:
            assert frames[0]["event"] == "notes" and frames[0]["rows"] == 1
            assert frames[0]["event_bytes"] < 1024
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--compare", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    report = measure(args.baseline)
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, sort_keys=True), flush=True)
    if args.baseline:
        return
    old = json.loads(args.compare.read_text(encoding="utf-8")) if args.compare else None
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            print("### Board cost on 80 synthetic tasks\n", file=f)
            print("| Metric | Baseline | Candidate |\n|---|---:|---:|", file=f)
            for label, path in (
                ("Board activity mode", ["activity"]),
                ("Console HTML, styles, scripts and Chinese locale, bytes", ["console_zh_bytes"]),
                ("First load incl. HTML with gzip offered, bytes", ["first_zh_bytes"]),
                ("Reload incl. HTML using validators, bytes", ["reload_zh_bytes"]),
                ("Default static resources returning HTTP 304 across both locales", ["not_modified"]),
                ("Extra bytes on first opening the inbox, gzip", ["inbox_zh_bytes"]),
                ("Inbox resources returning HTTP 304", ["inbox_not_modified"]),
                ("Extra bytes on first opening PR checks, gzip", ["pr_checks_bytes"]),
                ("PR check resources returning HTTP 304", ["pr_checks_not_modified"]),
                ("Board JSON body, bytes", ["board_json_bytes"]),
                ("Rows per note update per tab", ["note", "rows"]),
                ("SSE bytes for one note update per tab", ["note", "event_bytes"]),
                ("Automatic session scans for list and drawer", ["automatic_session_scans"]),
                ("Git calls to reread recent notes in an open drawer", ["history", "git_median"]),
                ("HTTP median to reread recent notes, ms", ["history", "ms_median"]),
                ("Git calls per uncached worktree check", ["worktree_probe_git"]),
                ("Git calls per repeat worktree check", ["repeat_probe_git"]),
                ("Git status calls over 7 clean checks, 320 files", ["checkout", "320", "git"]),
                ("Median status check, 320 files, ms", ["checkout", "320", "ms_median"]),
                ("Python directory scans over 7 checks, 900 files", ["checkout", "900", "scandir"]),
                ("Median status check, 900 files, ms", ["checkout", "900", "ms_median"]),
                ("Git calls, 3 idle tabs over 15 s", ["idle", "git_calls"]),
                ("Server and child CPU seconds, idle", ["idle", "cpu_seconds"]),
                ("Git calls per board read", ["board", "git_median"]),
                ("Git calls, 3 simultaneous board reads", ["concurrent_board_git"]),
                ("Board read median, ms", ["board", "ms_median"]),
                ("Log size, bytes", ["log", "bytes"]),
                ("Peak Python allocations for 8,192 log characters, bytes", ["log", "peak_python_bytes"]),
                ("Git calls per full task detail", ["detail", "git_median"]),
                ("Full task detail median, ms", ["detail", "ms_median"]),
            ):
                def value(obj):
                    if obj is None:
                        return "—"
                    for key in path:
                        obj = obj[key]
                    return obj
                print(f"| {label} | {value(old)} | {value(report)} |", file=f)
            print("\nFive HTTP reads per median. Timings describe this runner. "
                  "Console sizes are response bodies only. The Chinese page uses one locale. "
                  "Three tabs received identical note frames. SSE bytes exclude refresh and heartbeat events. "
                  "Full detail uses the same URL in both. "
                  "Log memory is peak allocation during one isolated read, not total RSS.", file=f)
    # Count work, without failing on wall time or CPU speed. A 15-second
    # idle window has room for at most eight full probes of this fixture.
    assert 0 < report["idle"]["git_calls"] <= 8 * 8
    assert report["checkout"]["320"]["git"] == 0
    assert report["checkout"]["900"]["git"] == 7
    assert report["checkout"]["900"]["scandir"] == 0
    assert report["history"]["git_median"] == 0
    assert 0 < report["reload_zh_bytes"] == report["html_wire_bytes"] < report["asset_bytes"]["/"]
    assert report["first_zh_bytes"] < report["console_zh_bytes"] // 2
    assert report["inbox_not_modified"] == 2
    assert 0 < report["inbox_zh_bytes"] <= 7 * 1024
    assert report["pr_checks_not_modified"] == 2
    assert 0 < report["pr_checks_bytes"] <= 8 * 1024
    # Cap the default entry independently of which ancestor is compared.
    assert report["first_zh_bytes"] <= 140 * 1024
    if old:
        assert report["detail"]["git_median"] <= old["detail"]["git_median"]


if __name__ == "__main__":
    main()
