"""Iteration 19. Exercise CLI edits only in disposable directories."""

from __future__ import annotations

import ast
import io
import json
import os
import stat
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent_taskboard import _fingerprint, cli, completion, config, mcp_install, mcp_server
from tests.test_zero_waste_runtime import _fresh

NAME = "agent-taskboard"
CLIENTS = ("claude", "cursor", "codex", "antigravity", "opencode", "opencode-v1")


def servers(client, data):
    if client == "codex":
        return data.get("mcp_servers", {})
    if client == "opencode":
        return data["mcp"]["servers"]
    return data["mcp" if client == "opencode-v1" else "mcpServers"]


def parse(client, text):
    if client == "codex":
        return tomllib.loads(text)
    return json.loads(text[text.index("{"):])


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.enterContext(patch.dict(os.environ, APPDATA="", XDG_CONFIG_HOME=""))
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.object(config, "find_repo_root", return_value=self.root))

    def invoke(self, *args, error=False):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = cli.main(["mcp", *map(str, args)])
            except SystemExit as exc:
                code = exc.code
        self.assertEqual(code, 2 if error else 0, err.getvalue() or out.getvalue())
        if error:
            self.assertTrue(err.getvalue())
            return err.getvalue()
        return out.getvalue()

    def plan(self, *args):
        data = json.loads(self.invoke(*args, "--json"))
        self.assertEqual(set(data), {"action", "applied", "backup_path", "client", "scope",
                                     "target", "format", "entry", "preview"})
        return data

    def test_all_clients_lifecycle_and_print_parity(self):
        self.assertEqual(mcp_install.INSTALLABLE_CLIENTS, (*CLIENTS, "generic"))
        (self.root / "repo space").mkdir()
        for client in CLIENTS:
            with self.subTest(client=client):
                path = self.root / client / "settings"
                base = [client, "--target", path, "--repo", self.root / 'repo space']
                install = ["--install", *base]
                uninstall = ["--uninstall", *base]
                plan = self.plan(*install)
                self.assertEqual(plan["client"], client)
                self.assertEqual(plan["format"], "toml" if client == "codex" else "json")
                self.assertEqual(plan["action"], "create")
                self.assertFalse(plan["applied"])
                self.assertIsNone(plan["backup_path"])
                self.assertEqual(self.plan(*uninstall, "--apply")["action"], "absent")
                self.assertFalse(path.parent.exists())
                result = self.plan(*install, "--apply")
                self.assertTrue(result["applied"])
                self.assertIsNone(result["backup_path"])
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                original = path.read_bytes()
                flags = ["--scan-only", "--read-only"]
                self.assertEqual(self.plan(*install, *flags)["action"], "update")
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(list(path.parent.iterdir()), [path])
                update = self.plan(*install, *flags, "--apply")
                self.assertEqual(update["action"], "update")
                self.assertEqual(Path(update["backup_path"]).read_bytes(), original)
                expected = parse(client, self.invoke("--print-config", client, *base[3:], *flags))
                self.assertEqual(parse(client, path.read_text(encoding="utf-8")), expected)
                self.assertEqual(update["entry"], servers(client, expected)[NAME])
                self.assertEqual(parse(client, update["preview"]), expected)
                with patch.object(mcp_install, "_write", side_effect=AssertionError):
                    noop = self.plan(*install, *flags, "--apply")
                    self.assertEqual(noop["action"], "unchanged")
                    self.assertFalse(noop["applied"])
                    self.assertEqual(self.plan(*uninstall)["action"], "remove")
                old = path.read_bytes()
                removed = self.plan(*uninstall, "--apply")
                self.assertEqual(removed["action"], "remove")
                self.assertTrue(removed["applied"])
                self.assertEqual(Path(removed["backup_path"]).read_bytes(), old)
                self.assertNotIn(NAME, servers(client, parse(client, path.read_text(encoding="utf-8"))))
                with patch.object(mcp_install, "_write", side_effect=AssertionError):
                    self.assertEqual(self.plan(*uninstall, "--apply")["action"], "absent")
                demo = self.plan("--install", client, "--target", path, "--demo", *flags)
                printed = parse(client, mcp_server.format_client_config(client, sample=True))
                self.assertEqual(demo["entry"], servers(client, printed)[NAME])

    def test_locations_and_dry_run(self):
        for client, project, user in (
            ("claude", ".mcp.json", ".claude.json"),
            ("cursor", ".cursor/mcp.json", ".cursor/mcp.json"),
            ("codex", ".codex/config.toml", ".codex/config.toml"),
            ("antigravity", None, ".gemini/antigravity/mcp_config.json"),
            ("opencode", "opencode.json", ".config/opencode/opencode.json"),
            ("opencode-v1", "opencode.json", ".config/opencode/opencode.json"),
        ):
            default = "user" if client in ("codex", "antigravity") else "project"
            self.assertEqual(self.plan("--install", client)["scope"], default)
            for scope, root, path in (("user", self.home, user), ("project", self.root, project)):
                if path:
                    data = self.plan("--install", client, "--scope", scope, "--demo")
                    self.assertEqual(data["target"], str(root / path))
                    self.assertEqual(data["scope"], scope)
        summary = self.invoke("--install", "cursor")
        for token in ("create", str(Path(".cursor/mcp.json")), NAME,
                      "Dry-run only — pass --apply to write atomically (automatic backup created)."):
            self.assertIn(token, summary)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_platform_config_overrides_use_disposable_paths(self):
        self.assertEqual(os.environ["APPDATA"], "")
        self.assertEqual(os.environ["XDG_CONFIG_HOME"], "")
        for platform, key in (("win32", "APPDATA"), ("linux", "XDG_CONFIG_HOME")):
            dest = self.root / platform
            with patch.dict(os.environ, {key: str(dest)}), patch("sys.platform", platform), \
                    patch.object(mcp_install, "os", wraps=os) as env:
                env.name = "nt" if platform == "win32" else "posix"
                env.environ = os.environ
                self.assertEqual(mcp_install._target("codex", "user", None, None), dest / "codex/config.toml")

    def test_validation(self):
        for flags in (["--json"], ["--target", "config"], ["--apply"], ["--scope", "user"]):
            for mode in ([], ["--print-config"]):
                self.assertIn("--install", self.invoke(*mode, *flags, error=True))
        for flags in (
            ["--install", "all"], ["--uninstall", "all"],
            ["--install", "cursor", "--app"],
            ["--install", "codex", "--uninstall", "claude"],
            ["--print-config", "--install", "cursor"],
            ["--uninstall", "codex", "--print-config", "codex"],
            ["--install", "codex", "--demo", "--repo", self.root],
        ):
            self.invoke(*flags, error=True)
        args = ["--install", "antigravity", "--scope", "project"]
        self.assertIn("only supports --scope user", self.invoke(*args, error=True))
        with patch.object(config, "find_repo_root", side_effect=cli.AtbError("outside")):
            self.assertIn("Git repository", self.invoke("--install", "claude", error=True))
            self.assertEqual(self.plan(*args, "--target", self.root / "test")["action"], "create")
            self.assertEqual(self.plan("--install", "cursor", "--repo", self.root)["action"], "create")
            self.assertEqual(self.plan("--install", "codex")["entry"]["args"], ["mcp"])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_json_siblings_and_numbered_backups(self):
        for client in CLIENTS:
            if client == "codex":
                continue
            path = self.root / client
            original = {"theme": "青", "mcpServers": {}, "mcp": {"servers": {}, "enabled": True}}
            servers(client, original)["other"] = {"token": "secret"}
            raw = json.dumps(original).encode()
            path.write_bytes(raw)
            path.chmod(0o640)
            args = [client, "--target", path, "--apply"]
            plan = self.plan("--install", *args)
            self.assertNotIn("secret", str(plan))
            backup = Path(str(path) + ".bak")
            self.assertEqual(backup.read_bytes(), raw)
            if os.name != "nt":
                for file in (path, backup):
                    self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
            updated = path.read_bytes()
            self.plan("--uninstall", *args)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), original)
            self.assertEqual(backup.read_bytes(), raw)
            self.assertEqual(Path(str(backup) + ".1").read_bytes(), updated)

    def test_json_reinstall_only_updates_managed_fields(self):
        for client in CLIENTS:
            if client == "codex":
                continue
            with self.subTest(client=client):
                path = self.root / client
                args = ["--install", client, "--target", path, "--apply"]
                extras = {"env": {"KEY": "secret"}, "disabled": True, "timeout": 1.25,
                          "autoApprove": ["list"], "custom": {"青": [None, 3]}}
                if client.startswith("opencode"):
                    extras["args"] = ["user"]
                else:
                    extras["type"] = "stdio"
                data = {"mcpServers": {}, "mcp": {"servers": {}}}
                servers(client, data)[NAME] = {**extras, "command": "old"}
                path.write_text(json.dumps(data), encoding="utf-8")
                plan = self.plan(*args)
                self.assertNotIn("secret", str(plan))
                servers(client, data)[NAME].update(plan["entry"])
                self.assertEqual(json.loads(path.read_bytes()), data)
                with patch.object(mcp_install, "_write", side_effect=AssertionError):
                    self.assertEqual(self.plan(*args)["action"], "unchanged")
                for invalid in (None, False, [], "old"):
                    servers(client, data)[NAME] = invalid
                    raw = json.dumps(data).encode()
                    path.write_bytes(raw)
                    self.assertIn("object", self.invoke(*args, error=True))
                    self.assertEqual(path.read_bytes(), raw)

    def test_opencode_conflict_in_both_directions(self):
        path = self.root / "opencode.json"
        for client, other in (("opencode", "opencode-v1"), ("opencode-v1", "opencode")):
            data = {"mcp": {"servers": {}}}
            servers(other, data)[NAME] = {"type": "local", "command": ["old"]}
            for both in (False, True):
                if both:
                    servers(client, data)[NAME] = {}
                raw = json.dumps(data).encode()
                path.write_bytes(raw)
                for mode in ("--install", "--uninstall"):
                    if both and mode == "--uninstall":
                        plan = self.plan(mode, client, "--apply")
                        self.assertEqual(plan["action"], "remove")
                        after = json.loads(path.read_bytes())
                        self.assertNotIn(NAME, servers(client, after))
                        self.assertIn(NAME, servers(other, after))
                        for backup in self.root.glob("opencode.json.bak*"):
                            backup.unlink()
                        path.write_bytes(raw)
                    else:
                        err = self.invoke(mode, client, "--apply", error=True)
                        self.assertIn(f"atb mcp --uninstall {other} --apply", err)
                        self.assertEqual(path.read_bytes(), raw)
                        self.assertEqual(list(self.root.iterdir()), [path])

    def test_json_numbers_and_streaming_byte_limit(self):
        path = self.root / ".mcp.json"
        for number in ("1e-400", "1e400", "1.000000000000000000001", "Infinity", "-Infinity", "NaN"):
            raw = ('{"n":' + number + '}').encode()
            path.write_bytes(raw)
            self.assertIn("number", self.invoke("--install", "claude", "--apply", error=True))
            self.assertEqual(path.read_bytes(), raw)
        nested = b'{"n":' + b"[" * 800 + b"0" + b"]" * 800 + b"}"
        path.write_bytes(nested)
        self.assertIn("1 MiB", self.invoke("--install", "claude", "--apply", error=True))
        self.assertEqual(path.read_bytes(), nested)
        self.assertEqual(list(self.root.iterdir()), [path])

        def chunks(*args):
            yield "青" * 4
            raise AssertionError("encoder consumed input past byte cap")

        with (patch.object(mcp_install, "_MAX_CONFIG_BYTES", 10),
              patch.object(json.JSONEncoder, "iterencode", chunks)):
            with self.assertRaisesRegex(cli.AtbError, "1 MiB"):
                mcp_install._json_document({})

    def test_codex_surgical_reinstall_and_nan(self):
        path = self.root / "settings.toml"
        args = ["codex", "--target", path, "--apply"]
        user = '''startup_timeout_sec = 42 # custom
enabled = false
enabled_tools = ["list", "scan"]
cwd = "青"
# do not move
'''
        env = '''[mcp_servers.agent-taskboard.env]
KEY = "secret"
'''
        other = "[mcp_servers.other]\na = nan\nnested = [1, {value = nan}]\n"
        header = "[mcp_servers.agent-taskboard] # managed\n"
        for fields in ('  "command"  = "old" # cmd\nargs = [\n  "old", # arg\n] # end\n', ""):
            original = other + header + fields + user + env
            path.write_text(original, encoding="utf-8")
            plan = self.plan("--install", *args)
            self.assertNotIn("secret", str(plan))
            edited = path.read_text(encoding="utf-8")
            for fragment in (user, header, env, other):
                self.assertIn(fragment, edited)
            if fields:
                self.assertIn('  "command"  = "atb" # cmd', edited)
                self.assertIn("# arg", edited)
                self.assertIn("# end", edited)
            expected = tomllib.loads(original)
            expected["mcp_servers"][NAME].update(plan["entry"])
            self.assertTrue(mcp_install._toml_equal(tomllib.loads(edited), expected))
            with patch.object(mcp_install, "_write", side_effect=AssertionError):
                self.assertEqual(self.plan("--install", *args)["action"], "unchanged")
            self.plan("--uninstall", *args)
            self.assertTrue(mcp_install._toml_equal(tomllib.loads(path.read_text(encoding="utf-8")),
                                                    tomllib.loads(other)))
        for other_type in (1.0, True):
            self.assertFalse(mcp_install._toml_equal({"a": [1]}, {"a": [other_type]}))

    def test_toml_boundaries_comments_subtables_and_quotes(self):
        before = '''# [mcp_servers.agent-taskboard]
note = """
[mcp_servers."agent-taskboard"]
# still a string
"""
[mcp_servers.other]
args = [
  ["nested"], # [end]
  "a#b",
]
'''
        after = """[mcp_servers.agent-taskboard.env]
TOKEN = 'secret'
[other]
message = '''
[mcp_servers.agent-taskboard]
'''
[[other.items]]
value = 3"""
        for quote in ('"', "'", ''):
            with self.subTest(quote=quote):
                path = self.root / "config.toml"
                middle = f'''[ mcp_servers . {quote}agent-taskboard{quote} ] # header
command = """unexpected
[not.a.table]
""" # old
args = [
  "a", # arg
  "b",
]
# keep
'''
                original = before + middle + after
                path.write_bytes(original.replace("\n", "\r\n").encode())
                args = ["codex", "--target", path, "--apply"]
                plan = self.plan("--install", *args)
                self.assertNotIn("secret", str(plan))
                new = path.read_text(encoding="utf-8")
                self.assertTrue(new.startswith(before))
                self.assertTrue(new.endswith(after))
                for comment in ("# header", "# old", "# arg", "# keep"):
                    self.assertIn(comment, new)
                self.assertNotIn(b"\n", path.read_bytes().replace(b"\r\n", b""))
                expected = tomllib.loads(original)
                expected["mcp_servers"][NAME] = {**plan["entry"], "env": {"TOKEN": "secret"}}
                self.assertEqual(tomllib.loads(new), expected)
                self.assertEqual(self.plan("--install", *args)["action"], "unchanged")
                self.plan("--uninstall", *args)
                del expected["mcp_servers"][NAME]
                self.assertEqual(tomllib.loads(path.read_text(encoding="utf-8")), expected)

    def test_unsafe_or_malformed_never_creates_a_backup(self):
        path = self.root / "bad"
        for client, raw in (
            ("claude", b"{"), ("cursor", b"[]"), ("cursor", b'{"mcpServers":[]}'),
            ("claude", b'{"x":1,"x":2}'), ("claude", b'{"x":NaN}'),
            ("opencode", b'{"mcp":{"servers":null}}'), ("opencode-v1", b'{"mcp":0}'),
            ("codex", b"[broken"), ("codex", b"mcp_servers = 5"),
            ("codex", b"mcp_servers = {}"), ("codex", b'mcp_servers.agent-taskboard.command="x"'),
            ("codex", b'[mcp_servers]\nagent-taskboard.command = "x"'),
            ("codex", b'[mcp_servers]\nagent-taskboard = { command = "x", timeout = 5 }'),
            ("claude", b"\xff"), ("codex", b"\xff"), ("codex", b"#" * (1024**2 + 1)),
        ):
            path.write_bytes(raw)
            for mode in ("--install", "--uninstall"):
                self.invoke(mode, client, "--target", path, "--apply", error=True)
                self.assertEqual(path.read_bytes(), raw)
                self.assertEqual(list(self.root.iterdir()), [path])
        self.invoke("--install", "claude", "--target", self.root, "--apply", error=True)

    def test_codex_user_location_and_nested_values(self):
        path = self.home / ".codex/config.toml"
        self.plan("--install", "codex", "--apply")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        original = '''[mcp_servers."agent-taskboard"]
env.KEY = "secret"
http_headers = { X = "keep" }
command = "old"
[[mcp_servers.agent-taskboard.options]]
key = "value"
[mcp_servers."name.with.#.dots"]
command = "other"'''
        path.write_text(original, encoding="utf-8")
        plan = self.plan("--install", "codex", "--apply")
        self.assertNotIn("secret", str(plan))
        expected = tomllib.loads(original)
        expected["mcp_servers"][NAME].update(plan["entry"])
        self.assertEqual(tomllib.loads(path.read_text(encoding="utf-8")), expected)
        self.plan("--uninstall", "codex", "--apply")
        del expected["mcp_servers"][NAME]
        self.assertEqual(tomllib.loads(path.read_text(encoding="utf-8")), expected)

    def test_repo_validation_preserves_path_for_security_checks(self):
        for repo in ("~no_such_user_xyz", self.root / "missing"):
            self.assertIn("--repo", self.invoke("--install", "claude", "--repo", repo, "--apply", error=True))
        alias = self.root / "alias"
        try:
            alias.symlink_to(self.root, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable")
        self.invoke("--install", "cursor", "--repo", alias, "--apply", error=True)
        self.assertFalse((self.root / ".cursor").exists())

    @unittest.skipUnless(os.name == "posix", "POSIX advisory locks")
    def test_existing_lock_prevents_backup_and_lock_held_through_replace(self):
        import fcntl

        path = self.root / ".mcp.json"
        path.write_bytes(b"{}")
        with path.open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIn("locked", self.invoke("--install", "claude", "--apply", error=True))
            self.assertEqual(list(self.root.iterdir()), [path])
        replace = os.replace

        def verify_lock(*args, **kwargs):
            with path.open("rb") as handle:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            replace(*args, **kwargs)

        with patch.object(os, "replace", side_effect=verify_lock) as swapped:
            self.plan("--install", "claude", "--apply")
            swapped.assert_called_once()

    @unittest.skipUnless(_fingerprint._USE_DIR_FD, "directory descriptors")
    def test_descriptor_relative_private_files_and_replace(self):
        path = self.root / ".mcp.json"
        path.write_bytes(b"{}")
        path.chmod(0o644)
        opened = []
        real_open, real_replace = os.open, os.replace

        def check_open(name, flags, mode=0o777, *, dir_fd=None):
            if flags & os.O_CREAT:
                self.assertIsNotNone(dir_fd)
                self.assertEqual(name, Path(name).name)
                self.assertTrue(flags & os.O_EXCL)
                self.assertTrue(flags & os.O_NOFOLLOW)
                self.assertEqual(mode, 0o600)
                opened.append((name, dir_fd))
            return real_open(name, flags, mode, dir_fd=dir_fd)

        def check_replace(src, dst, *, src_dir_fd, dst_dir_fd):
            self.assertEqual(opened, [(path.name + ".bak", src_dir_fd), (src, src_dir_fd)])
            self.assertEqual(dst, path.name)
            self.assertEqual(src_dir_fd, dst_dir_fd)
            for name, fd in opened:
                self.assertEqual(stat.S_IMODE(os.stat(name, dir_fd=fd).st_mode), 0o600)
            real_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

        with patch.object(os, "open", check_open), patch.object(os, "replace", side_effect=check_replace) as swap:
            plan = self.plan("--install", "claude", "--apply")
            swap.assert_called_once()
        self.assertEqual(stat.S_IMODE(Path(plan["backup_path"]).stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    @unittest.skipUnless(_fingerprint._USE_DIR_FD, "directory descriptors")
    def test_parent_swap_cannot_redirect_temp_or_replacement(self):
        backup = mcp_install._backup
        outsider = self.root / "outside"
        outsider.mkdir()
        victim = outsider / "settings"
        victim.write_bytes(b"{}")
        for pinned in (True, False):
            with self.subTest(pinned=pinned):
                parent = self.root / str(pinned)
                moved = self.root / f"moved-{pinned}"
                parent.mkdir()
                target = parent / victim.name
                target.write_bytes(b"{}")

                def redirect_after_backup(*args):
                    result = backup(*args)
                    parent.rename(moved)
                    parent.symlink_to(outsider, target_is_directory=True)
                    return result

                with (patch.object(_fingerprint, "_USE_DIR_FD", pinned),
                      patch.object(mcp_install, "_backup", redirect_after_backup)):
                    self.invoke("--install", "claude", "--target", target, "--apply", error=not pinned)
                self.assertEqual(victim.read_bytes(), b"{}")
                self.assertEqual(list(outsider.iterdir()), [victim])
                self.assertEqual((moved / "settings.bak").read_bytes(), b"{}")
                self.assertEqual("mcpServers" in json.loads((moved / "settings").read_bytes()), pinned)

    @unittest.skipUnless(os.name == "posix", "POSIX permissions")
    def test_private_backup_and_read_only_user_config(self):
        path = self.root / "settings"
        path.write_bytes(b"{}")
        path.chmod(0o400)
        args = ["--install", "claude", "--scope", "user", "--target", path, "--apply"]
        result = self.plan(*args)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o400)
        self.assertEqual(stat.S_IMODE(Path(result["backup_path"]).stat().st_mode), 0o600)

    def test_concurrent_creation_never_replaced(self):
        path = self.root / ".mcp.json"
        link = os.link

        def claim_first(*args, **kwargs):
            path.write_bytes(b"external")
            link(*args, **kwargs)

        with patch.object(os, "link", claim_first):
            self.invoke("--install", "claude", "--apply", error=True)
        self.assertEqual(path.read_bytes(), b"external")
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_same_content_inode_swap_rejected_with_and_without_dir_fd(self):
        path = self.root / ".mcp.json"
        finish = mcp_install._finish_file

        def swap(stream, filename, mode):
            finish(stream, filename, mode)
            if filename.suffix == ".tmp":
                other = self.root / "external"
                other.write_bytes(b"{}")
                other.replace(path)

        for enabled in (False, _fingerprint._USE_DIR_FD):
            path.write_bytes(b"{}")
            with patch.object(_fingerprint, "_USE_DIR_FD", enabled), patch.object(mcp_install, "_finish_file", swap):
                self.assertIn("changed", self.invoke("--install", "claude", "--apply", error=True))
            self.assertEqual(path.read_bytes(), b"{}")

    def test_external_change_before_replace_is_preserved(self):
        path = self.root / ".mcp.json"
        path.write_bytes(b"{}")
        finish = mcp_install._finish_file

        def concurrent_edit(stream, filename, mode):
            finish(stream, filename, mode)
            if filename.suffix != ".bak":
                path.write_bytes(b'{"external": true}')

        with patch.object(mcp_install, "_finish_file", concurrent_edit):
            self.assertIn("changed", self.invoke("--install", "claude", "--apply", error=True))
        self.assertEqual(path.read_bytes(), b'{"external": true}')
        self.assertEqual((self.root / ".mcp.json.bak").read_bytes(), b"{}")
        self.assertEqual(len(list(self.root.iterdir())), 2)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "POSIX FIFO")
    def test_fifo(self):
        path = self.root / "fifo"
        os.mkfifo(path)
        self.invoke("--install", "claude", "--target", path, "--apply", error=True)
        self.assertTrue(path.is_fifo())

    def test_symlinks_and_exclusive_backup(self):
        path = self.root / "config"
        path.write_bytes(b"{}")
        link = self.root / "alias"
        try:
            link.symlink_to(path)
        except OSError:
            self.skipTest("symlinks unavailable")
        parent = self.root / "parent"
        parent.symlink_to(self.root, target_is_directory=True)
        for target in (link, parent / "missing" / "config"):
            self.invoke("--install", "claude", "--target", target, "--apply", error=True)
        self.assertFalse((self.root / "missing").exists())
        self.assertEqual(path.read_bytes(), b"{}")
        victim = self.root / "victim"
        victim.write_bytes(b"safe")
        (self.root / "config.bak").symlink_to(victim)
        self.plan("--install", "claude", "--target", path, "--apply")
        self.assertEqual((self.root / "config.bak.1").read_bytes(), b"{}")
        self.assertEqual(victim.read_bytes(), b"safe")

    def test_replace_failure_and_toml_verification(self):
        path = self.root / "config"
        path.write_bytes(b"# keep")
        args = ["--install", "codex", "--target", path, "--apply"]
        with patch.object(mcp_server, "codex_table", return_value="[wrong]\n"):
            self.invoke(*args, error=True)
        self.assertEqual(list(self.root.iterdir()), [path])
        with patch.object(os, "replace", side_effect=OSError("busy")):
            self.invoke(*args, error=True)
        self.assertEqual(path.read_bytes(), b"# keep")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["config", "config.bak"])


