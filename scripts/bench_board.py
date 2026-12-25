"""Measure the live console on a synthetic repo in a dedicated CI process.

Run with PYTHONPATH set to the checkout's src directory. Set --baseline to
exercise an earlier server without the resource-saver query. No real board,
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
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from agent_taskboard import cli, demo, serve, sessions, sheet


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
        server.low_resource = not baseline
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

        sys.addaudithook(track)
        mode = "deferred" if baseline else "paused"
        request("overview" + ("" if baseline else "?activity=paused"))
        board = request("tasks?activity=" + mode)
        detail = request("tasks/T002?activity=" + mode)
        assert len(board["tasks"]) == 80 and detail["issue"] == "#42"
        assert board["conflicts"]["conflicts"]
        report = {"tasks": len(board["tasks"]), "automatic_session_scans": counts["scans"]}
        if not baseline:
            assert board["activity_state"] == detail["usage_state"] == "paused"
            assert counts["scans"] == 0
        # Both versions must produce the full public API result for this URL.
        # Count processes to measure repeated work without a timing threshold.
        paths = {"board": "tasks?activity=" + mode, "detail": "tasks/T002"}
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
                else:
                    assert len(data["tasks"]) == 80
            report[kind] = {"git_median": statistics.median(starts),
                            "ms_median": round(statistics.median(runs), 2),
                            "ms_samples": [round(x, 2) for x in runs]}

        # Exercise real, staggered SSE clients. Read a complete event and
        # leave each socket open during a common fixed idle window.
        for _ in range(3):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=15)
            stack.callback(conn.close)
            conn.request("GET", "/api/v1/stream?progress=1")
            response = conn.getresponse()
            stack.callback(response.close)
            assert response.status == 200 and response.readline().strip() == b"event: progress"
            data = json.loads(response.readline().removeprefix(b"data: "))
            assert len(data["tasks"]) == 80 and not response.readline().strip()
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
                ("Automatic session scans for list and drawer", ["automatic_session_scans"]),
                ("Git calls, 3 idle tabs over 15 s", ["idle", "git_calls"]),
                ("Server and child CPU seconds, idle", ["idle", "cpu_seconds"]),
                ("Git calls per board read", ["board", "git_median"]),
                ("Board read median, ms", ["board", "ms_median"]),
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
                  "The console uses resource saver for the candidate, and the full detail endpoint is unchanged.", file=f)


if __name__ == "__main__":
    main()
