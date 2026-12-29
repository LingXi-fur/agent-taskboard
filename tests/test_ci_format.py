"""Wire formats, hostile payloads and real CLI checks on a disposable board."""

import io
import json
import os
import re
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent_taskboard import __version__, ci_format as ci, cli, completion, sheet
from tests.test_iter17_watch_and_perf import BoardFixture
from tests.test_zero_waste_runtime import _fresh


def lint_item(**updates):
    return dict({"id": "T001", "level": "warn", "rule": "empty-allow", "message": "Empty"}, **updates)


def uri(result):
    return result["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]


class SarifAssertions:
    def sarif(self, output):
        doc = json.loads(output)
        self.assertEqual(doc["$schema"], "https://json.schemastore.org/sarif-2.1.0.json")
        self.assertEqual(doc["version"], "2.1.0")
        run, = doc["runs"]
        driver = run["tool"]["driver"]
        self.assertEqual(driver["name"], "agent-taskboard")
        self.assertEqual(driver["version"], __version__)
        self.assertEqual(driver["informationUri"], "https://github.com/LingXi-fur/agent-taskboard")
        rules = driver["rules"]
        self.assertEqual([r["id"] for r in rules], sorted({r["ruleId"] for r in run["results"]}))
        for rule in rules:
            self.assertTrue(rule["shortDescription"]["text"])
            levels = {r["level"] for r in run["results"] if r["ruleId"] == rule["id"]}
            self.assertEqual(rule["defaultConfiguration"]["level"],
                             "error" if "error" in levels else "warning")
        for result in run["results"]:
            self.assertTrue(result["message"]["text"])
            self.assertIn(result["level"], ("error", "warning", "note"))
            self.assertIn("taskId", result["properties"])
        return run["results"]


class FormatTests(SarifAssertions, unittest.TestCase):
    def test_empty(self):
        self.assertEqual(ci.render_lint_github({"findings": []}), "")
        self.assertEqual(self.sarif(ci.render_lint_sarif({"findings": []})), [])
        for payload in ({"tasks": []}, {"id": "T001", "ok": True, "test": {"exit_code": 0}}):
            self.assertEqual(ci.render_check_github(payload), "")
            self.assertEqual(self.sarif(ci.render_check_sarif(payload)), [])

    def test_lint(self):
        payload = {"findings": [
            lint_item(rule="id-mismatch", level="error", message="Wrong ID"),
            lint_item(), lint_item(id="T002"),
        ]}
        lines = ci.render_lint_github(payload).splitlines()
        self.assertEqual(lines[0], "::error file=.taskboard/tasks/T001.md,"
                         "title=atb lint (id-mismatch)::T001 id-mismatch: Wrong ID")
        self.assertEqual(lines[1], "::warning file=.taskboard/tasks/T001.md,"
                         "title=atb lint (empty-allow)::T001 empty-allow: Empty")
        results = self.sarif(ci.render_lint_sarif(payload))
        self.assertEqual([r["ruleId"] for r in results],
                         ["atb/lint/id-mismatch", "atb/lint/empty-allow", "atb/lint/empty-allow"])
        self.assertEqual([r["level"] for r in results], ["error", "warning", "warning"])
        self.assertEqual(uri(results[-1]), ".taskboard/tasks/T002.md")
        self.assertEqual(results[-1]["properties"]["taskId"], "T002")

    def test_check_single_and_batch(self):
        task = {"id": "T001", "ok": False, "denied": ["src/中文 a%#?.py", "config"],
                "outside": ["docs/read me.md"], "uncommitted": ["a", "b"],
                "test": {"exit_code": 7, "output": "PRIVATE", "command": "PRIVATE"}}
        error = {"id": "T002", "ok": False, "error": "missing branch"}
        payload = {"tasks": [task, error], "ok": False}
        lines = ci.render_check_github(payload).splitlines()
        self.assertEqual(lines[:-1], ci.render_check_github(task).splitlines())
        self.assertEqual(lines[-1], ci.render_check_github(error))
        self.assertNotIn("PRIVATE", str(lines))
        self.assertIn("missing branch", lines[-1])
        self.assertIn("7", lines[3])
        rules = ["scope-denied", "scope-denied", "scope-outside", "test-failed",
                 "uncommitted", "task-error"]
        results = self.sarif(ci.render_check_sarif(payload))
        self.assertEqual(results[:-1], self.sarif(ci.render_check_sarif(task)))
        self.assertEqual(len(results), len(rules))
        self.assertNotIn("PRIVATE", str(results))
        self.assertEqual(uri(results[0]), "src/%E4%B8%AD%E6%96%87%20a%25%23%3F.py")
        self.assertEqual(uri(results[2]), "docs/read%20me.md")
        for i, (rule, result) in enumerate(zip(rules, results)):
            tid = "T002" if i == 5 else "T001"
            level = "warning" if i == 4 else "error"
            self.assertEqual(result["ruleId"], "atb/check/" + rule)
            self.assertEqual(result["level"], level)
            self.assertEqual(result["properties"]["taskId"], tid)
            label = "error" if i == 5 else rule
            self.assertIn(f"title=atb check ({tid} / {label})::", lines[i])
            self.assertTrue(lines[i].startswith(f"::{level} file="))
            if i >= 3:
                self.assertEqual(uri(result), f".taskboard/tasks/{tid}.md")
                self.assertIn(f"file={uri(result)},", lines[i])

    def test_isolated_home_failure_without_nonzero_test_exit(self):
        task = {"id": "T003", "test": {"exit_code": 0, "home_writes": True}}
        self.assertIn("HOME", ci.render_check_github(task))
        result, = self.sarif(ci.render_check_sarif(task))
        self.assertEqual(result["ruleId"], "atb/check/test-failed")

    def test_workflow_escaping(self):
        escape = "\x1b[31m\x1b[0m\x1b]0;SECRET\x07\x1b]8;;SECRET\x1b\\\x9b31m\x9dSECRET\x9c"
        controls = "\x00\x01\x08\x0b\x0c\x0e\x1f\x7f\x80\x85\x9f\u2028\u2029"
        attack = "x%,:y" + escape + controls + "\r\n::add-mask::z\n::stop-commands::x\r::error::"
        prop = "x%25%2C%3Ay%0D%0A%3A%3Aadd-mask%3A%3Az%0A%3A%3Astop-commands%3A%3Ax%0D%3A%3Aerror%3A%3A"
        data = "x%25,:y%0D%0A::add-mask::z%0A::stop-commands::x%0D::error::"
        lint = {"findings": [lint_item(id=attack, rule=attack, message=attack)]}
        line = ci.render_lint_github(lint)
        self.assertEqual(line.splitlines(), [
            f"::warning title=atb lint ({prop})::unknown {data}: {data}"
        ])
        check = {"id": attack, "outside": ["src/" + attack], "error": attack}
        lines = ci.render_check_github(check).splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("::error title=atb check (unknown / scope-outside)", lines[0])
        self.assertIn("[path omitted]", lines[0])
        self.assertTrue(lines[1].endswith(data))
        self.assertNotIn("SECRET", ci.render_check_sarif(check))
        self.assertIn("file=src/x%25%2C%3Ay,", ci.render_check_github(
            {"id": "T001", "denied": ["src/x%,:y"]}))

    def test_legacy_workflow_commands_anywhere(self):
        attack = "prefix ##[warning]x #\x1b[31m#[error]y"
        lint = {"findings": [lint_item(rule=attack, message=attack)]}
        check = {"id": "T001", "outside": ["src/##[error]a"], "error": attack}
        for output in (ci.render_lint_github(lint), ci.render_lint_sarif(lint),
                       ci.render_check_github(check), ci.render_check_sarif(check)):
            self.assertNotIn("##[", output)
            self.assertIn("# #[warning]", output)
            self.assertIn("# #[error]", output)
        self.assertNotIn("file=", ci.render_check_github(check).splitlines()[0])
        self.assertEqual(uri(self.sarif(ci.render_check_sarif(check))[0]), "src/%23%23%5Berror%5Da")

    def test_literal_sarif_braces_do_not_change_locations(self):
        path = "routes/{0}.ts"
        task = {"id": "T001", "outside": [path]}
        self.assertIn(path, ci.render_check_github(task))
        result, = self.sarif(ci.render_check_sarif(task))
        self.assertIn("routes/{{0}}.ts", result["message"]["text"])
        self.assertEqual(uri(result), "routes/%7B0%7D.ts")
        lint = {"findings": [lint_item(message=path + " {a} }")]}
        result, = self.sarif(ci.render_lint_sarif(lint))
        self.assertIn("routes/{{0}}.ts {{a}} }}", result["message"]["text"])

    def test_task_sheet_id_syntax(self):
        for task_id in ("", " ", "A B", "A:B", ".foo", "-foo", "x..y", "..", "a/b",
                        "T001\n", "T\t001", "T001\udce2", "T\x1b[31m001", "A.1_b-2"):
            with self.subTest(task_id=task_id):
                payload = {"findings": [lint_item(id=task_id)]}
                self.assertNotIn("file=", ci.render_lint_github(payload))
                result, = self.sarif(ci.render_lint_sarif(payload))
                self.assertEqual(uri(result), ".taskboard/config.toml")
                task = {"id": task_id, "denied": ["\udce2"]}
                result, = self.sarif(ci.render_check_sarif(task))
                self.assertEqual(uri(result), ".taskboard/config.toml")
        for task_id in ("A1_b-2", "0" * 64, "x" * 65):
            payload = {"findings": [lint_item(id=task_id)]}
            self.assertIn(f"file=.taskboard/tasks/{task_id}.md,", ci.render_lint_github(payload))

    def test_unsafe_locations_and_task_names(self):
        for path in ("/Users/private/a", "C:/private", r"C:\private", "C:private",
                     r"\\server\private", "//private", r"\private", "src/../private",
                     r"..\private", "./C:/private", ".//private", "file:///private",
                     "\x1b[31m/private", ".\x00./private", "src/..\u2028/private",
                     "", "   ", "a\tb", "a\udce2", "a\u200bb", "=secret", "=/Users/demo/repo",
                     " =secret", r"one\two", "one\two", "\x1b[31mapp.py"):
            with self.subTest(path=path):
                task = {"id": "T002", "denied": [path]}
                bad_id = {"findings": [lint_item(id=path)]}
                for line, report, fallback in (
                    (ci.render_check_github(task), ci.render_check_sarif(task), ".taskboard/tasks/T002.md"),
                    (ci.render_lint_github(bad_id), ci.render_lint_sarif(bad_id), ".taskboard/config.toml"),
                ):
                    self.assertNotIn("file=", line)
                    for token in ("private", "one/two", "app.py", "secret", "/Users/demo"):
                        self.assertNotIn(token, line + report)
                    (line + report).encode("utf-8")
                    result, = self.sarif(report)
                    self.assertEqual(uri(result), fallback)

    def test_host_paths_in_diagnostics(self):
        for path in ("/Users/private name/repo", r"C:\Users\private repo", r"\\host\private",
                     "../private/a", r"..\private\file", "a/../../private", "--root=/Users/demo/x",
                     "(/Users/demo/x)", "[/home/private]", "'/tmp/private'", '"/etc/private"',
                     "dir:/opt/private", "x,/var/private", "x;/private", "--dir=C:/private",
                     r"dir=(C:\private)", "//host/private", "--share=//host/private"):
            message = f"worktree {path} does not exist"
            task = {"id": "T001", "error": message, "outside": [path]}
            lint = {"findings": [lint_item(message=message)]}
            for text in (ci.render_check_github(task), ci.render_check_sarif(task),
                         ci.render_lint_github(lint), ci.render_lint_sarif(lint)):
                self.assertNotIn("private", text)
                self.assertNotIn("/Users/demo", text)


class CliTests(SarifAssertions, BoardFixture):
    def setUp(self):
        super().setUp()
        self.task.base = self.tip
        self.task.allow = ["src/**"]
        self.task.deny = ["blocked.txt"]
        self.task.body = "\n## 验收\n\n- [ ] Works\n"
        self.save()

    def save(self):
        self.path.write_text(sheet.dump(self.task), encoding="utf-8")

    def invoke(self, expected, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(args))
        self.assertEqual(code, expected, (args, out.getvalue(), err.getvalue()))
        output = out.getvalue()
        if "--test" in args:
            # Separate real test runs report different elapsed times.
            output = re.sub(r'("duration": |test: exit 7 in )[\d.]+', r'\g<1>0', output)
        return output, err.getvalue()

    def formats(self, expected, *args):
        outputs = {fmt: self.invoke(expected, *args, "--format", fmt) for fmt in ci.FORMATS}
        self.assertEqual(self.invoke(expected, *args), outputs["text"])
        self.assertEqual(self.invoke(expected, *args, "--json"), outputs["json"])
        self.assertEqual(self.invoke(expected, *args, "--json", "--format", "json"), outputs["json"])
        self.assertEqual(outputs["github"][1], "")
        self.assertEqual(outputs["sarif"][1], "")
        self.assertEqual(json.loads(outputs["json"][0])["ok"], expected == 0)
        return outputs["github"][0], json.loads(outputs["sarif"][0])["runs"][0]["results"]

    def ci_outputs(self, expected, *args):
        line, err = self.invoke(expected, *args, "--format", "github")
        report, stderr = self.invoke(expected, *args, "--format", "sarif")
        self.assertEqual(err + stderr, "")
        self.assertNotIn("##[", line + report)
        self.assertNotIn(str(self.repo), line + report)
        return line, self.sarif(report)

    def assert_preflight(self, cmd, *args, expected=2):
        line, results = self.ci_outputs(expected, cmd, *args)
        annotation, = line.splitlines()
        self.assertTrue(annotation.startswith(f"::error title=atb {cmd} (error)::"), annotation)
        result, = results
        self.assertEqual(result["ruleId"], f"atb/{cmd}/error")
        self.assertEqual(result["level"], "error")
        self.assertEqual(uri(result), ".taskboard/config.toml")
        return annotation, result["message"]["text"]

    def test_preflight_failures(self):
        for args in (("check",), ("check", "T001", "--all"), ("lint", "T999"),
                     ("check", "T999"), ("lint", "../T001"), ("check", "bad id")):
            with self.subTest(args=args):
                self.assert_preflight(*args)
        for contents in (b"target = [", b"\xff", None):
            if contents is None:
                self.cfg.unlink()
            else:
                self.cfg.write_bytes(contents)
            for cmd in ("lint", "check"):
                with self.subTest(contents=contents, cmd=cmd):
                    self.assert_preflight(cmd, "T001")

    def test_preflight_legacy_commands_and_exit_codes(self):
        for cmd in ("lint", "check"):
            for error, code in ((cli.AtbError, 2), (PermissionError, 2), (cli.CheckError, 1)):
                with self.subTest(cmd=cmd, error=error), patch.object(
                    cli.config, "find_repo_root",
                    side_effect=error("prefix ##[warning]bad\n##[error]bad\r::error::fake"),
                ):
                    line, message = self.assert_preflight(cmd, "T001", expected=code)
                    for text in (line, message):
                        self.assertIn("# #[warning]", text)
                        self.assertIn("# #[error]", text)

    def test_real_lint_path_redaction(self):
        self.task.allow = ["../private/a", r"..\private\file", "--root=/Users/demo/x", "(/Users/demo/x)"]
        self.save()
        raw, _ = self.invoke(0, "lint", "T001", "--json")
        findings = json.loads(raw)["findings"]
        self.assertEqual(len(findings), len(self.task.allow))
        for path, item in zip(self.task.allow, findings):
            self.assertIn(path, item["message"])
        lines, results = self.ci_outputs(0, "lint", "T001")
        self.assertEqual(len(results), len(findings))
        for word in ("private", "demo"):
            self.assertNotIn(word, lines + str(results))

    def test_execution_and_history_errors(self):
        for target in ("T001", "--all"):
            for failure in (PermissionError, OSError, cli.AtbError):
                exc = failure("##[error] /Users/private/command")
                with (
                    self.subTest(target=target, failure=failure, stage="execution"),
                    patch.object(cli, "_execute_test", side_effect=exc),
                    patch.object(cli, "_append_run") as append,
                ):
                    lines, results = self.ci_outputs(1, "check", target, "--test")
                    append.assert_not_called()
                    self.assertIn("Could not run tests", lines)
                    self.assertNotIn("private", lines + str(results))
                    result, = results
                    self.assertEqual(result["ruleId"], "atb/check/task-error")
                    self.assertEqual(uri(result), ".taskboard/tasks/T001.md")
                with (
                    self.subTest(target=target, failure=failure, stage="history"),
                    patch.object(cli, "_run_test", return_value={"exit_code": 0}),
                    patch.object(cli, "_append_run", side_effect=exc),
                ):
                    lines, results = self.ci_outputs(1, "check", target, "--test")
                    self.assertIn("Could not record test history", lines)
                    self.assertNotIn("private", lines + str(results))
                    result, = results
                    self.assertEqual(result["ruleId"], "atb/check/task-error")

    def test_isolated_test_with_unwritable_history(self):
        (self.board / "runs").touch()  # A file blocks creation of the runs directory.
        self.task.test = f'"{sys.executable}" -c "pass"'
        self.save()
        lines, results = self.ci_outputs(1, "check", "T001", "--test", "--isolate-home")
        self.assertIn("Could not record test history", lines)
        result, = results
        self.assertEqual(result["ruleId"], "atb/check/task-error")

    def test_batch_keeps_other_findings_after_failed_write(self):
        self.task.id = "T002"
        self.path.with_name("T002.md").write_text(sheet.dump(self.task), encoding="utf-8")
        (self.repo / "blocked.txt").touch()
        with patch.object(cli, "_run_test", return_value={"exit_code": 7}), patch.object(
            cli, "_append_run", side_effect=[OSError(), None, OSError(), None],
        ):
            lines, results = self.ci_outputs(1, "check", "--all", "--test")
        self.assertIn("T002 / test-failed", lines)
        self.assertEqual([r["ruleId"].split("/")[-1] for r in results], [
            "scope-denied", "test-failed", "task-error", "uncommitted",
            "scope-denied", "test-failed", "uncommitted",
        ])

    def test_batch_coverage(self):
        self.task.extra["worktree"] = "absent"
        self.save()
        for task_id, field in (("T002", "base"), ("T003", "branch")):
            task = sheet.parse(self.path.read_text(encoding="utf-8"))
            task.id = task_id
            setattr(task, field, "")
            self.path.with_name(task_id + ".md").write_text(sheet.dump(task), encoding="utf-8")
        raw, _ = self.invoke(0, "check", "--all", "--json")
        self.assertEqual([t["id"] for t in json.loads(raw)["tasks"]], ["T001"])
        self.assertEqual([t["id"] for t in json.loads(raw)["skipped"]], ["T002", "T003"])
        lines, results = self.ci_outputs(0, "check", "--all")
        self.assertEqual(lines.count("::warning "), 3)
        self.assertEqual([r["level"] for r in results], ["warning"] * 3)
        _, results = self.ci_outputs(1, "check", "--all", "--test")
        self.assertEqual([r["properties"]["taskId"] for r in results], ["T001", "T002", "T003"])
        self.assertEqual([r["level"] for r in results], ["error", "warning", "warning"])

    def test_clean_and_violations(self):
        for args in (("lint", "T001"), ("check", "T001"), ("check", "--all")):
            self.assertEqual(self.formats(0, *args), ("", []))
        self.task.depends = ["T999"]
        self.save()
        line, results = self.formats(1, "lint", "T001")
        self.assertIn("::error file=.taskboard/tasks/T001.md", line)
        self.assertEqual(results[0]["ruleId"], "atb/lint/depends-missing")
        (self.repo / "blocked.txt").touch()
        (self.repo / "你好 world.txt").touch()
        for target in ("T001", "--all"):
            lines, results = self.formats(1, "check", target)
            self.assertIn("::error file=blocked.txt,", lines)
            self.assertIn("::error file=你好 world.txt,", lines)
            self.assertIn("::warning file=.taskboard/tasks/T001.md,", lines)
            self.assertEqual([uri(r) for r in results], [
                "blocked.txt", "%E4%BD%A0%E5%A5%BD%20world.txt", ".taskboard/tasks/T001.md",
            ])

    def test_test_failure_and_strict_severity(self):
        self.task.test = f'"{sys.executable}" -c "raise SystemExit(7)"'
        self.save()
        for target in ("T001", "--all"):
            lines, results = self.formats(1, "check", target, "--test")
            self.assertIn("test-failed", lines)
            self.assertEqual(results[0]["ruleId"], "atb/check/test-failed")
        (self.repo / "src").mkdir()
        (self.repo / "src/file").touch()
        for strict, code in (([], 0), (["--strict"], 1)):
            lines, results = self.formats(code, "check", "T001", *strict)
            level = "error" if strict else "warning"
            self.assertTrue(lines.startswith(f"::{level} "))
            self.assertEqual(results[0]["level"], level)

    @unittest.skipIf(os.name == "nt", "Windows forbids colons and newlines in filenames")
    def test_workflow_command_in_git_filename(self):
        (self.repo / "docs").mkdir()
        (self.repo / "docs/a:b,%0A\r\n::error::fake").touch()
        out, _ = self.invoke(1, "check", "--all", "--format", "github")
        violation, warning = out.splitlines()
        self.assertTrue(violation.startswith("::error title="))
        self.assertIn("[path omitted]", violation)
        self.assertTrue(warning.startswith("::warning file=.taskboard/tasks/T001.md,"))
        report, _ = self.invoke(1, "check", "T001", "--format", "sarif")
        result = json.loads(report)["runs"][0]["results"][0]
        self.assertEqual(uri(result), ".taskboard/tasks/T001.md")

    def test_lint_default_selection_and_warning_exit(self):
        self.task.status = "todo"
        self.task.allow = []
        self.save()
        line, results = self.formats(0, "lint")
        self.assertIn("::warning file=.taskboard/tasks/T001.md,", line)
        self.assertEqual([r["ruleId"] for r in results], ["atb/lint/empty-allow"])

    def test_check_error_codes_and_redaction(self):
        self.task.extra["worktree"] = str(self.repo / "private")
        self.save()
        for target, expected in (("T001", 2), ("--all", 1)):
            args = ("check", target, "--test")
            self.assertEqual(self.invoke(expected, *args, "--json"),
                             self.invoke(expected, *args, "--format", "json"))
            self.assertEqual(self.invoke(expected, *args), self.invoke(expected, *args, "--format", "text"))
            line, err = self.invoke(expected, *args, "--format", "github")
            report, stderr = self.invoke(expected, *args, "--format", "sarif")
            self.assertEqual(err + stderr, "")
            self.assertNotIn("private", line + report)
            self.assertIn("atb check (T001 / error)", line)
            self.assertEqual(json.loads(report)["runs"][0]["results"][0]["ruleId"], "atb/check/task-error")

    def test_conflicts_and_json_errors(self):
        for cmd in ("lint", "check"):
            for fmt in ("text", "github", "sarif"):
                with patch.object(cli.config, "find_repo_root") as lookup:
                    out, err = self.invoke(2, cmd, "--json", "--format", fmt)
                    lookup.assert_not_called()
                self.assertEqual(out, "")
                self.assertIn(f"cannot combine --json with --format {fmt}", err)
            message = "task 'T999' not found"
            self.assertEqual(self.invoke(2, cmd, "T999", "--format", "text"),
                             ("", f"atb: error: {message}\n"))
            for flags in (("--format", "json"), ("--json",)):
                self.assertEqual(self.invoke(2, cmd, "T999", *flags),
                                 ("", json.dumps({"error": message}) + "\n"))

    def test_option_like_hostile_args_giant_toml_int_and_replacement_char_path(self):
        # 1. Option-like hostile arguments must never leak raw ##[...] to stderr
        #    and must emit a valid CI report with exit code 2.
        for cmd in ("check", "lint"):
            for fmt in ("github", "sarif"):
                out, err = self.invoke(2, cmd, "-bad##[error]probe", "--format", fmt)
                self.assertEqual(err, "")
                self.assertNotIn("##[", out)
                if fmt == "github":
                    self.assertTrue(out.startswith(f"::error title=atb {cmd} (error)::"))
                else:
                    doc = json.loads(out)
                    self.assertEqual(doc["version"], "2.1.0")
                    self.assertEqual(doc["runs"][0]["results"][0]["ruleId"], f"atb/{cmd}/error")

        # 2. A 5,000-digit TOML integer (ValueError in tomllib) emits a valid CI report.
        cfg_path = self.repo / ".taskboard/config.toml"
        orig_cfg = cfg_path.read_text(encoding="utf-8")
        try:
            cfg_path.write_text(f"stale_hours = {'9' * 5000}\n", encoding="utf-8")
            for fmt in ("github", "sarif"):
                out, err = self.invoke(2, "check", "--all", "--format", fmt)
                self.assertEqual(err, "")
                if fmt == "github":
                    self.assertTrue(out.startswith("::error title=atb check (error)::"))
                else:
                    doc = json.loads(out)
                    self.assertEqual(doc["runs"][0]["results"][0]["ruleId"], "atb/check/error")
        finally:
            cfg_path.write_text(orig_cfg, encoding="utf-8")

        # 3. Replacement-decoded non-UTF-8 filenames (U+FFFD) are omitted as ambiguous.
        self.assertIsNone(ci._safe_rel_path("bad\ufffd.py"))
        payload = {"id": "T001", "ok": False, "denied": [], "outside": ["bad\ufffd.py"], "uncommitted": []}
        gh = ci.render_check_github(payload)
        self.assertNotIn("file=", gh)
        sarif = json.loads(ci.render_check_sarif(payload))
        self.assertEqual(
            sarif["runs"][0]["results"][0]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"],
            ".taskboard/tasks/T001.md",
        )


class EntryTests(unittest.TestCase):
    def test_ci_coverage_notes(self):
        root = Path(__file__).resolve().parents[1]
        for name in ("docs/guide.md", "docs/guide.zh-CN.md", "examples/github-action-atb-ci.yml"):
            text = (root / name).read_text(encoding="utf-8")
            if name.endswith(".md"):
                text = text.split("### GitHub ")[-1].split("\n## ")[0]
                self.assertIn(".taskboard/tasks/<id>.md", text)
                self.assertIn(".taskboard/config.toml", text)
            else:
                text = "\n".join(line for line in text.splitlines() if line.lstrip().startswith("#"))
            for term in ("atb check --all", "base", "branch", "worktree", "--test",
                         "atb doctor", "atb status --json"):
                self.assertIn(term, text, name)

    def test_import_budgets(self):
        for code, budget in (("from agent_taskboard import cli; cli.build_parser()", 6),
                             ("import agent_taskboard.mcp_server", 3),
                             ("import agent_taskboard.top_tui", 13)):
            loaded, _ = _fresh(code)
            self.assertNotIn("ci_format", loaded)
            self.assertLessEqual(len(loaded), budget, loaded)

    def test_format_completion_by_command(self):
        self.assertEqual(ci.FORMATS, ("text", "json", "github", "sarif"))
        parser = cli.build_parser()
        for shell in ("bash", "zsh", "fish"):
            script = completion.generate_completion(shell, parser)
            for cmd in ("lint", "check"):
                with self.subTest(shell=shell, command=cmd):
                    if shell == "fish":
                        line, = (s for s in script.splitlines()
                                 if f"__atb_using_subcommand {cmd}' -l format " in s)
                    else:
                        block = script.split(f"\n        {cmd})\n", 1)[1].split("\n            ;;", 1)[0]
                        line = next(s for s in block.splitlines() if s.strip().startswith(("--format)", "'--format[")))
                    self.assertIn("text json github sarif", line)