class InitSafetyTests(unittest.TestCase):
    def test_unsafe_files_fail_before_writes(self):
        for name in (".gitignore", ".taskboard/config.toml"):
            for kind in ("symlink", "fifo", "oversize"):
                with self.subTest(name=name, kind=kind), tempfile.TemporaryDirectory() as tmp:
                    repo = Path(tmp)
                    target = repo / name
                    target.parent.mkdir(exist_ok=True)
                    victim = repo / "victim"
                    victim.write_bytes(b"# untouched")
                    if kind == "symlink":
                        try:
                            target.symlink_to(victim)
                        except OSError:
                            if os.name != "nt":
                                raise
                            continue
                    elif kind == "fifo":
                        if not hasattr(os, "mkfifo"):
                            continue
                        os.mkfifo(target)
                    else:
                        target.write_bytes(b"#" * (256 * 1024 + 1))
                    err = io.StringIO()
                    with patch.object(config, "find_repo_root", return_value=repo), redirect_stderr(err):
                        self.assertEqual(cli.main(["init", "--json"]), 2)
                    self.assertIn(target.name, err.getvalue())
                    self.assertEqual(victim.read_bytes(), b"# untouched")
                    self.assertFalse((repo / ".taskboard/tasks").exists())
                    self.assertFalse((repo / (".gitignore" if name != ".gitignore" else ".taskboard")).exists())

    def test_gitignore_atomic_failure_and_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / ".gitignore"
            original = b"# local\r\nbuild/"
            path.write_bytes(original)
            with patch.object(os, "replace", side_effect=OSError("busy")):
                with self.assertRaises(cli.AtbError):
                    cli._ensure_gitignore(root)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(root.iterdir()), [path])
            cli._ensure_gitignore(root)
            self.assertTrue(path.read_bytes().startswith(original + b"\r\n.taskboard/runs/\r\n"))


