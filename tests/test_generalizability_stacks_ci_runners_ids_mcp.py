"""Iteration 27 regression tests. No installed agent CLI or network required."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from agent_taskboard import (
    checks, cli, completion, config, doctor, export, gitops, lint, mcp_install,
    prompts, render, runner, sessions, sheet,
)
from agent_taskboard.adapters.base import Session, SessionEvent
from tests.test_iter17_watch_and_perf import BoardFixture


class StackTests(unittest.TestCase):
    def detect(self, expected, files, *dirs, windows=False, executable=()):
        with self.subTest(files=files, dirs=dirs, windows=windows), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in dirs:
                (root / name).mkdir()
            for name, content in files.items():
                (root / name).write_text(content, encoding="utf-8")
            for name in executable:
                (root / name).chmod(0o755)
            with patch.object(config, "os", wraps=os) as platform:
                platform.name = "nt" if windows else "posix"
                self.assertEqual(config.detect_test_command(root)[0], expected)

    def test_node_managers_and_custom_scripts(self):
        for manager, command, jest in (
            ("yarn", "yarn test", "yarn jest"), ("pnpm", "pnpm test", "pnpm exec jest"),
            ("bun", "bun run test", "bun test"), ("npm", "npm test", "npx jest"),
        ):
            package = {"packageManager": manager + "@1.2.3", "devDependencies": {"jest": "1"}}
            self.detect(jest, {"package.json": json.dumps(package), "bun.lock": ""})
            package["scripts"] = {"test": "custom"}
            self.detect(command, {"package.json": json.dumps(package)})
        self.detect("bun run test", {"bun.lock": "", "package.json": '{"scripts":{"test":"custom"}}'})

    def test_stacks_and_wrappers(self):
        for marker, command in (
            ("go.work", "go test ./..."), ("deno.json", "deno test"), ("deno.jsonc", "deno test"),
            ("Package.swift", "swift test"), ("build.zig", "zig build test"),
            ("CMakeLists.txt", "ctest --output-on-failure"), ("phpunit.xml", "./vendor/bin/phpunit"),
            ("tox.ini", "tox"),
        ):
            self.detect(command, {marker: "", "Makefile": "test:"})
        self.detect("mvnw.cmd test", {"mvnw.cmd": "", "pom.xml": ""}, windows=True)
        self.detect("gradlew.bat test", {"gradlew.bat": "", "build.gradle.kts": ""}, windows=True)
        self.detect("bundle exec rake test", {"Gemfile": ""}, "test")
        self.detect("bundle exec rspec", {"Gemfile": ""}, "spec", "test")
        self.detect("./vendor/bin/pest", {"composer.json": '{"require-dev":{"pestphp/pest":"*"}}'})
        self.detect("./vendor/bin/pest", {"tests/Pest.php": ""}, "tests")
        self.detect("composer test", {"composer.json": '{"scripts":{"test":["custom"]}}', "phpunit.xml": ""})

    @unittest.skipIf(os.name == "nt", "POSIX executable modes")
    def test_wrapper_permissions_and_symlinks(self):
        for wrapper, project, fallback in (("gradlew", "build.gradle", "gradle"), ("mvnw", "pom.xml", "mvn")):
            files = {wrapper: "", project: ""}
            self.detect(f"./{wrapper} test", files, executable=[wrapper])
            self.detect(f"{fallback} test", files)
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / project).touch()
                (root / project).chmod(0o755)
                (root / wrapper).symlink_to(root / project)
                self.assertEqual(config.detect_test_command(root)[0], f"{fallback} test")

    def test_windows_wrapper_launch_uses_task_checkout(self):
        with (tempfile.TemporaryDirectory() as tmp, patch.object(cli, "os", wraps=os) as platform,
              patch.object(cli.subprocess, "CREATE_NEW_PROCESS_GROUP", 512, create=True),
              patch.object(cli.subprocess, "Popen") as spawn):
            platform.name = "nt"
            root = Path(tmp).resolve()
            spawn.return_value.communicate.return_value = ("ok", None)
            spawn.return_value.returncode = 0
            for token in ("mvnw.cmd", "gradlew.bat", "./mytool.exe", "git"):
                path = root / token
                path.touch()
                cli._run_test(f"{token} test", root, 5)
                expected = token if token == "git" else str(path)
                self.assertEqual(spawn.call_args.args[0], [expected, "test"])
                self.assertEqual(spawn.call_args.kwargs["cwd"], str(root))

    def test_go_workspace_patterns(self):
        work = 'go 1.23\nuse ./a // module A\nuse (\n\t"./b"\n ./c/d\n ./a\n)\n'
        self.detect("go test ./a/... ./b/... ./c/d/...", {"go.work": work})
        self.detect('go test "./a b/..."', {"go.work": 'use "./a b"'})
        self.detect("go test ./...", {"go.work": work, "go.mod": ""})
        for text in ("", work.ljust(65537), "use ../outside\nuse /tmp\nuse ./x;echo"):
            self.detect("go test ./...", {"go.work": text})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "go.work").write_text("use ./linked/sub\nuse ./local\n", encoding="utf-8")
            try:
                (root / "linked").symlink_to(root.parent, target_is_directory=True)
            except OSError:
                if os.name != "nt":
                    raise
            else:
                self.assertEqual(config.detect_test_command(root)[0], "go test ./local/...")

    def test_test_command_aliases(self):
        for value in ("", "pytest"):
            for keys in (["test"], ["test_command"], ["test", "test_command"]):
                raw = "\n".join(f'{key} = "{value}"' for key in keys)
                cfg = config.parse_config(Path("."), raw.encode())
                self.assertEqual(cfg.test, value)
                self.assertNotIn("test_command", cfg.extra)
        with self.assertRaisesRegex(config.ConfigError, "test.*test_command"):
            config.parse_config(Path("."), b'test = ""\ntest_command = "pytest"')

    def test_python_markers_and_unknown(self):
        for marker, command in (("uv.lock", "uv run pytest"), ("poetry.lock", "poetry run pytest")):
            self.detect(command, {marker: "", "pytest.ini": ""})
        self.detect("pytest", {"requirements-dev.txt": "pytest>=8"})
        for marker in ("requirements.txt", "requirements-test.txt", "pyproject.toml", "tests/test_x.py"):
            self.detect("python3 -m unittest discover -s tests", {marker: ""}, "tests")
        self.detect("python3 -m unittest discover", {"src/app.py": ""}, "src")
        make = {"Makefile": "test: build", "pyproject.toml": ""}
        self.detect("make test", make)
        self.detect("make test", {**make, "tests/manual.md": ""}, "tests")
        self.detect(config.DEFAULTS["test"], {**make, "tests/unit/x_test.py": ""}, "tests", "tests/unit")
        self.detect("", {"README.md": "", "requirements.txt": "sphinx"})
        self.detect("", {"README.md": "", "tests/manual.md": ""}, "tests")
        self.detect("", {"pyproject.toml": "# no test framework"})

    def test_platform_presets_and_quoted_agy(self):
        with patch.object(runner, "os", wraps=os) as platform:
            platform.name = "nt"
            for name, item in runner._presets().items():
                with self.subTest(name=name):
                    cmd = runner.render_command(item["command"], {"prompt_file": r"C:\a b\p.md"})
                    self.assertNotIn("$(", cmd)
                    self.assertIn(r'"C:\a b\p.md"', cmd)
                    self.assertNotIn("--model", cmd)
            argv = runner._agy_argv(r'"C:\Program Files\agy.exe" --model "my model" < {prompt_file}')
            self.assertEqual(argv[:3], [r"C:\Program Files\agy.exe", "--model", "my model"])
            self.assertEqual(runner._agy_argv('agy --model="my model"')[:2], ["agy", "--model=my model"])
            with self.assertRaisesRegex(config.ConfigError, "quoting"):
                runner._agy_argv('agy --model="unfinished')
            platform.name = "posix"
            for name in ("claude", "gemini", "opencode"):
                self.assertIn("$(cat {prompt_file})", runner._presets()[name]["command"])

    def test_disabled_rework_in_both_languages(self):
        task = sheet.Sheet("T001", "Docs", "rework", body="\n## Rework\nFix docs\n")
        for lang, example, counts, disabled in (
            ("en", "tests pass", "passed/failed counts", "no test command configured"),
            ("zh", "测试通过", "通过/失败", "未配置测试命令"),
        ):
            text = prompts.render_prompt(task, ".", "docs", "", lang=lang)
            self.assertIn(disabled, text)
            self.assertIn("atb check T001", text)
            enabled = prompts.render_prompt(task, ".", "docs", "pytest", lang=lang)
            for token in (example, counts, "--test"):
                self.assertNotIn(token, text)
                self.assertIn(token, enabled)

    def test_import_budget(self):
        counts = doctor._startup_modules()
        self.assertEqual([counts[k] for k in ("cli_parser", "mcp_server", "mcp_scan",
                                              "top_tui", "adapters_load")], [6, 3, 3, 10, 3])
        self.assertIs(counts["sqlite3_loaded"], False)


class BoardTests(BoardFixture):
    def invoke(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = cli.main(list(args))
        self.assertEqual(result, code, (args, out.getvalue(), err.getvalue()))
        return out.getvalue()

    def save(self, task):
        self.path.with_name(task.id + ".md").write_text(sheet.dump(task), encoding="utf-8")

    def test_incomplete_batch_in_all_formats(self):
        self.task.base = self.tip
        self.task.extra["worktree"] = "absent"
        self.save(self.task)
        self.save(sheet.Sheet("T002", "no base", "review", branch="main"))
        self.save(sheet.Sheet("T003", "no branch", "rework", base=self.tip))
        self.path.with_name("T004.md").write_text('+++\nstatus = "doing"\ntitle = [\n+++', encoding="utf-8")
        self.save(sheet.Sheet("T005", "inactive", "todo"))
        self.path.with_name("T006.md").write_text(sheet.dump(self.task), encoding="utf-8")
        expected = {"T001", "T002", "T003", "T004", "T006"}
        for strict in (False, True):
            args = ["check", "--all"] + (["--strict"] if strict else [])
            data = json.loads(self.invoke(*args, "--json", code=int(strict)))
            self.assertEqual(data["ok"], not strict)
            self.assertEqual({r["id"] for r in data["tasks"] + data.get("skipped", [])}, expected)
            if strict:
                self.assertTrue(all(not r["ok"] and r["error"] for r in data["tasks"]))
            for fmt in ("text", "github", "sarif"):
                output = self.invoke(*args, "--format", fmt, code=int(strict))
                for token in (*expected, "base", "branch", "missing_worktree", "Malformed"):
                    self.assertIn(token, output)
                self.assertNotIn("T005", output)
                if fmt == "sarif":
                    results = json.loads(output)["runs"][0]["results"]
                    self.assertEqual(len(results), len(expected))
                    self.assertEqual({r["level"] for r in results}, {"error" if strict else "warning"})
                if fmt == "github":
                    self.assertEqual(output.count("::error " if strict else "::warning "), len(expected))
        single = json.loads(self.invoke("check", "T001", "--strict", "--json", code=1))
        self.assertTrue(single["missing_worktree"])
        self.assertFalse(single["ok"])

    def test_strict_uppercase_and_invalid_metadata(self):
        self.path.unlink()
        upper = self.path.with_name("T1.MD")
        upper.write_text(sheet.dump(sheet.Sheet("T1", "missing", "doing", branch="main")), encoding="utf-8")
        self.task.base = "no-such-base"
        self.save(self.task)
        self.path.with_name("T2.md").write_text(
            sheet.dump(sheet.Sheet("T2", "bad", "todo")).replace("+++", "+++BAD", 1), encoding="utf-8")
        self.save(sheet.Sheet("T3", "both missing", "doing", base=self.tip, branch="missing/branch"))
        for fmt in ("text", "json", "github", "sarif"):
            output = self.invoke("check", "--all", "--strict", "--format", fmt, code=1)
            for token in ("T1", "Missing base", "T001", "Recorded base", "T2", "Malformed",
                          "T3", "branch does not exist", "missing_worktree"):
                self.assertIn(token, output)
            if fmt == "json":
                rows = {item["id"]: item for item in json.loads(output)["tasks"]}
                self.assertEqual(set(rows), {"T1", "T001", "T2", "T3"})
                self.assertIn("Missing base", rows["T1"]["error"])
                self.assertTrue(rows["T3"]["missing_worktree"])
        single = json.loads(self.invoke("check", "T001", "--strict", "--json", code=1))
        self.assertIn("base", single["error"])

    def test_uppercase_symlink_rejected(self):
        try:
            self.path.with_name("T2.MD").symlink_to(self.path)
        except OSError as exc:
            self.skipTest(str(exc))
        data = json.loads(self.invoke("check", "--all", "--strict", "--json", code=1))
        self.assertIn("Malformed", next(r["error"] for r in data["tasks"] if r["id"] == "T2"))

    def test_resolution_loops_are_structured_findings(self):
        resolve = Path.resolve

        def loop(path, *args, **kwargs):
            if path == blocked:
                raise RuntimeError("symlink loop")
            return resolve(path, *args, **kwargs)

        self.task.base = self.tip
        self.save(self.task)
        with patch.object(Path, "resolve", loop):
            for blocked, reason in ((self.path, "Malformed"), (self.path.parent, "Cannot resolve")):
                for fmt in ("text", "json", "github", "sarif"):
                    for flags, code in (([], 0), (["--strict"], 1)):
                        output = self.invoke("check", "--all", "--format", fmt, *flags, code=code)
                        self.assertIn(reason, output)
        with patch.object(checks, "resolve_worktree", side_effect=RuntimeError("symlink loop")):
            for fmt in ("text", "json", "github", "sarif"):
                output = self.invoke("check", "--all", "--strict", "--format", fmt, code=1)
                self.assertIn("T001", output)
                self.assertIn("symlink loop", output)

    def test_preflight_before_start(self):
        self.task.status = "todo"
        self.task.branch = ""
        self.task.extra.clear()
        self.save(self.task)
        original = self.path.read_bytes()
        bad = ["echo {typo}", 'echo "{title}"', "atb-nonexistent-2fa16", "echo 'broken",
               "echo \x00bad", "env KEY=value agent-unknown-i27"]
        if os.name == "nt":
            bad.append("call agent-unknown-i27")
        else:
            bad.extend(["exec agent-unknown-i27", "exec env KEY=1 agent-unknown-i27", "echo ok |", "echo ok &&"])
        self.enterContext(patch.object(cli, "_start_task", side_effect=AssertionError))
        for extra in [[], *(["--cmd", cmd] for cmd in bad)]:
            with self.subTest(extra=extra):
                self.invoke("run", "T001", "--start", *extra, code=2)
                self.assertEqual(self.path.read_bytes(), original)
                self.assertFalse((self.board / "agent-runs").exists())
                self.assertFalse((self.repo.parent / "repo-tasks/T001").exists())
                self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main")

    def test_relative_runner_checked_at_prospective_base(self):
        self.task.status, self.task.branch = "todo", ""
        self.task.extra.clear()
        self.save(self.task)
        path = self.repo / ("agent.cmd" if os.name == "nt" else "agent")
        path.write_text("@echo ok\n" if os.name == "nt" else "#!/bin/sh\necho ok\n", encoding="utf-8")
        path.chmod(0o755)
        args = ("run", "T001", "--start", "--cmd", os.path.join(".", path.name))
        with patch.object(cli, "_start_task", side_effect=AssertionError):
            self.invoke(*args, code=2)
            self.git("add", "--chmod=+x", path.name)
            self.git("commit", "-qm", "add local runner")
            self.task.base = self.tip
            self.save(self.task)
            self.invoke(*args, code=2)
        self.task.base = ""
        self.save(self.task)
        path.unlink()
        result = json.loads(self.invoke(*args, "--json"))
        self.assertTrue(result["started"])
        self.assertIn("ok", result["output_tail"])

    @unittest.skipIf(os.name == "nt", "POSIX command substitutions")
    def test_preflight_under_apostrophe_path(self):
        repo = self.repo / "John's Docs"
        repo.mkdir()
        cfg = config.Config(repo_root=repo)
        task = sheet.Sheet("T001", "Docs", "todo")
        for preset in ("claude", "gemini", "opencode"):
            with patch.object(runner, "find_runner_binary", return_value=preset) as find:
                runner.validate_start(repo, cfg, task, preset=preset)
                find.assert_called_once_with(preset)
        with patch.object(runner.subprocess, "run", side_effect=FileNotFoundError):
            with self.assertRaisesRegex(config.ConfigError, "/bin/sh"):
                runner.validate_start(repo, cfg, task, cmd_override="echo ok")

    def test_runner_and_discovery_ignore_git_redirects(self):
        self.git("branch", "-m", "working")
        self.cfg.write_text('target = "working"\n', encoding="utf-8")
        self.task.status, self.task.branch = "todo", ""
        self.task.extra.clear()
        self.save(self.task)
        redirects = {name: str(self.repo / "absent") for name in (
            "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
            "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        )}
        with patch.dict(os.environ, redirects, ATB_MARK="preserved"):
            self.assertEqual(config.detect_target_branch(self.repo), "working")
            env = runner._runner_subprocess_env()
            self.assertFalse(redirects.keys() & env.keys())
            self.assertEqual(env["ATB_MARK"], "preserved")
            result = json.loads(self.invoke("run", "T001", "--start", "--cmd", "git branch --show-current", "--json"))
            self.assertEqual(result["output_tail"].strip(), "test/example")
            self.assertEqual(os.environ["GIT_DIR"], redirects["GIT_DIR"])

    def test_wrong_branch_cannot_resume_or_run_tests(self):
        self.task.status = "rework"
        self.task.base = self.tip
        self.task.branch = "other"
        self.git("branch", self.task.branch)
        self.save(self.task)
        with patch.object(cli, "_run_test", side_effect=AssertionError):
            self.invoke("run", "T001", "--start", "--cmd", "echo ok", code=2)
            self.assertEqual(cli._load_task(self.repo, "T001").status, "rework")
            data = json.loads(self.invoke("check", "--all", "--strict", "--test", "--json", code=1))
            self.assertIn("expected branch", data["tasks"][0]["error"])
        self.assertFalse((self.board / "agent-runs").exists())

    def test_agent_display_and_branch(self):
        self.invoke("new", "Write docs", "--agent", "John Doe", "--no-lint")
        preview = json.loads(self.invoke("run", "T002", "--dry-run", "--cmd", "echo {branch}", "--json"))
        self.assertIn("john-doe/write-docs", preview["command"])
        self.invoke("start", "T002", "--no-lint")
        task = cli._load_task(self.repo, "T002")
        self.assertEqual((task.agent, task.branch), ("John Doe", "john-doe/write-docs"))
        for name in ("中文", " --- ", ".bad.lock//a ?*..[]:@{~^"):
            branch = cli._render_branch("{agent}/{slug}", name, "work")
            self.assertEqual(self.git("check-ref-format", "--branch", branch), branch)

    def test_detached_target_order(self):
        self.git("branch", "-m", "trunk")
        self.git("checkout", "--detach", "-q")
        self.assertEqual(config.detect_target_branch(self.repo), "trunk")
        self.git("branch", "-m", "trunk", "release/custom")
        self.assertEqual(config.detect_target_branch(self.repo), "release/custom")
        self.git("branch", "develop")
        self.assertEqual(config.detect_target_branch(self.repo), "develop")
        self.git("branch", "main")
        self.git("update-ref", "refs/remotes/origin/develop", self.tip)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
        self.assertEqual(config.detect_target_branch(self.repo), "develop")

    def test_no_test_mode_and_overrides(self):
        self.cfg.unlink()
        self.assertEqual(json.loads(self.invoke("init", "--json"))["test"], "")
        self.git("add", ".gitignore")
        self.git("commit", "-qm", "board ignores")
        self.task.base = self.tip
        self.task.status = "review"
        self.save(self.task)
        cfg = config.load_config(self.repo)
        with patch.object(cli, "_run_test", side_effect=AssertionError):
            data = json.loads(self.invoke("check", "T001", "--test", "--json"))
        self.assertTrue(data["ok"])
        self.assertEqual(data["test_skipped"], "no test command configured")
        self.assertNotIn("test", data)
        self.assertNotIn("home_writes", data)
        self.assertIsNone(checks.last_test_record(self.repo, "T001"))
        self.assertTrue(render.evaluate_readiness(task_id="T001", test_command="")[0])
        self.assertFalse(render.evaluate_readiness(task_id="T001", test_command="pytest")[0])
        self.assertFalse(render.evaluate_readiness(task_id="T001", test_command="", outside=["bad"])[0])
        self.assertEqual(cli._done_blockers(self.task, cfg, self.repo), [])
        for command in ("review", "pr"):
            data = json.loads(self.invoke(command, "T001", "--json"))
            self.assertTrue(data["ready"])
            self.assertEqual(data["test"]["state"], "disabled")
            self.assertIs(data["test"]["passed"], False)
            self.assertIsNone(data["test"]["last_run"])
            self.assertIsNone(data["test"]["next_step"])
            self.assertIs(data["test"]["stale"], False)
        cli._append_run(self.repo, "T001", "old", {"exit_code": 1, "duration": 0, "output": ""})
        history = self.invoke("report", "T001", "--lang", "en")
        self.assertIn("Tests disabled", history)
        self.assertIn("Failed (exit 1)", history)
        self.assertEqual(cli._done_blockers(self.task, cfg, self.repo), [])
        for default, override in [("pytest", ""), ("", "pytest")]:
            cfg.test, self.task.test = default, override
            self.assertTrue(cli._done_blockers(self.task, cfg, self.repo))
            self.save(self.task)
            self.cfg.write_text(config.render_config_toml(test=cfg.test), encoding="utf-8")
            self.assertFalse(json.loads(self.invoke("review", "T001", "--json"))["ready"])

    def test_test_command_change_blocks_review_pr_and_merge(self):
        self.path.unlink()
        self.invoke("new", "Docs", "--agent", "writer", "--allow", "*.md")
        self.invoke("start", "T001")
        self.invoke("review", "T001")
        task = cli._load_task(self.repo, "T001")
        cfg = config.load_config(self.repo)
        record = {"head_sha": self.tip, "exit_code": 0, "dirty": False}
        cfg.test = "pytest"
        for legacy in ({}, {"command": ""}, {"command": " pytest  "}):
            with patch.object(checks, "last_test_record", return_value=record | legacy):
                self.assertTrue(checks.evaluate_test_evidence(self.repo, cfg, task)["passed"])
        cli._append_run(self.repo, task.id, "true", record | {"duration": 0.0, "output": ""})
        for cfg.test, task.test in (("pytest", ""), ("", "pytest"), ("true", "pytest")):
            self.cfg.write_text(config.render_config_toml(test=cfg.test), encoding="utf-8")
            self.save(task)
            evidence = checks.evaluate_test_evidence(self.repo, cfg, task)
            self.assertFalse(evidence["passed"])
            self.assertIn("command changed", evidence["reason"])
            self.assertEqual(evidence["next_step"], "atb check T001 --test")
            self.assertTrue(cli._done_blockers(task, cfg, self.repo))
            for command in ("review", "pr"):
                data = json.loads(self.invoke(command, task.id, "--json"))
                self.assertFalse(data["ready"])
                self.assertEqual(data["test"]["state"], "stale")
            with patch.object(gitops, "merge_no_ff", side_effect=AssertionError):
                self.invoke("done", task.id, "--merge", code=1)

    def test_docs_task_can_merge_without_fabricating_a_run(self):
        self.cfg.write_text('test_command = ""\n', encoding="utf-8")
        self.path.unlink()
        self.invoke("new", "Docs", "--agent", "writer", "--allow", "*.md")
        worktree = Path(json.loads(self.invoke("start", "T001", "--json"))["worktree"])
        (worktree / "README.md").write_text("# Docs", encoding="utf-8")
        self.git("-C", str(worktree), "add", "README.md")
        self.git("-C", str(worktree), "commit", "-qm", "docs")
        self.invoke("review", "T001")
        self.invoke("done", "T001", "--merge")
        self.assertEqual(cli._load_task(self.repo, "T001").status, "done")
        self.assertTrue((self.repo / "README.md").exists())
        self.assertIsNone(checks.last_test_record(self.repo, "T001"))

    def test_ids_across_list_completion_attribution_lint_and_export(self):
        self.path.unlink()
        ids = ["1A-2", "BUG-42", "FEAT-1", "FEAT-2", "FEAT-10", "T999", "T1000", "TASK-01"]
        for tid in reversed(ids):
            task = sheet.Sheet(tid, "Example", "todo", body=f"\natb check {tid}9\n")
            self.save(task)
            self.assertEqual(len(lint._check_id_mismatch(task)), 1)
            event = SessionEvent(datetime.now(timezone.utc), f"atb check {tid}", {"total": 1})
            session = Session("test", "id", events=[event])
            segment, = sessions.segment_session(session, [], {}, {}, set(ids))
            self.assertEqual((segment.task_id, segment.basis), (tid, sessions.BASIS_COMMAND))
            self.git("commit", "--allow-empty", "-qm", f"Merge example/docs ({tid}: test)")
        mixed = sheet.Sheet("FEAT-1", "Example", "todo", body="\natb check 1A-2\n")
        self.assertEqual(len(lint._check_id_mismatch(mixed)), 1)
        self.assertEqual([r["id"] for r in json.loads(self.invoke("list", "--json"))], ids)
        self.assertEqual([r[0] for r in completion.complete_task_ids(self.repo)], ids)
        self.assertEqual(set(export._merge_map(self.repo, config.load_config(self.repo))), set(ids))

    def test_generic_mcp_and_locations(self):
        target = self.repo / "custom client.json"
        args = ["mcp", "--install", "generic"]
        self.invoke(*args, code=2)
        with patch.object(mcp_install, "run", side_effect=AssertionError):
            for a, b in (("--target", "--config"), ("--config", "--target")):
                self.invoke(*args, a, str(target), b, "different", "--apply", code=2)
        self.invoke(*args, "--config", str(target), "--target", "./" + target.name)
        plan = json.loads(self.invoke(*args, "--config", str(target), "--dry-run", "--json"))
        self.assertFalse(plan["applied"])
        self.assertFalse(target.exists())
        target.write_text('{"other": 1}', encoding="utf-8")
        result = json.loads(self.invoke(*args, "--target", str(target), "--apply", "--json"))
        self.assertEqual(json.loads(Path(result["backup_path"]).read_text(encoding="utf-8")), {"other": 1})
        doc = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(doc["other"], 1)
        entry = doc["mcpServers"]["agent-taskboard"]
        self.assertEqual((entry["command"], entry["args"][0]), ("atb", "mcp"))
        self.invoke("mcp", "--uninstall", "generic", "--config", str(target), "--apply")
        self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["mcpServers"], {})
        with patch.dict(os.environ, XDG_CONFIG_HOME=str(self.repo / "xdg"), APPDATA=str(self.repo / "app")):
            for platform, name, base in (("linux", "posix", self.repo / "xdg"),
                                         ("win32", "nt", self.repo / "app"),
                                         ("darwin", "posix", Path.home() / ".config")):
                with patch.object(sys, "platform", platform), patch.object(mcp_install, "os", wraps=os) as env:
                    env.name = name
                    env.environ = os.environ
                    self.assertEqual(mcp_install._target("opencode", "user", None, None),
                                     base / "opencode/opencode.json")
                    self.assertEqual(mcp_install._target("opencode", "project", None, self.repo),
                                     self.repo / "opencode.json")

    def test_whitespace_test_override_cannot_bypass_required_tests(self):
        self.cfg.write_text('target = "main"\ntest = "pytest"\n', encoding="utf-8")
        raw = '+++\nid = "T001"\ntitle = "Whitespace"\nstatus = "review"\nbranch = "b/t001"\nbase = "' + ("a" * 40) + '"\ntest = "   "\n+++\n\n## Acceptance\n- [x] ok\n'
        parsed = sheet.parse(raw)
        self.assertEqual(parsed.test, "")
        cfg = config.Config(repo_root=self.repo, target="main", test="pytest")
        in_memory = sheet.Sheet("T001", "Whitespace", "review", branch="b/t001", base="a" * 40, test="   ")
        self.assertEqual(checks.effective_test_command(in_memory, cfg), "pytest")
        # Missing, failed, and mismatched-command records must all block merge.
        head = "b" * 40
        ev_missing = checks.evaluate_test_evidence(self.repo, cfg, in_memory, current_head=head, head_resolved=True)
        self.assertEqual(ev_missing["state"], "missing")
        self.assertFalse(ev_missing["passed"])
        runs = self.repo / ".taskboard" / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        for rec, expected_state in (
            ({"timestamp": "2026-01-01T00:00:00Z", "command": "pytest", "exit_code": 1, "head_sha": head, "passed": False}, "failed"),
            ({"timestamp": "2026-01-01T00:00:00Z", "command": "true", "exit_code": 0, "head_sha": head, "passed": True}, "stale"),
        ):
            (runs / "T001.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
            ev = checks.evaluate_test_evidence(self.repo, cfg, in_memory, current_head=head, head_resolved=True)
            self.assertEqual(ev["state"], expected_state)
            self.assertFalse(ev["passed"])

    def test_runner_preflight_rejects_bad_wrappers_and_accepts_worktree_bin(self):
        self.cfg.write_text('target = "main"\ntest = ""\n', encoding="utf-8")
        self.path.unlink()
        script = self.repo / "scripts" / "ok.sh"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        if os.name != "nt":
            script.chmod(0o755)
        self.git("add", "scripts/ok.sh")
        self.git("commit", "-qm", "add tracked runner script")
        self.invoke("new", "Wrapper", "--agent", "dev")
        cfg = config.load_config(self.repo)
        task = sheet.parse((self.repo / ".taskboard" / "tasks" / "T001.md").read_text(encoding="utf-8"))
        if os.name != "nt":
            for bad in (
                "./missing-i27/env echo",
                "exec ./missing-i27/env git",
                "env PATH=/missing-i27 git",
                "PATH=/missing-i27 env /bin/echo",
                "env -i git",
                "env -u PATH git",
                "env -P /missing-i27 git --version",
                "env -S 'agent-unknown-i27' echo",
                "env -Sagent-unknown-i27 echo",
                "env PATH=/missing-i27 exec /bin/echo OK",
                "env PATH=/missing-i27 command /bin/echo OK",
                "env exec /bin/echo OK",
                "env command agent-unknown-i27",
                "command command agent-unknown-i27",
                "/usr/bin/command agent-unknown-i27",
                "env /usr/bin/command agent-unknown-i27",
                "env /usr/bin/COMMAND agent-unknown-i27",
                "/usr/bin/ENV agent-unknown-i27",
                "exec /usr/bin/command agent-unknown-i27",
                "exec /usr/bin/Command agent-unknown-i27",
                "command /usr/bin/command agent-unknown-i27",
                "'FOO=1' /bin/echo OK",
                r"FOO\=1 /bin/echo OK",
                "'$I27_BIN' OK",
                r"\$I27_BIN OK",
                "/bin/echo\rOK",
                "env FOO=$I27_LABEL /bin/echo OK",
                "env FOO=x$IFS/agent-unknown-i27 /bin/echo OK",
                "env FOO=$I27_LA\\\nBEL /bin/echo OK",
                '"/bin/echo$ATB_TASK_ID" OK',
                'env PATH="/bin$ATB_TASK_ID" echo OK',
                '"/bin/echo$ATB_RUN_ID" OK',
                '"/bin/echo$OPTERR" OK',
                "/bin/echo$I27_SUFFIXé OK",
                "exec PATH=/missing-i27 /bin/echo OK",
                "command PATH=/missing-i27 /bin/echo OK",
                "env --ignore-environment /bin/echo OK",
                "env --unset=FOO /bin/echo OK",
                "env -u FOO=1 /bin/echo OK",
                "command agent-unknown-i27",
                "command -v git",
                "{worktree}/scripts/missing.sh",
            ):
                with patch.dict(
                    os.environ,
                    {
                        "I27_BIN": "/bin/echo",
                        "I27_LABEL": "demo agent-unknown-i27",
                        "I27_SUFFIX": "-missing-i27",
                        "IFS": ",",
                    },
                ), patch.object(cli, "_start_task", side_effect=AssertionError(bad)):
                    self.invoke("run", "T001", "--start", "--cmd", bad, code=2)
            with patch.dict(
                os.environ,
                {"I27_BIN": "/bin/echo", "I27_LABEL": "demo agent-unknown-i27", "I27_SUFFIX": "-missing-i27"},
            ):
                for good in (
                    'FOO="1" /bin/echo OK',
                    "env 'FOO=1' /bin/echo OK",
                    '"$I27_BIN" OK',
                    'env FOO="$I27_LABEL" /bin/echo OK',
                    "FOO=$I27_LABEL /bin/echo OK",
                ):
                    self.assertIsNone(runner.validate_start(self.repo, cfg, task, cmd_override=good))
            # Preflight must expand $PATH against _runner_subprocess_env() (matching execute_run).
            with patch.object(runner, "_mac_bundled_codex_dir", return_value="/opt/codex-bundle"), patch.dict(
                os.environ, {"PATH": "/bin"}
            ):
                with self.assertRaisesRegex(config.ConfigError, "runner executable not found"):
                    runner.validate_start(self.repo, cfg, task, cmd_override='"$PATH/echo" OK')
            # Relative PATH entries must resolve against the task checkout, never caller cwd,
            # and must validate intermediate directory components before collapsing `..`.
            (self.repo / "README.md").write_text("# readme\n", encoding="utf-8")
            self.git("add", "README.md")
            self.git("commit", "-qm", "add readme")
            prev_cwd = os.getcwd()
            try:
                os.chdir(script.parent)
                for bad_rel in (
                    "PATH=. ok.sh",
                    "PATH=README.md/../scripts ok.sh",
                    "PATH=missing-i27/../scripts ok.sh",
                    "./README.md/../scripts/ok.sh",
                    "{worktree}/README.md/../scripts/ok.sh",
                    "./scripts/ok.sh/",
                    "./scripts/ok.sh/.",
                    "{worktree}/scripts/ok.sh/",
                    "./scripts/../scripts/ok.sh/.",
                    "/bin/echo/",
                    "/bin/echo/.",
                ):
                    with self.assertRaises(config.ConfigError, msg=bad_rel):
                        runner.validate_start(self.repo, cfg, task, cmd_override=bad_rel)
                with patch.dict(os.environ, {"PATH": f".{os.pathsep}{os.environ.get('PATH', '')}"}):
                    with self.assertRaisesRegex(config.ConfigError, "runner executable not found"):
                        runner.validate_start(self.repo, cfg, task, cmd_override="ok.sh")
                for good_rel in ("PATH=scripts ok.sh", "PATH=scripts/../scripts ok.sh"):
                    self.assertIsNotNone(
                        runner.validate_start(self.repo, cfg, task, cmd_override=good_rel)
                    )
            finally:
                os.chdir(prev_cwd)
            pinned = runner.validate_start(self.repo, cfg, task, cmd_override="{worktree}/scripts/ok.sh")
            self.assertIsNotNone(pinned)

    def test_missing_windows_wrapper_and_uppercase_ci_locations(self):
        # Missing Windows checkout-local wrappers must fail explicitly (exit 127), never fall back.
        fake_os = type("FakeWinOS", (), {"name": "nt"})()
        with (patch.object(cli, "os", fake_os),
              patch.object(cli.gitops, "rev_parse", return_value="a" * 40),
              patch.object(cli.gitops, "uncommitted_files", return_value=[]),
              patch.object(cli.subprocess, "Popen", side_effect=AssertionError("must not spawn"))):
            for cmd in ("mvnw.cmd test", "gradlew.bat test", "./mytool.exe test"):
                res = cli._run_test(cmd, self.repo, 5, lang="en")
                self.assertEqual(res["exit_code"], 127, cmd)
                self.assertIn("not found in worktree", res["output"])
        # Uppercase T1.MD preserves exact filename in GitHub annotations and SARIF URIs,
        # including when T1.MD and T1.md coexist on a case-sensitive filesystem.
        self.cfg.write_text('target = "main"\ntest = ""\n', encoding="utf-8")
        self.path.unlink()
        upper = self.repo / ".taskboard" / "tasks" / "T1.MD"
        upper.write_text(
            '+++\nid = "T1"\ntitle = "Upper"\nstatus = "doing"\nbranch = "b/t1"\nbase = ""\n+++\n',
            encoding="utf-8",
        )
        gh_out = self.invoke("check", "--all", "--strict", "--format", "github", code=1)
        self.assertIn("file=.taskboard/tasks/T1.MD", gh_out)
        sarif_doc = json.loads(self.invoke("check", "--all", "--strict", "--format", "sarif", code=1))
        uris = [
            loc["physicalLocation"]["artifactLocation"]["uri"]
            for run in sarif_doc["runs"]
            for res in run["results"]
            for loc in res.get("locations", [])
        ]
        self.assertIn(".taskboard/tasks/T1.MD", uris)
        # Simulated case-sensitive coexistence of T1.MD and T1.md in both directions.
        tasks_dir = self.repo / ".taskboard" / "tasks"
        valid_body = '+++\nid = "T1"\ntitle = "Valid"\nstatus = "doing"\nbranch = "b/t1"\nbase = ""\n+++\n'
        broken_body = '+++\nid = "T1"\ntitle = [\n+++\n'
        for bad_name, good_name in (("T1.MD", "T1.md"), ("T1.md", "T1.MD")):
            class _FakeSheetPath:
                def __init__(self, name, text):
                    self.name = name
                    self.stem = Path(name).stem
                    self._text = text
                    self._real = tasks_dir / name

                def is_symlink(self):
                    return False

                def is_file(self):
                    return True

                def resolve(self):
                    return tasks_dir.resolve() / self.name

                def read_text(self, encoding="utf-8"):
                    return self._text

            fake_entries = [_FakeSheetPath(bad_name, broken_body), _FakeSheetPath(good_name, valid_body)]
            orig_iterdir = Path.iterdir

            def _iterdir(p, _entries=fake_entries):
                return iter(_entries) if p == tasks_dir else orig_iterdir(p)

            with patch.object(Path, "iterdir", _iterdir):
                for strict in (False, True):
                    args = ["check", "--all"] + (["--strict"] if strict else [])
                    gh = self.invoke(*args, "--format", "github", code=int(strict))
                    gh_lines = gh.splitlines()
                    self.assertTrue(any(
                        f"file=.taskboard/tasks/{bad_name}," in ln and "T1: Malformed" in ln
                        for ln in gh_lines
                    ), gh)
                    self.assertTrue(any(
                        f"file=.taskboard/tasks/{good_name}," in ln and "T1: Missing base" in ln
                        for ln in gh_lines
                    ), gh)
                    sarif = json.loads(self.invoke(*args, "--format", "sarif", code=int(strict)))
                    by_msg = {
                        r["message"]["text"]: r["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
                        for r in sarif["runs"][0]["results"]
                    }
                    self.assertTrue(any(
                        "Malformed" in msg and uri == f".taskboard/tasks/{bad_name}"
                        for msg, uri in by_msg.items()
                    ), by_msg)
                    self.assertTrue(any(
                        "Missing base" in msg and uri == f".taskboard/tasks/{good_name}"
                        for msg, uri in by_msg.items()
                    ), by_msg)
