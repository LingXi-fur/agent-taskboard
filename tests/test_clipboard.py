"""Tests for cross-platform clipboard copy and ``prompt`` / ``dispatch`` ``--copy``.

Every clipboard command is mocked: these tests never write to the real
system clipboard.
"""

from __future__ import annotations

import base64
import codecs
import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_taskboard import cli, clipboard, notes, sheet as sheet_mod


class _FakeTTY(io.StringIO):
    def isatty(self) -> bool:
        return True


def _fake_runner(calls: list[dict], *, fail_cmds: set[str] | None = None,
                 raise_cmds: dict[str, Exception] | None = None):
    fail_cmds = fail_cmds or set()
    raise_cmds = raise_cmds or {}

    def _run(argv, **kwargs):
        calls.append({"argv": list(argv), **kwargs})
        if argv[0] in raise_cmds:
            raise raise_cmds[argv[0]]
        rc = 1 if argv[0] in fail_cmds else 0
        return subprocess.CompletedProcess(argv, rc)

    return _run


class ClipboardUnitTests(unittest.TestCase):
    SAMPLE_ZH = "# 任务交接：T049 派活提示词一键复制\n\n中文内容：你好，世界！\n保留换行与符号：「—」\n"

    def test_macos_selects_pbcopy_and_utf8_chinese(self):
        calls: list[dict] = []
        result = clipboard.copy_text(
            self.SAMPLE_ZH,
            platform="darwin",
            env={"PATH": "/usr/bin", "LC_ALL": "C"},
            which=lambda name: "/usr/bin/pbcopy" if name == "pbcopy" else None,
            runner=_fake_runner(calls),
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.backend, "pbcopy")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["argv"], ["pbcopy"])
        self.assertEqual(calls[0]["stdout"], subprocess.DEVNULL)
        self.assertEqual(calls[0]["stderr"], subprocess.DEVNULL)
        self.assertEqual(calls[0]["input"], self.SAMPLE_ZH.encode("utf-8"))
        self.assertEqual(calls[0]["input"].decode("utf-8"), self.SAMPLE_ZH)
        # Non-UTF-8 LC_ALL is dropped and LC_CTYPE forced to UTF-8 so pbcopy
        # does not misinterpret Chinese as MacRoman.
        self.assertNotIn("LC_ALL", calls[0]["env"])
        self.assertEqual(calls[0]["env"]["LC_CTYPE"], "UTF-8")

    def test_windows_selects_clip_exe_with_utf16le_bom_for_chinese(self):
        calls: list[dict] = []
        result = clipboard.copy_text(
            self.SAMPLE_ZH,
            platform="win32",
            env={"PATH": r"C:\Windows\System32"},
            which=lambda name: r"C:\Windows\System32\clip.exe" if name == "clip.exe" else None,
            runner=_fake_runner(calls),
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.backend, "clip.exe")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["argv"], ["clip.exe"])
        payload = calls[0]["input"]
        self.assertTrue(payload.startswith(codecs.BOM_UTF16_LE))
        self.assertEqual(payload[len(codecs.BOM_UTF16_LE):], self.SAMPLE_ZH.encode("utf-16-le"))
        self.assertEqual(payload.decode("utf-16"), self.SAMPLE_ZH)

    def test_windows_falls_back_to_powershell_when_clip_fails_or_missing(self):
        calls: list[dict] = []
        result = clipboard.copy_text(
            self.SAMPLE_ZH,
            platform="win32",
            env={"PATH": r"C:\Windows\System32"},
            which=lambda name: f"C:\\bin\\{name}" if name in ("clip.exe", "powershell") else None,
            runner=_fake_runner(calls, fail_cmds={"clip.exe"}),
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.backend, "powershell")
        self.assertEqual([c["argv"][0] for c in calls], ["clip.exe", "powershell"])
        ps_call = calls[1]
        self.assertIn("Set-Clipboard", " ".join(ps_call["argv"]))
        # Text is piped via UTF-8 stdin, never interpolated into argv.
        self.assertNotIn("任务交接", " ".join(ps_call["argv"]))
        self.assertEqual(ps_call["input"], self.SAMPLE_ZH.encode("utf-8"))
        self.assertEqual(ps_call["input"].decode("utf-8"), self.SAMPLE_ZH)

    def test_linux_prefers_wl_copy_then_xclip_then_xsel(self):
        # 1) wl-copy wins when present and succeeds
        calls: list[dict] = []
        res1 = clipboard.copy_text(
            self.SAMPLE_ZH,
            platform="linux",
            env={"PATH": "/usr/bin"},
            which=lambda name: f"/usr/bin/{name}" if name in ("wl-copy", "xclip", "xsel") else None,
            runner=_fake_runner(calls),
        )
        self.assertTrue(res1.ok)
        self.assertEqual(res1.backend, "wl-copy")
        self.assertEqual(calls[0]["argv"], ["wl-copy"])
        self.assertEqual(calls[0]["input"].decode("utf-8"), self.SAMPLE_ZH)

        # 2) wl-copy missing -> xclip -selection clipboard
        calls2: list[dict] = []
        res2 = clipboard.copy_text(
            self.SAMPLE_ZH,
            platform="linux",
            env={"PATH": "/usr/bin"},
            which=lambda name: f"/usr/bin/{name}" if name in ("xclip", "xsel") else None,
            runner=_fake_runner(calls2),
        )
        self.assertTrue(res2.ok)
        self.assertEqual(res2.backend, "xclip")
        self.assertEqual(calls2[0]["argv"], ["xclip", "-selection", "clipboard"])
        self.assertEqual(calls2[0]["stdout"], subprocess.DEVNULL)
        self.assertEqual(calls2[0]["stderr"], subprocess.DEVNULL)
        self.assertEqual(calls2[0]["input"].decode("utf-8"), self.SAMPLE_ZH)

        # 3) wl-copy fails (e.g. no Wayland), xclip times out -> xsel --clipboard --input
        calls3: list[dict] = []
        res3 = clipboard.copy_text(
            self.SAMPLE_ZH,
            platform="linux",
            env={"PATH": "/usr/bin"},
            which=lambda name: f"/usr/bin/{name}" if name in ("wl-copy", "xclip", "xsel") else None,
            runner=_fake_runner(
                calls3,
                fail_cmds={"wl-copy"},
                raise_cmds={"xclip": subprocess.TimeoutExpired(["xclip"], 5)},
            ),
        )
        self.assertTrue(res3.ok)
        self.assertEqual(res3.backend, "xsel")
        self.assertEqual(
            [c["argv"] for c in calls3],
            [
                ["wl-copy"],
                ["xclip", "-selection", "clipboard"],
                ["xsel", "--clipboard", "--input"],
            ],
        )
        self.assertEqual(calls3[2]["input"].decode("utf-8"), self.SAMPLE_ZH)

    def test_no_clipboard_tool_returns_false_across_platforms(self):
        for plat in ("darwin", "win32", "linux"):
            calls: list[dict] = []
            res = clipboard.copy_text(
                self.SAMPLE_ZH,
                platform=plat,
                env={"PATH": ""},
                which=lambda _name: None,
                runner=_fake_runner(calls),
            )
            self.assertFalse(res.ok, plat)
            self.assertIsNone(res.backend, plat)
            self.assertEqual(calls, [], plat)

    def test_ssh_osc52_writes_base64_utf8_on_tty(self):
        calls: list[dict] = []
        tty = _FakeTTY()
        res = clipboard.copy_text(
            self.SAMPLE_ZH,
            platform="linux",
            env={"SSH_CONNECTION": "10.0.0.1 54321 10.0.0.2 22", "PATH": ""},
            which=lambda _name: None,
            runner=_fake_runner(calls),
            stream=tty,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.backend, "osc52")
        self.assertEqual(calls, [])
        raw = tty.getvalue()
        self.assertTrue(raw.startswith("\x1b]52;c;"))
        self.assertTrue(raw.endswith("\x07"))
        encoded = raw[len("\x1b]52;c;"):-1]
        self.assertEqual(base64.b64decode(encoded).decode("utf-8"), self.SAMPLE_ZH)

    def test_ssh_non_tty_skips_osc52_and_falls_back(self):
        calls: list[dict] = []
        non_tty = io.StringIO()
        res = clipboard.copy_text(
            self.SAMPLE_ZH,
            platform="linux",
            env={"SSH_CONNECTION": "10.0.0.1 54321 10.0.0.2 22", "PATH": ""},
            which=lambda _name: None,
            runner=_fake_runner(calls),
            stream=non_tty,
        )
        self.assertFalse(res.ok)
        self.assertEqual(non_tty.getvalue(), "")


