"""Tests for ``atb lint`` (read-only task-sheet linter) and ``atb new`` auto-lint."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_taskboard import lint, sheet as sheet_mod

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"

GOOD_BODY = (
    "\n"
    "## 背景\n\n"
    "Simple change.\n\n"
    "## 规则\n\n"
    "- 只改以下文件：\n"
    "  - `src/app.py`\n"
    "  - `tests/`\n"
    "- 不改 `CHANGELOG.md`。\n\n"
    "## 验收\n\n"
    "- [ ] Unit tests pass\n"
)


class LintTests(unittest.TestCase):
    def _env(self, home: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(home)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def _git(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=self._env(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
        return proc.stdout.strip()

    def _atb(
        self, repo: Path, *args: str, input_text: str | None = None
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "agent_taskboard", *args],
            cwd=str(repo),
            env=self._env(repo),
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def _setup(self, base: Path) -> Path:
        repo = base / "proj"
        repo.mkdir()
        self._git(repo, "init", "-q", "-b", "main")
        self._git(repo, "config", "user.name", "t")
        self._git(repo, "config", "user.email", "t@t")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
        (repo / "src" / "secret.py").write_text("s = 1\n", encoding="utf-8")
        (repo / "tests").mkdir()
        (repo / "tests" / "test_app.py").write_text("pass\n", encoding="utf-8")
        (repo / "docs").mkdir()
        (repo / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")
        (repo / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-qm", "init")
        res = self._atb(repo, "init")
        self.assertEqual(res.returncode, 0, res.stderr)
        self._git(repo, "add", ".taskboard")
        self._git(repo, "commit", "-qm", "init atb")
        return repo

    def _write_sheet(
        self,
        repo: Path,
        task_id: str,
        *,
        status: str = "todo",
        allow: list[str] | None = None,
        deny: list[str] | None = None,
        depends: list[str] | None = None,
        base: str = "",
        body: str = GOOD_BODY,
    ) -> Path:
        sheet = sheet_mod.Sheet(
            id=task_id,
            title=f"Task {task_id}",
            agent="gemini",
            status=status,
            base=base,
            allow=["src/**", "tests/**"] if allow is None else list(allow),
            deny=["CHANGELOG.md"] if deny is None else list(deny),
            depends=[] if depends is None else list(depends),
            body=body,
        )
        path = repo / ".taskboard" / "tasks" / f"{task_id}.md"
        path.write_text(sheet_mod.dump(sheet), encoding="utf-8")
        return path

    # ------------------------------------------------------------------ #
    # Rule 1: id-mismatch
    # ------------------------------------------------------------------ #

    def test_id_mismatch_hit_and_non_hit(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._setup(Path(tmp))
            bad_body = (
                "\n> ```bash\n"
                "> PYTHONPATH=src python3 -m agent_taskboard start T001\n"
                "> cd /tmp/proj-tasks/T001\n"
                "> ```\n"
                "> Run `atb check T003 --test` when done.\n"
                "> Or `git worktree add ../proj-tasks/T004`.\n\n"
                "## 验收\n\n- [ ] pass\n"
            )
            self._write_sheet(repo, "T002", body=bad_body)
            res = self._atb(repo, "lint", "T002", "--json")
            self.assertEqual(res.returncode, 1)
            payload = json.loads(res.stdout)
            id_findings = [f for f in payload["findings"] if f["rule"] == "id-mismatch"]
            self.assertEqual(len(id_findings), 3)
            self.assertTrue(all(f["level"] == "error" for f in id_findings))
            joined = " ".join(f["message"] for f in id_findings)
            for wrong in ("T001", "T003", "T004"):
                self.assertIn(wrong, joined)

            # Non-hit: matching ID, placeholders (TXXX / T0xx), prose & --like
            ok_body = (
                "\n> ```bash\n"
                "> atb start T005\n"
                "> cd /tmp/proj-tasks/T005\n"
                "> ```\n"
                "> Run `atb check T005 --test`.\n"
                "> Note: T001 also touched this; `atb new \"x\" --like T001`.\n"
                "> Pattern example: `atb start TXXX`, `check T0xx`.\n\n"
                "## 验收\n\n- [ ] pass\n"
            )
            self._write_sheet(repo, "T005", body=ok_body)
            res_ok = self._atb(repo, "lint", "T005", "--json")
            self.assertEqual(res_ok.returncode, 0, res_ok.stdout)
            self.assertEqual(json.loads(res_ok.stdout)["findings"], [])

    # ------------------------------------------------------------------ #
    # Rule 2: allow-missing-path
    # ------------------------------------------------------------------ #

    def test_allow_missing_path_hit_and_non_hit(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._setup(Path(tmp))
            # Hit: non-glob path missing in HEAD, not marked new
            self._write_sheet(
                repo, "T001",
                allow=["src/app.py", "src/does_not_exist.py"],
                body="\n## 验收\n\n- [ ] pass\n",
            )
            res = self._atb(repo, "lint", "T001", "--json")
            self.assertEqual(res.returncode, 0)  # warn only -> exit 0
            findings = json.loads(res.stdout)["findings"]
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0]["level"], "warn")
            self.assertEqual(findings[0]["rule"], "allow-missing-path")
            self.assertIn("src/does_not_exist.py", findings[0]["message"])

            # Non-hit: existing file, existing dir, glob, and new file mentioned with 新文件/新建
            self._write_sheet(
                repo, "T002",
                allow=["src/app.py", "docs/", "tests/**", "src/brand_new.py", "src/created.py"],
                body=(
                    "\n## 要做的事\n\n"
                    "- 新文件 `src/brand_new.py`\n"
                    "- 新建 `src/created.py`\n\n"
                    "## 验收\n\n- [ ] pass\n"
                ),
            )
            res2 = self._atb(repo, "lint", "T002", "--json")
            self.assertEqual(res2.returncode, 0)
            self.assertEqual(json.loads(res2.stdout)["findings"], [])

            # Respects explicit sheet.base (file added after base is missing in base)
            old_base = self._git(repo, "rev-parse", "HEAD")
            (repo / "src" / "later.py").write_text("y = 2\n", encoding="utf-8")
            self._git(repo, "add", "src/later.py")
            self._git(repo, "commit", "-qm", "add later")
            self._write_sheet(
                repo, "T003",
                base=old_base,
                allow=["src/later.py"],
                body="\n## 验收\n\n- [ ] pass\n",
            )
            res3 = self._atb(repo, "lint", "T003", "--json")
            findings3 = json.loads(res3.stdout)["findings"]
            self.assertEqual([f["rule"] for f in findings3], ["allow-missing-path"])
            self.assertIn(old_base[:12], findings3[0]["message"])

            # New-file suppression does not excuse an unrelated typo marked as "修改"
            self._write_sheet(
                repo, "T004",
                allow=["src/new_ok.py", "src/typo_edit.py"],
                body=(
                    "\n## 要做的事\n\n"
                    "- 新文件 `src/new_ok.py`\n"
                    "- 修改 `src/typo_edit.py`\n\n"
                    "## 验收\n\n- [ ] pass\n"
                ),
            )
            res4 = self._atb(repo, "lint", "T004", "--json")
            findings4 = json.loads(res4.stdout)["findings"]
            self.assertEqual(len(findings4), 1)
            self.assertIn("src/typo_edit.py", findings4[0]["message"])

    # ------------------------------------------------------------------ #
    # Rule 3: body-path-not-allowed
    # ------------------------------------------------------------------ #

    def test_body_path_not_allowed_hit_and_non_hit(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._setup(Path(tmp))
            # Hit: rule section lists docs/guide.md (outside) and CHANGELOG.md (denied)
            body_hit = (
                "\n## 规则\n\n"
                "- 只改以下文件：\n"
                "  - `src/app.py`\n"
                "  - `docs/guide.md`\n"
                "  - `CHANGELOG.md`\n"
                "- 注意：`lint`、`cmd_new`、`allow/deny` 不是文件路径。\n\n"
                "## 验收\n\n- [ ] pass\n"
            )
            self._write_sheet(
                repo, "T001", allow=["src/**"], deny=["CHANGELOG.md"], body=body_hit
            )
            res = self._atb(repo, "lint", "T001", "--json")
            self.assertEqual(res.returncode, 0)
            findings = [
                f for f in json.loads(res.stdout)["findings"]
                if f["rule"] == "body-path-not-allowed"
            ]
            self.assertEqual(len(findings), 2)
            msgs = " ".join(f["message"] for f in findings)
            self.assertIn("docs/guide.md", msgs)
            self.assertIn("CHANGELOG.md", msgs)
            self.assertNotIn("lint", msgs)
            self.assertNotIn("allow/deny", msgs)

            # Non-hit: all rule paths allowed; negated paths ("不改"/"不要直接改") ignored
            body_ok = (
                "\n## 规则\n\n"
                "- 只改以下文件：`src/app.py`（只限 `cmd_new`）、`tests/`。\n"
                "- 不改 `CHANGELOG.md`、`.taskboard/**`。\n"
                "- 不要直接改 `docs/guide.md`。\n\n"
                "## 验收\n\n- [ ] pass\n"
            )
            self._write_sheet(
                repo, "T002", allow=["src/**", "tests/**"], deny=["CHANGELOG.md"], body=body_ok
            )
            res_ok = self._atb(repo, "lint", "T002", "--json")
            self.assertEqual(res_ok.returncode, 0)
            self.assertEqual(json.loads(res_ok.stdout)["findings"], [])

    # ------------------------------------------------------------------ #
    # Rule 4: allow-deny-overlap
    # ------------------------------------------------------------------ #

    def test_allow_deny_overlap_hit_and_non_hit(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._setup(Path(tmp))
            # Hit 1: exact same path in allow and deny
            self._write_sheet(
                repo, "T001",
                allow=["src/app.py", "CHANGELOG.md"],
                deny=["CHANGELOG.md"],
                body="\n## 验收\n\n- [ ] pass\n",
            )
            res1 = self._atb(repo, "lint", "T001", "--json")
            self.assertEqual(res1.returncode, 1)
            f1 = json.loads(res1.stdout)["findings"]
            self.assertEqual([(f["level"], f["rule"]) for f in f1], [("error", "allow-deny-overlap")])
            self.assertIn("CHANGELOG.md", f1[0]["message"])

            # Hit 2: concrete path in allow matched by glob in deny
            self._write_sheet(
                repo, "T002",
                allow=["docs/guide.md"],
                deny=["docs/**"],
                body="\n## 验收\n\n- [ ] pass\n",
            )
            res2 = self._atb(repo, "lint", "T002", "--json")
            self.assertEqual(res2.returncode, 1)
            f2 = json.loads(res2.stdout)["findings"]
            self.assertEqual([(f["level"], f["rule"]) for f in f2], [("error", "allow-deny-overlap")])

            # Non-hit: disjoint allow/deny AND narrower deny carve-out from broad allow glob
            self._write_sheet(
                repo, "T003",
                allow=["src/**"],
                deny=["src/secret.py", "CHANGELOG.md"],
                body="\n## 验收\n\n- [ ] pass\n",
            )
            res3 = self._atb(repo, "lint", "T003", "--json")
            self.assertEqual(res3.returncode, 0, res3.stdout)
            self.assertEqual(json.loads(res3.stdout)["findings"], [])

    # ------------------------------------------------------------------ #
    # Rule 5: no-acceptance
    # ------------------------------------------------------------------ #

    def test_no_acceptance_hit_and_non_hit(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._setup(Path(tmp))
            # Hit 1: missing acceptance heading
            self._write_sheet(repo, "T001", body="\n## 背景\n\nOnly background.\n")
            # Hit 2: prose-only acceptance section
            self._write_sheet(repo, "T002", body="\n## 验收\n\nRun all tests and check.\n")
            # Hit 3: empty template checkboxes only
            self._write_sheet(repo, "T003", body="\n## 验收\n\n- [ ] \n- [ ] \n")
            # Hit 4: list-like line only inside fenced code block
            self._write_sheet(
                repo, "T004",
                body="\n## 验收\n\n```text\n- not a real checklist item\n```\n",
            )
            for tid in ("T001", "T002", "T003", "T004"):
                res = self._atb(repo, "lint", tid, "--json")
                self.assertEqual(res.returncode, 0, tid)
                rules = [f["rule"] for f in json.loads(res.stdout)["findings"]]
                self.assertEqual(rules, ["no-acceptance"], tid)

            # Non-hit: checkbox, bullet, numbered list, English heading
            self._write_sheet(repo, "T005", body="\n## 验收\n\n- [ ] tests pass\n")
            self._write_sheet(repo, "T006", body="\n## 验收\n\n- tests pass\n")
            self._write_sheet(repo, "T007", body="\n## 验收\n\n1. tests pass\n")
            self._write_sheet(repo, "T008", body="\n## Acceptance\n\n- [x] verified\n")
            for tid in ("T005", "T006", "T007", "T008"):
                res = self._atb(repo, "lint", tid, "--json")
                self.assertEqual(res.returncode, 0, tid)
                self.assertEqual(json.loads(res.stdout)["findings"], [], tid)

    # ------------------------------------------------------------------ #
    # Rule 6: depends-missing
    # ------------------------------------------------------------------ #

    def test_depends_missing_hit_and_non_hit(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._setup(Path(tmp))
            self._write_sheet(repo, "T001", status="done")
            # Hit: T999 does not exist
            self._write_sheet(repo, "T002", depends=["T999"])
            res = self._atb(repo, "lint", "T002", "--json")
            self.assertEqual(res.returncode, 1)
            findings = json.loads(res.stdout)["findings"]
            self.assertEqual(
                [(f["level"], f["rule"]) for f in findings],
                [("error", "depends-missing")],
            )
            self.assertIn("T999", findings[0]["message"])

            # Non-hit: depends on existing done task T001 (even when running default todo lint)
            self._write_sheet(repo, "T003", depends=["T001"])
            res_ok = self._atb(repo, "lint", "T003", "--json")
            self.assertEqual(res_ok.returncode, 0)
            self.assertEqual(json.loads(res_ok.stdout)["findings"], [])

    # ------------------------------------------------------------------ #
    # Rule 7: empty-allow
    # ------------------------------------------------------------------ #

    def test_empty_allow_hit_and_non_hit(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._setup(Path(tmp))
            self._write_sheet(
                repo, "T001", allow=[], body="\n## 验收\n\n- [ ] pass\n"
            )
            res = self._atb(repo, "lint", "T001", "--json")
            self.assertEqual(res.returncode, 0)
            findings = json.loads(res.stdout)["findings"]
            self.assertEqual(
                [(f["level"], f["rule"]) for f in findings],
                [("warn", "empty-allow")],
            )

            self._write_sheet(
                repo, "T002", allow=["src/**"], body="\n## 验收\n\n- [ ] pass\n"
            )
            res_ok = self._atb(repo, "lint", "T002", "--json")
            self.assertEqual(res_ok.returncode, 0)
            self.assertEqual(json.loads(res_ok.stdout)["findings"], [])

    # ------------------------------------------------------------------ #
    # CLI behavior: default todo filter, text format, exit codes, --json
    # ------------------------------------------------------------------ #

    def test_cli_default_checks_only_todo_and_formats_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._setup(Path(tmp))
            # A broken done task should be skipped when no IDs are passed
            self._write_sheet(repo, "T001", status="done", allow=[], depends=["T999"])
            # A todo task with one warn (empty-allow) -> exit 0
            self._write_sheet(
                repo, "T002", status="todo", allow=[], body="\n## 验收\n\n- [ ] pass\n"
            )

            res = self._atb(repo, "lint")
            self.assertEqual(res.returncode, 0, res.stderr)
            lines = res.stdout.strip().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertTrue(lines[0].startswith("warn T002 empty-allow: "), lines[0])

            # Explicit ID checks done task too -> exit 1
            res_done = self._atb(repo, "lint", "T001")
            self.assertEqual(res_done.returncode, 1)
            self.assertIn("error T001 depends-missing:", res_done.stdout)

            # Unknown ID -> exit 2
            res_missing = self._atb(repo, "lint", "T999")
            self.assertEqual(res_missing.returncode, 2)

            # Clean todo repo -> ok line and exit 0
            self._write_sheet(repo, "T002", status="todo")
            res_clean = self._atb(repo, "lint")
            self.assertEqual(res_clean.returncode, 0)
            self.assertIn("ok: 1 task(s) checked", res_clean.stdout)

            res_json = self._atb(repo, "lint", "--json")
            self.assertEqual(res_json.returncode, 0)
            data = json.loads(res_json.stdout)
            self.assertEqual(data["checked"], ["T002"])
            self.assertEqual(data["errors"], 0)
            self.assertEqual(data["warnings"], 0)
            self.assertTrue(data["ok"])
            self.assertEqual(data["exit_code"], 0)
            self.assertEqual(data["findings"], [])

    # ------------------------------------------------------------------ #
    # atb new integration & --no-lint
    # ------------------------------------------------------------------ #

    def test_new_runs_lint_automatically_and_respects_no_lint(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._setup(Path(tmp))

            # 1. Default template without --allow triggers warnings on stderr,
            #    does not block creation, and keeps stdout as pure path.
            res = self._atb(repo, "new", "First task", "--agent", "gemini")
            self.assertEqual(res.returncode, 0, res.stderr)
            created_path = Path(res.stdout.strip())
            self.assertTrue(created_path.is_file())
            self.assertEqual(created_path.stem, "T001")
            self.assertIn("warn T001 empty-allow:", res.stderr)
            self.assertIn("warn T001 no-acceptance:", res.stderr)

            # 2. Even an error finding (id-mismatch) prints to stderr and does
            #    NOT block creation (exit code 0, file written, JSON stdout valid).
            bad_body = "\n> Run `atb start T001`\n\n## 验收\n\n- [ ] ok\n"
            res_err = self._atb(
                repo, "new", "Wrong id body", "--agent", "gemini",
                "--allow", "src/**", "--body", "-", "--json",
                input_text=bad_body,
            )
            self.assertEqual(res_err.returncode, 0, res_err.stderr)
            payload = json.loads(res_err.stdout)
            self.assertEqual(payload["id"], "T002")
            self.assertTrue(Path(payload["path"]).is_file())
            self.assertIn("error T002 id-mismatch:", res_err.stderr)

            # 3. --no-lint disables automatic lint completely.
            res_no_lint = self._atb(
                repo, "new", "Quiet task", "--agent", "gemini", "--no-lint"
            )
            self.assertEqual(res_no_lint.returncode, 0, res_no_lint.stderr)
            self.assertEqual(res_no_lint.stderr.strip(), "")
            self.assertTrue(Path(res_no_lint.stdout.strip()).is_file())

            # 4. Clean sheet produces no stderr noise.
            res_clean = self._atb(
                repo, "new", "Clean task", "--agent", "gemini",
                "--allow", "src/**", "--allow", "tests/**",
                "--deny", "CHANGELOG.md",
                "--body", "-",
                input_text=GOOD_BODY,
            )
            self.assertEqual(res_clean.returncode, 0, res_clean.stderr)
            self.assertEqual(res_clean.stderr.strip(), "")

    def test_real_sheet_edge_cases_avoid_false_positives(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._setup(Path(tmp))
            # 1. Background narrative mentioning a past task's start command is
            #    not an id-mismatch, whereas a preamble mismatch still fires.
            bg_body = (
                "\n> Run `atb start T010`\n\n"
                "## 背景\n\n"
                "- Previously T006 required running `atb start T006` manually.\n\n"
                "## 验收\n\n- [ ] pass\n"
            )
            self._write_sheet(repo, "T010", body=bg_body)
            res_bg = self._atb(repo, "lint", "T010", "--json")
            self.assertEqual(res_bg.returncode, 0, res_bg.stdout)
            self.assertEqual(json.loads(res_bg.stdout)["findings"], [])

            # 2. Bare filename shorthand (`app.py`) in ## 规则 resolves to
            #    `src/app.py` when allowed by scope, and still warns when not.
            shorthand_body = (
                "\n## 规则\n\n"
                "- 只改以下文件：`src/`、`app.py`。\n\n"
                "## 验收\n\n- [ ] pass\n"
            )
            self._write_sheet(repo, "T011", allow=["src/**"], body=shorthand_body)
            res_ok = self._atb(repo, "lint", "T011", "--json")
            self.assertEqual(res_ok.returncode, 0, res_ok.stdout)
            self.assertEqual(json.loads(res_ok.stdout)["findings"], [])

            self._write_sheet(repo, "T012", allow=["tests/**"], body=shorthand_body)
            res_warn = self._atb(repo, "lint", "T012", "--json")
            rules = [f["rule"] for f in json.loads(res_warn.stdout)["findings"]]
            self.assertIn("body-path-not-allowed", rules)

            # 3. Basename mentioned with "新文件" suppresses allow-missing-path.
            new_basename_body = (
                "\n> 逻辑全部放在新文件 `gc.py`。\n\n"
                "## 验收\n\n- [ ] pass\n"
            )
            self._write_sheet(
                repo, "T013",
                allow=["src/gc.py"],
                body=new_basename_body,
            )
            res_new = self._atb(repo, "lint", "T013", "--json")
            self.assertEqual(res_new.returncode, 0, res_new.stdout)
            self.assertEqual(json.loads(res_new.stdout)["findings"], [])


if __name__ == "__main__":
    unittest.main()