class StackTests(unittest.TestCase):
    def test_only_exact_markers_and_structured_pytest_signals(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("package.json", "bun.lock.bak", "jest.config.js.old", "vitest.config.mjs~"):
                (root / name).touch()
            manifest = root / "pyproject.toml"
            for text in ('[project]\ndependencies = [\n# "pytest"\n]', '# [tool.pytest]',
                         '[project]\ndependencies = ["pytest-cov"]', '[tool.pytest.ini_options',
                         'dependencies = ["pytest"]', '[tool.other]\npytest = "8"',
                         '[tool.poetry.dependencies]\npytest = false'):
                with self.subTest(text=text):
                    manifest.write_text(text, encoding="utf-8")
                    self.assertEqual(config.detect_test_command(root), ("", "none"))
            for text in ("[tool.pytest]", "[tool.pytest.ini_options]",
                         '[project]\ndependencies = ["PyTest>=8"]',
                         '[project.optional-dependencies]\ntest = ["pytest[testing]"]',
                         '[dependency-groups]\ndev = [{include-group="lint"}, "pytest"]',
                         '[tool.poetry.dependencies]\npytest = "^8"',
                         '[tool.poetry.group.dev.dependencies]\npytest = "^8"'):
                with self.subTest(text=text):
                    manifest.write_text(text, encoding="utf-8")
                    self.assertEqual(config.detect_test_command(root)[1], "python-pytest")
            for ext in ("js", "cjs", "mjs", "ts", "cts", "mts", "json"):
                marker = root / f"jest.config.{ext}"
                marker.touch()
                self.assertEqual(config.detect_test_command(root)[1], "jest")
                marker.unlink()

    def test_signals_and_precedence(self):
        for files, expected in (
            ({"pytest.ini", "uv.lock"}, ("uv run pytest", "python-uv-pytest")),
            ({"conftest.py", "uv.lock"}, ("uv run pytest", "python-uv-pytest")),
            ({"pyproject.toml", "uv.lock"}, ("uv run pytest", "python-uv-pytest")),
            ({"pyproject.toml"}, ("pytest", "python-pytest")),
            ({"setup.cfg"}, ("pytest", "python-pytest")),
            ({"gradlew", "gradlew.bat", "build.gradle"}, ("gradlew.bat test" if os.name == "nt" else "./gradlew test", "gradle")),
            ({"build.gradle"}, ("gradle test", "gradle")),
            ({"build.gradle.kts"}, ("gradle test", "gradle")),
            ({"pom.xml"}, ("mvn test", "maven")),
            ({"solution.sln"}, ("dotnet test", "dotnet")),
            ({"App.csproj"}, ("dotnet test", "dotnet")),
            ({"Gemfile", "spec"}, ("bundle exec rspec", "ruby-rspec")),
            ({"mix.exs"}, ("mix test", "elixir")),
            ({"composer.json", "phpunit.xml"}, ("./vendor/bin/phpunit", "php-phpunit")),
            ({"composer.json", "phpunit.xml.dist"}, ("./vendor/bin/phpunit", "php-phpunit")),
            ({"Gemfile", "composer.json", "uv.lock"}, ("", "none")),
        ):
            with self.subTest(files=files), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                for name in files:
                    if name == "spec":
                        (root / name).mkdir()
                    else:
                        text = {"pyproject.toml": '[project]\ndependencies = ["pytest>=8"]',
                                "setup.cfg": "[tool:pytest]"}.get(name, "")
                        (root / name).write_text(text, encoding="utf-8")
                        if name == "gradlew":
                            (root / name).chmod(0o755)
                self.assertEqual(config.detect_test_command(root), expected)

    def test_node_fallbacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / "package.json"
            package.write_text('{"scripts":{"test":"echo no test specified"}}', encoding="utf-8")
            for ext in ("ts", "js", "mts", "mjs", "cts", "cjs"):
                marker = root / ("vitest.config." + ext)
                marker.touch()
                self.assertEqual(config.detect_test_command(root), ("npx vitest run", "vitest"))
                marker.unlink()
            (root / "jest.config.json").touch()
            self.assertEqual(config.detect_test_command(root), ("npx jest", "jest"))
            (root / "jest.config.json").unlink()
            package.write_text('{"devDependencies":{"jest":"*"}}', encoding="utf-8")
            self.assertEqual(config.detect_test_command(root), ("npx jest", "jest"))
            package.write_text('{"devDependencies":{"vitest":"*"}}', encoding="utf-8")
            for lock, command in (("yarn.lock", "yarn vitest run"), ("pnpm-lock.yaml", "pnpm exec vitest run")):
                (root / lock).touch()
                self.assertEqual(config.detect_test_command(root), (command, "vitest"))
            package.write_text('{"scripts":{"test":"custom"},"devDependencies":{"vitest":"*"}}', encoding="utf-8")
            self.assertEqual(config.detect_test_command(root), ("pnpm test", "pnpm"))
            (root / "bun.lockb").touch()
            self.assertEqual(config.detect_test_command(root), ("bun run test", "bun"))

    def test_unsafe_manifests_are_skipped(self):
        default = ("", "none")
        for name, signal in (("package.json", '{"scripts":{"test":"custom"}}'),
                             ("pyproject.toml", "[tool.pytest.ini_options]"),
                             ("setup.cfg", "[tool:pytest]"), ("Makefile", "test:")):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                marker = root / name
                marker.write_text(signal.ljust(65537), encoding="utf-8")
                self.assertEqual(config.detect_test_command(root), default)
                marker.unlink()
                if hasattr(os, "mkfifo"):
                    os.mkfifo(marker)
                    self.assertEqual(config.detect_test_command(root), default)
                    marker.unlink()
                other = root / "outside"
                other.write_text(signal, encoding="utf-8")
                try:
                    marker.symlink_to(other)
                except OSError:
                    if os.name != "nt":
                        raise
                self.assertEqual(config.detect_test_command(root), default)


class RuntimeTests(unittest.TestCase):
    def test_explicit_utf8_for_all_text_io(self):
        tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") in ("read_text", "write_text"):
                encoding = next((kw.value for kw in node.keywords if kw.arg == "encoding"), None)
                self.assertEqual(getattr(encoding, "value", None), "utf-8", f"line {node.lineno}")

    def test_same_tick_loose_ref_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            ref = repo / ".git/refs/heads/main"
            ref.parent.mkdir(parents=True)
            (repo / ".git/HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            ref.write_text("a" * 40, encoding="utf-8")
            with patch.object(_fingerprint, "_signature", return_value=(1, 2, 3, 4, 40)):
                before = _fingerprint.repo_fingerprint(repo, config.Config())
                ref.write_text("b" * 40, encoding="utf-8")
                after = _fingerprint.repo_fingerprint(repo, config.Config())
            self.assertIsNotNone(before)
            self.assertIsNotNone(after)
            self.assertNotEqual(before, after)

    def test_import_budgets(self):
        for statement, count in (("from agent_taskboard import cli; cli.build_parser()", 6),
                                 ("import agent_taskboard.mcp_server", 3),
                                 ("import agent_taskboard.top_tui", 13)):
            loaded, _ = _fresh(statement)
            self.assertNotIn("mcp_install", loaded)
            if count == 13:
                self.assertLessEqual(len(loaded), count, loaded)
            else:
                self.assertEqual(len(loaded), count, loaded)

    def test_completion(self):
        parser = cli.build_parser()
        for shell in ("bash", "zsh", "fish"):
            script = completion.generate_completion(shell, parser)
            if shell == "fish":
                section = "\n".join(s for s in script.splitlines() if "__atb_using_subcommand mcp'" in s)
                self.assertIn("-F -n '__atb_using_subcommand mcp' -l target", section)
            else:
                section = script.split("        mcp)\n", 1)[1].split("        mcp-config)", 1)[0]
                self.assertIn("compgen -f" if shell == "bash" else "_files", section)
            for flag in ("install", "uninstall", "apply", "scope", "target", "json"):
                self.assertIn(("-l " if shell == "fish" else "--") + flag, section)
            self.assertGreaterEqual(section.count(" ".join(CLIENTS)), 2)
            self.assertIn("project user", section)

    def test_opencode_dual_layout_uninstall_escapes_and_print_config_placeholder(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "opencode.json"
            dual = {
                "mcp": {
                    "agent-taskboard": {"type": "local", "command": ["atb", "mcp"]},
                    "servers": {
                        "agent-taskboard": {"type": "local", "command": ["atb", "mcp"]},
                    },
                }
            }
            target.write_text(json.dumps(dual), encoding="utf-8")
            # Installing while both exist gives concrete --target hint.
            out_err = io.StringIO()
            with redirect_stderr(out_err):
                rc = cli.main(["mcp", "--install", "opencode", "--target", str(target)])
            self.assertEqual(rc, 2)
            self.assertIn("--uninstall opencode-v1", out_err.getvalue())
            self.assertIn("--target", out_err.getvalue())
            # Uninstalling opencode-v1 succeeds (no deadlock!) and leaves v2 intact.
            out_ok = io.StringIO()
            with redirect_stdout(out_ok):
                rc2 = cli.main(["mcp", "--uninstall", "opencode-v1", "--target", str(target), "--apply"])
            self.assertEqual(rc2, 0, out_ok.getvalue())
            after = json.loads(target.read_text(encoding="utf-8"))
            self.assertNotIn("agent-taskboard", after["mcp"])
            self.assertIn("agent-taskboard", after["mcp"]["servers"])
            # --print-config & mcp-config still accept nonexistent placeholder --repo paths.
            missing_repo = str(Path(tmp) / "does-not-exist-yet")
            for argv in (
                ["mcp", "--print-config", "claude", "--repo", missing_repo],
                ["mcp-config", "--repo", missing_repo],
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    self.assertEqual(cli.main(argv), 0)
                self.assertIn("does-not-exist-yet", buf.getvalue())

    def test_ensure_gitignore_safe_create_update_and_symlink_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gitignore = cli._ensure_gitignore(root)
            self.assertEqual(gitignore, root / ".gitignore")
            text = gitignore.read_text(encoding="utf-8")
            self.assertIn(".taskboard/runs/", text)
            self.assertIn(".taskboard/notes/", text)
            self.assertIn(".taskboard/agent-runs/", text)
            if os.name == "posix":
                self.assertEqual(gitignore.stat().st_mode & 0o777, 0o644)

            # Updating an existing .gitignore preserves content and mode.
            gitignore.write_text("*.pyc\n", encoding="utf-8")
            if os.name == "posix":
                os.chmod(gitignore, 0o644)
            cli._ensure_gitignore(root)
            updated = gitignore.read_text(encoding="utf-8")
            self.assertTrue(updated.startswith("*.pyc\n"))
            self.assertIn(".taskboard/runs/", updated)
            if os.name == "posix":
                self.assertEqual(gitignore.stat().st_mode & 0o777, 0o644)

            # Concurrent modification between read and write is rejected (no silent clobber).
            gitignore.write_text("keep\n", encoding="utf-8")
            orig_write = mcp_install._write

            def race_write(target, original, expected, content, **kw):
                gitignore.write_text("keep\nconcurrent-edit\n", encoding="utf-8")
                return orig_write(target, original, expected, content, **kw)

            with patch.object(mcp_install, "_write", side_effect=race_write):
                with self.assertRaises(cli.AtbError):
                    cli._ensure_gitignore(root)
            self.assertEqual(gitignore.read_text(encoding="utf-8"), "keep\nconcurrent-edit\n")

            # Symlink .gitignore is refused.
            if os.name == "posix":
                outside = root / "outside.txt"
                outside.write_text("do-not-touch\n", encoding="utf-8")
                gitignore.unlink()
                gitignore.symlink_to(outside)
                with self.assertRaises(cli.AtbError):
                    cli._ensure_gitignore(root)
                self.assertEqual(outside.read_text(encoding="utf-8"), "do-not-touch\n")