class PromptDispatchCopyCliTests(unittest.TestCase):
    def _git_env(self, base: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["HOME"] = str(base)
        return env

    def _git(self, cwd: Path, base: Path, *args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=self._git_env(base),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )

    def _run_cli(
        self,
        repo: Path,
        argv: list[str],
        *,
        mock_which=None,
        mock_runner=None,
        platform: str = "darwin",
        extra_env: dict[str, str] | None = None,
    ) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        clean_env = {k: v for k, v in os.environ.items() if k != "SSH_CONNECTION"}
        clean_env["ATB_LANG"] = "zh"
        if extra_env:
            clean_env.update(extra_env)

        real_copy_text = clipboard.copy_text
        default_runner = mock_runner if mock_runner is not None else _fake_runner([])
        default_which = mock_which if mock_which is not None else (lambda _name: None)

        def _intercept_copy(text: str, **kwargs):
            return real_copy_text(
                text,
                platform=platform,
                env=clean_env,
                which=default_which,
                runner=default_runner,
                **kwargs,
            )

        old_cwd = os.getcwd()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, clean_env, clear=True))
            stack.enter_context(
                mock.patch.object(clipboard, "copy_text", side_effect=_intercept_copy)
            )
            stack.enter_context(contextlib.redirect_stdout(stdout))
            stack.enter_context(contextlib.redirect_stderr(stderr))
            try:
                os.chdir(repo)
                rc = cli.main(argv)
            finally:
                os.chdir(old_cwd)
        return rc, stdout.getvalue(), stderr.getvalue()

    def _setup_repo(self, base: Path, *, long_body: bool = False) -> Path:
        repo = base / "demo"
        repo.mkdir()
        self._git(repo, base, "init", "-q", "-b", "main")
        self._git(repo, base, "config", "user.name", "t")
        self._git(repo, base, "config", "user.email", "t@t")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
        self._git(repo, base, "add", "-A")
        self._git(repo, base, "commit", "-qm", "base")

        (repo / ".taskboard" / "tasks").mkdir(parents=True)
        (repo / ".taskboard" / "config.toml").write_text(
            'worktree_root = "../wts"\n', encoding="utf-8"
        )
        extra = ("\n" + "详细说明内容。" * 150 + "\n") if long_body else ""
        sheet1 = sheet_mod.Sheet(
            id="T001",
            title="中文派活测试",
            agent="gemini",
            status="todo",
            window="Gemini 窗口",
            allow=["src/**"],
            deny=["CHANGELOG.md"],
            test="python3 -c 'pass'",
            body=f"\n## 背景\n\n测试剪贴板复制中文内容。{extra}\n## 验收\n\n- [ ] 通过\n",
        )
        sheet2 = sheet_mod.Sheet(
            id="T002",
            title="Second task",
            agent="claude",
            status="todo",
            allow=["src/**"],
            body="\n## 背景\n\n第二单。\n\n## 验收\n\n- [ ] 完成\n",
        )
        (repo / ".taskboard" / "tasks" / "T001.md").write_text(
            sheet_mod.dump(sheet1), encoding="utf-8"
        )
        (repo / ".taskboard" / "tasks" / "T002.md").write_text(
            sheet_mod.dump(sheet2), encoding="utf-8"
        )
        self._git(repo, base, "add", "-A")
        self._git(repo, base, "commit", "-qm", "add tasks")

        rc, _out, err = self._run_cli(repo, ["start", "T001"])
        self.assertEqual(rc, 0, err)
        return repo

    def test_prompt_copy_matches_printed_verbatim_and_records_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._setup_repo(Path(tmp), long_body=True)

            # Without --copy: prints full text and writes no notes
            rc_plain, out_plain, err_plain = self._run_cli(repo, ["prompt", "T001"])
            self.assertEqual(rc_plain, 0, err_plain)
            self.assertEqual(notes.load_notes(repo, "T001"), [])

            # With --copy (zh): copies exact same text, prints 1 confirmation line
            calls: list[dict] = []
            rc_copy, out_copy, err_copy = self._run_cli(
                repo,
                ["prompt", "T001", "--copy"],
                mock_which=lambda name: "/usr/bin/pbcopy" if name == "pbcopy" else None,
                mock_runner=_fake_runner(calls),
                platform="darwin",
            )
            self.assertEqual(rc_copy, 0, err_copy)
            self.assertEqual(err_copy, "")
            self.assertEqual(len(calls), 1)
            copied_text = calls[0]["input"].decode("utf-8")
            self.assertEqual(copied_text, out_plain.removesuffix("\n"))
            self.assertEqual(len(out_copy.splitlines()), 1)
            self.assertEqual(
                out_copy.strip(),
                f"已复制 T001 的提示词（{len(copied_text):,} 字）",
            )
            self.assertIn(",", out_copy)  # > 1,000 chars formatted with comma

            # History / notes recorded and visible in ``atb log``
            stored = notes.load_notes(repo, "T001")
            self.assertEqual(len(stored), 1)
            self.assertEqual(stored[0]["by"], "atb")
            self.assertRegex(
                stored[0]["text"],
                r"^提示词已复制（\d{4}-\d{2}-\d{2} \d{2}:\d{2}）$",
            )

            rc_log, out_log, err_log = self._run_cli(repo, ["log", "T001"])
            self.assertEqual(rc_log, 0, err_log)
            self.assertIn("备注（atb）：提示词已复制（", out_log)

            # With --copy --lang en
            rc_en_plain, out_en_plain, _ = self._run_cli(repo, ["prompt", "T001", "--lang", "en"])
            self.assertEqual(rc_en_plain, 0)
            calls_en: list[dict] = []
            rc_en_copy, out_en_copy, err_en_copy = self._run_cli(
                repo,
                ["prompt", "T001", "--lang", "en", "--copy"],
                mock_which=lambda name: "/usr/bin/pbcopy" if name == "pbcopy" else None,
                mock_runner=_fake_runner(calls_en),
                platform="darwin",
            )
            self.assertEqual(rc_en_copy, 0, err_en_copy)
            copied_en = calls_en[0]["input"].decode("utf-8")
            self.assertEqual(copied_en, out_en_plain.removesuffix("\n"))
            self.assertEqual(
                out_en_copy.strip(),
                f"Copied prompt for T001 ({len(copied_en):,} chars)",
            )
            stored_after = notes.load_notes(repo, "T001")
            self.assertEqual(len(stored_after), 2)
            self.assertRegex(
                stored_after[1]["text"],
                r"^Prompt copied \(\d{4}-\d{2}-\d{2} \d{2}:\d{2}\)$",
            )

    def test_prompt_copy_json_matches_printed_json_verbatim(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._setup_repo(Path(tmp))
            rc_plain, out_plain, _ = self._run_cli(repo, ["prompt", "T001", "--json"])
            self.assertEqual(rc_plain, 0)
            calls: list[dict] = []
            rc_copy, out_copy, err_copy = self._run_cli(
                repo,
                ["prompt", "T001", "--json", "--copy"],
                mock_which=lambda name: "/usr/bin/wl-copy" if name == "wl-copy" else None,
                mock_runner=_fake_runner(calls),
                platform="linux",
            )
            self.assertEqual(rc_copy, 0, err_copy)
            copied = calls[0]["input"].decode("utf-8")
            self.assertEqual(copied, out_plain.removesuffix("\n"))
            self.assertEqual(json.loads(copied)["branch"], json.loads(out_plain)["branch"])
            self.assertIn("已复制 T001 的提示词", out_copy)

    def test_prompt_copy_fallback_prints_full_text_and_skips_note(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._setup_repo(Path(tmp))
            rc_plain, out_plain, _ = self._run_cli(repo, ["prompt", "T001"])
            self.assertEqual(rc_plain, 0)

            calls: list[dict] = []
            rc_fb, out_fb, err_fb = self._run_cli(
                repo,
                ["prompt", "T001", "--copy"],
                mock_which=lambda _name: None,
                mock_runner=_fake_runner(calls),
                platform="linux",
            )
            self.assertEqual(rc_fb, 0)
            self.assertEqual(calls, [])
            self.assertEqual(out_fb, out_plain)
            self.assertIn("没有找到剪贴板工具，已打印", err_fb)
            # Nothing was copied, so no "prompt copied" note is written.
            self.assertEqual(notes.load_notes(repo, "T001"), [])

            # English fallback message
            rc_fb_en, out_fb_en, err_fb_en = self._run_cli(
                repo,
                ["prompt", "T001", "--lang", "en", "--copy"],
                mock_which=lambda _name: None,
                mock_runner=_fake_runner(calls),
                platform="linux",
            )
            self.assertEqual(rc_fb_en, 0)
            self.assertIn("# Task handoff: T001", out_fb_en)
            self.assertIn("No clipboard tool found; printed instead.", err_fb_en)

    def test_dispatch_copy_matches_printed_verbatim_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._setup_repo(Path(tmp))

            # zh
            rc_plain, out_plain, _ = self._run_cli(repo, ["dispatch"])
            self.assertEqual(rc_plain, 0)

            calls: list[dict] = []
            rc_copy, out_copy, err_copy = self._run_cli(
                repo,
                ["dispatch", "--copy"],
                mock_which=lambda name: r"C:\Windows\System32\clip.exe" if name == "clip.exe" else None,
                mock_runner=_fake_runner(calls),
                platform="win32",
            )
            self.assertEqual(rc_copy, 0, err_copy)
            self.assertEqual(err_copy, "")
            self.assertEqual(len(calls), 1)
            copied = calls[0]["input"].decode("utf-16")
            self.assertEqual(copied, out_plain.removesuffix("\n"))
            self.assertEqual(
                out_copy.strip(),
                f"已复制派活清单（{len(copied):,} 字）",
            )
            # dispatch --copy does not write per-task notes
            self.assertEqual(notes.load_notes(repo, "T001"), [])
            self.assertEqual(notes.load_notes(repo, "T002"), [])

            # en
            rc_en_plain, out_en_plain, _ = self._run_cli(repo, ["dispatch", "--lang", "en"])
            calls_en: list[dict] = []
            rc_en_copy, out_en_copy, _ = self._run_cli(
                repo,
                ["dispatch", "--lang", "en", "--copy"],
                mock_which=lambda name: "/usr/bin/xclip" if name == "xclip" else None,
                mock_runner=_fake_runner(calls_en),
                platform="linux",
            )
            self.assertEqual(rc_en_copy, 0)
            copied_en = calls_en[0]["input"].decode("utf-8")
            self.assertEqual(copied_en, out_en_plain.removesuffix("\n"))
            self.assertEqual(
                out_en_copy.strip(),
                f"Copied dispatch checklist ({len(copied_en):,} chars)",
            )

            # fallback when no tool exists
            rc_fb, out_fb, err_fb = self._run_cli(
                repo,
                ["dispatch", "--copy"],
                mock_which=lambda _name: None,
                mock_runner=_fake_runner([]),
                platform="linux",
            )
            self.assertEqual(rc_fb, 0)
            self.assertEqual(out_fb, out_plain)
            self.assertIn("没有找到剪贴板工具，已打印", err_fb)


if __name__ == "__main__":
    unittest.main()
