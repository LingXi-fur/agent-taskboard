"""Measure the live console on a synthetic repo in a dedicated CI process.

Run with PYTHONPATH set to the checkout's src directory. Set --baseline to
exercise an earlier server, using resource saver when available. No real board,
home session stores, task bodies or captured HTTP responses go into the report.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import statistics
import sys
import threading
import time
import tracemalloc
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from agent_taskboard import cli, config, demo, notes, runner, serve, sessions, sheet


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


def measure(baseline: bool) -> dict:
    counts = Counter()
    collect = sessions.collect_sessions

    def track(event, args):
        if event == "subprocess.Popen" and args[0] == "git":
            counts["git"] += 1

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

        def request(path):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=25)
            try:
                conn.request("GET", "/api/v1/" + path)
                with conn.getresponse() as response:
                    if response.status != 200:
                        raise RuntimeError(f"response {response.status} for {path}")
                    return json.load(response)
            finally:
                conn.close()

        # Exercise packaged resources, including the default set by the server,
        # before measuring Git commands or allocations.
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=15)
        try:
            assets = [
                ("/", b"</head>"), ("/app.js", b"EventSource"), ("/style.css", b":root"),
                ("/locales/zh.json", b'"appTitle"'), ("/locales/en.json", b'"appTitle"'),
            ]
            if not baseline or "/interactions.js" in serve.STATIC_FILES:
                assets.extend([("/interactions.js", b"const BoardUI"), ("/interactions.css", b".task-table")])
            asset_bytes = {}
            for path, needle in assets:
                conn.request("GET", path)
                with conn.getresponse() as response:
                    body = response.read()
                    assert response.status == 200 and needle in body
                    asset_bytes[path] = len(body)
                    if path == "/" and saver:
                        assert b'name="atb-low-resource"' in body
        finally:
            conn.close()
        sys.addaudithook(track)
        mode = "paused" if saver else "deferred"
        request("overview" + ("?activity=paused" if saver else ""))
        board = request("tasks?activity=" + mode)
        detail = request("tasks/T002?activity=" + mode)
        assert len(board["tasks"]) == 80 and detail["issue"] == "#42"
        assert board["conflicts"]["conflicts"]
        report = {
            "tasks": len(board["tasks"]), "automatic_session_scans": counts["scans"],
            "asset_bytes": asset_bytes,
            "console_zh_bytes": sum(asset_bytes.values()) - asset_bytes["/locales/en.json"],
        }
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
                ("Rows per note update per tab", ["note", "rows"]),
                ("SSE bytes for one note update per tab", ["note", "event_bytes"]),
                ("Automatic session scans for list and drawer", ["automatic_session_scans"]),
                ("Git calls to reread recent notes in an open drawer", ["history", "git_median"]),
                ("HTTP median to reread recent notes, ms", ["history", "ms_median"]),
                ("Git calls per uncached worktree check", ["worktree_probe_git"]),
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
                  "Console sizes are raw response bodies before browser caching. "
                  "Three tabs received identical note frames. SSE bytes exclude refresh and heartbeat events. "
                  "Full detail uses the same URL in both. "
                  "Log memory is peak allocation during one isolated read, not total RSS.", file=f)
    # Count work, without failing on wall time or CPU speed. A 15-second
    # idle window has room for at most eight full probes of this fixture.
    assert 0 < report["idle"]["git_calls"] <= 8 * 8
    assert report["history"]["git_median"] <= 1
    if old:
        assert report["detail"]["git_median"] <= old["detail"]["git_median"]


if __name__ == "__main__":
    main()
