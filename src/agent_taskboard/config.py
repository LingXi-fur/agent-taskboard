"""Repository-level configuration for agent-taskboard.

Locates the repository root with ``git rev-parse --show-toplevel`` and reads
``.taskboard/config.toml``, filling in defaults for missing keys and
preserving unknown keys without complaining.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import gitops
from .errors import ConfigError

# Shared by the lightweight argument parser and the lazily imported stdio server.
MCP_CLIENTS = ("claude", "cursor", "codex", "antigravity", "opencode")
MCP_CONFIG_CHOICES = (*MCP_CLIENTS, "opencode-v1", "all")
INSTALLABLE_CLIENTS = (*MCP_CLIENTS, "opencode-v1", "generic")


def canonical_mcp_client(client: str) -> str:
    return "claude" if client == "claude-code" else client


#: Default values for the known configuration keys (DESIGN.md section 3).
DEFAULTS: dict[str, Any] = {
    "target": "main",
    "worktree_root": "../{repo}-tasks",
    "branch_pattern": "{agent}/{slug}",
    "test": "python3 -m unittest discover -s tests",
    "id_prefix": "T",
    "test_timeout": 1800,
    "merge_message": "Merge {branch} ({id}: {title})",
    "isolate_home": False,
    "require_ready_for_done": True,
    "stale_hours": 3,
    "lang": "",
    "sessions": True,
}

#: The known keys and the type each one must have.
TYPES: dict[str, type] = {
    "target": str,
    "worktree_root": str,
    "branch_pattern": str,
    "test": str,
    "id_prefix": str,
    "test_timeout": int,
    "merge_message": str,
    "isolate_home": bool,
    "require_ready_for_done": bool,
    "stale_hours": int,
    "lang": str,
    "sessions": bool,
}

#: Text written by ``atb init`` when no config exists yet.
DEFAULT_CONFIG_TOML = """\
target = "main"
worktree_root = "../{repo}-tasks"
branch_pattern = "{agent}/{slug}"
test = "python3 -m unittest discover -s tests"
id_prefix = "T"
test_timeout = 1800
merge_message = "Merge {branch} ({id}: {title})"
isolate_home = false
require_ready_for_done = true
stale_hours = 3
"""

AGENT_RULES_START = "<!-- atb:agent-rules:start -->"
AGENT_RULES_END = "<!-- atb:agent-rules:end -->"

AGENT_RULES_BODY = """\
## Agent Taskboard (`atb`) Workflow Rules

This repository coordinates parallel AI coding tasks with [`agent-taskboard`](https://github.com/LingXi-fur/agent-taskboard) (`atb`).

1. **Work in your assigned worktree only**: use the absolute path and branch from `atb prompt <ID>`. Never edit in the main checkout unless instructed.
2. **Respect file scope (`allow` / `deny`)**: before committing, verify your diff stays inside the task sheet's `allow` patterns and never touches `deny` paths (`atb check <ID>`).
3. **Run tests before reporting ready**: execute `atb check <ID> --test` inside the task worktree so test evidence is recorded under `.taskboard/runs/`.
4. **Post short milestone notes**: record progress or blockers with `atb note <ID> "<status>"`.
5. **Never push or merge**: leave merging to the coordinator (`atb review` / `atb done --merge`).
"""


def render_config_toml(
    *,
    target: str = DEFAULTS["target"],
    test: str = DEFAULTS["test"],
    sessions: bool = DEFAULTS["sessions"],
    lang: str | None = None,
) -> str:
    """Render a starter ``.taskboard/config.toml`` with properly quoted values."""
    return (
        f'target = {json.dumps(target, ensure_ascii=False)}\n'
        'worktree_root = "../{repo}-tasks"\n'
        'branch_pattern = "{agent}/{slug}"\n'
        f'test = {json.dumps(test, ensure_ascii=False)}\n'
        'id_prefix = "T"\n'
        'test_timeout = 1800\n'
        'merge_message = "Merge {branch} ({id}: {title})"\n'
        'isolate_home = false\n'
        'require_ready_for_done = true\n'
        'stale_hours = 3\n'
        + ('sessions = false\n' if sessions is False else '')
        + (f'lang = {json.dumps(lang)}\n' if lang else '')
    )


@gitops.per_worktree()
def detect_target_branch(repo_root: str | os.PathLike) -> str:
    """Detect the repository's default/current branch, falling back to ``main``."""
    root = Path(repo_root)
    try:
        result = gitops._run(["symbolic-ref", "-q", "HEAD"], cwd=root, check=False)
        if not result.returncode and result.stdout.startswith("refs/heads/"):
            return result.stdout.strip().removeprefix("refs/heads/")
        remote = remote_default(root)
    except OSError:
        return DEFAULTS["target"]
    branches = gitops.local_branch_names(root) or set()
    conventional = next((b for b in ("main", "master", "trunk", "develop") if b in branches), None)
    if remote and remote[1] in branches:
        return remote[1]
    if conventional:
        return conventional
    if len(branches) == 1:
        return next(iter(branches))
    if remote:
        return remote[1]
    return DEFAULTS["target"]


@gitops.per_worktree()
def remote_default(repo_root: Path) -> tuple[str, str] | None:
    """Use local symbolic remote HEADs only. Prefer origin, skip ambiguous remotes."""
    refs = gitops._run(
        ["for-each-ref", "--format=%(refname:strip=2)%09%(symref:strip=2)", "refs/remotes/*/HEAD"],
        cwd=repo_root, check=False,
    )
    defaults = {}
    for row in refs.stdout.splitlines():
        ref, _, dest = row.partition("\t")
        remote = ref.removesuffix("/HEAD")
        if dest.startswith(remote + "/"):
            defaults[ref] = dest[len(remote) + 1:]
    if "origin/HEAD" in defaults:
        return "origin/HEAD", defaults["origin/HEAD"]
    if len(set(defaults.values())) == 1:
        return next(iter(defaults.items()))
    return None


def _uses_pytest(text: str) -> bool:
    try:
        data = tomllib.loads(text)
    except (ValueError, RecursionError):
        return False

    def table(value: Any) -> dict:
        return value if isinstance(value, dict) else {}

    tool = table(data.get("tool"))
    if isinstance(tool.get("pytest"), dict):
        return True
    project = table(data.get("project"))
    for dependencies in (
        project.get("dependencies"),
        *table(project.get("optional-dependencies")).values(),
        *table(data.get("dependency-groups")).values(),
    ):
        if isinstance(dependencies, list) and any(
            isinstance(dep, str) and re.match(r"^\s*pytest\s*(?:$|[\[(@;!<>=~])", dep, re.I)
            for dep in dependencies
        ):
            return True
    poetry = table(tool.get("poetry"))
    for group in (poetry, *table(poetry.get("group")).values()):
        dependencies = table(table(group).get("dependencies"))
        if any(key.lower() == "pytest" and isinstance(spec, (str, dict)) for key, spec in dependencies.items()):
            return True
    return False


def _go_work_patterns(root: Path, text: str) -> list[str]:
    """Collect literal, repository-local use paths from a bounded go.work."""
    patterns: dict[str, None] = {}
    block = False
    for line in text.splitlines():
        line = line.partition("//")[0].strip()
        if not line:
            continue
        if block:
            if line == ")":
                block = False
                continue
        else:
            directive = line.split(None, 1)
            if len(directive) != 2 or directive[0] != "use":
                continue
            line = directive[1]
            if line == "(":
                block = True
                continue
        if line.startswith(('"', "`")) and line.endswith(line[0]):
            line = line[1:-1]
        elif " " in line:
            continue
        name = line.removeprefix("./").rstrip("/")
        if len(name) > 4096 or not re.fullmatch(r"[\w .@+-]+(?:/[\w .@+-]+)*", name):
            continue
        member = root
        for part in name.split("/"):
            member /= part
            if part in (".", "..") or part != part.strip():
                break
            try:
                info = member.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                break
            if (not stat.S_ISDIR(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                break
        else:
            pattern = f"./{name}/..."
            patterns[f'"{pattern}"' if " " in name else pattern] = None
    return list(patterns)


def detect_test_command(repo_root: str | os.PathLike) -> tuple[str, str]:
    """Return an empty command when no supported test setup is evident."""
    root = Path(repo_root)

    from ._fingerprint import read_regular_file

    def marker(name: str) -> bool:
        try:
            return stat.S_ISREG((root / name).lstat().st_mode)
        except OSError:
            return False

    def manifest(name: str) -> str:
        try:
            return read_regular_file(root, name, max_bytes=64 * 1024).decode("utf-8")
        except (OSError, ValueError):
            return ""

    def directory(name: str) -> bool:
        path = root / name
        return not path.is_symlink() and path.is_dir()

    def json_manifest(name: str) -> dict:
        try:
            data = json.loads(manifest(name))
        except (ValueError, RecursionError):
            return {}
        return data if isinstance(data, dict) else {}

    def table(data: dict, key: str) -> dict:
        value = data.get(key)
        return value if isinstance(value, dict) else {}

    if marker("Cargo.toml"):
        return ("cargo test", "rust")
    if marker("go.mod"):
        return ("go test ./...", "go")
    if marker("go.work"):
        patterns = _go_work_patterns(root, manifest("go.work"))
        return ("go test " + " ".join(patterns or ["./..."]), "go")
    if marker("deno.json") or marker("deno.jsonc"):
        return ("deno test", "deno")

    if marker("package.json"):
        data = json_manifest("package.json")
        manager = str(data.get("packageManager", "")).partition("@")[0]
        if manager not in ("npm", "pnpm", "yarn", "bun"):
            manager = next((name for lock, name in (
                ("bun.lock", "bun"), ("bun.lockb", "bun"),
                ("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"),
            ) if marker(lock)), "npm")
        test = table(data, "scripts").get("test")
        if isinstance(test, str) and test.strip() and "no test specified" not in test.lower():
            if manager == "bun":
                return ("bun run test", "bun")
            return (f"{manager} test", "node" if manager == "npm" else manager)
        if manager == "bun":
            return ("bun test", "bun")

        deps = table(data, "devDependencies") | table(data, "dependencies")
        runner = {"pnpm": "pnpm exec", "yarn": "yarn"}.get(manager, "npx")
        extensions = ("ts", "js", "mts", "mjs", "cts", "cjs")
        if "vitest" in deps or any(marker(f"vitest.config.{ext}") for ext in extensions):
            return (f"{runner} vitest run", "vitest")
        if "jest" in deps or any(marker(f"jest.config.{ext}") for ext in (*extensions, "json")):
            return (f"{runner} jest", "jest")

    try:
        with os.scandir(root) as files:
            names = [f.name for f in files if f.name.endswith((".sln", ".csproj", ".txt"))
                     and f.is_file(follow_symlinks=False)]
    except OSError:
        names = []
    requirements = [name for name in names if name.startswith("requirements") and name.endswith(".txt")]
    project = manifest("pyproject.toml")
    if (marker("pytest.ini") or marker("conftest.py") or _uses_pytest(project)
            or "[tool:pytest]" in manifest("setup.cfg")
            or any(re.search(r"(?im)^\s*pytest(?:\s|$|[\[<>=!~;])", manifest(name))
                   for name in requirements)):
        if marker("uv.lock"):
            return ("uv run pytest", "python-uv-pytest")
        if marker("poetry.lock"):
            return ("poetry run pytest", "python-poetry-pytest")
        return ("pytest", "python-pytest")
    if marker("tox.ini"):
        return ("tox", "python-tox")

    windows = os.name == "nt"

    def wrapper(name: str) -> bool:
        return marker(name) and (windows or os.access(root / name, os.X_OK))

    if wrapper("gradlew.bat" if windows else "gradlew"):
        return ("gradlew.bat test" if windows else "./gradlew test", "gradle")
    if marker("build.gradle") or marker("build.gradle.kts") or (not windows and marker("gradlew")):
        return ("gradle test", "gradle")
    if wrapper("mvnw.cmd" if windows else "mvnw"):
        return ("mvnw.cmd test" if windows else "./mvnw test", "maven")
    if marker("pom.xml") or (not windows and marker("mvnw")):
        return ("mvn test", "maven")
    if any(name.endswith((".sln", ".csproj")) for name in names):
        return ("dotnet test", "dotnet")
    if marker("Package.swift"):
        return ("swift test", "swift")
    if marker("build.zig"):
        return ("zig build test", "zig")
    if marker("CMakeLists.txt"):
        return ("ctest --output-on-failure", "cmake")
    if marker("Gemfile"):
        if directory("spec"):
            return ("bundle exec rspec", "ruby-rspec")
        if directory("test"):
            return ("bundle exec rake test", "ruby-rake")
    if marker("mix.exs"):
        return ("mix test", "elixir")
    composer = json_manifest("composer.json")
    script = table(composer, "scripts").get("test")
    if (isinstance(script, str) and script.strip()) or (isinstance(script, list) and script):
        return ("composer test", "php-composer")
    if ("pestphp/pest" in table(composer, "require-dev") or "pestphp/pest" in table(composer, "require")
            or (directory("tests") and marker("tests/Pest.php"))
            or (directory("vendor") and directory("vendor/bin") and marker("vendor/bin/pest"))):
        return ("./vendor/bin/pest", "php-pest")
    if marker("phpunit.xml") or marker("phpunit.xml.dist"):
        return ("./vendor/bin/phpunit", "php-phpunit")
    make_test = re.search(r"(?m)^test[ \t]*:", manifest("Makefile"))
    if directory("tests"):
        if marker("uv.lock"):
            return ("uv run python -m unittest discover -s tests", "python-uv-unittest")
        if marker("poetry.lock"):
            return ("poetry run python -m unittest discover -s tests", "python-poetry-unittest")
        if (not make_test and (requirements or marker("pyproject.toml") or marker("setup.py"))) or _has_plain_py_under(root / "tests"):
            return (DEFAULTS["test"], "python-unittest")
    if make_test:
        return ("make test", "make")
    # Source-only Python layouts can use discovery from the project root.
    if directory("src") and any(
        not path.is_symlink() and path.is_file() for path in (root / "src").glob("*.py")
    ):
        return ("python3 -m unittest discover", "python-unittest")
    return ("", "none")


def _has_plain_py_under(root: Path) -> bool:
    """Return True if ``root`` contains a non-linked ``.py`` file without following dir links/junctions."""
    from . import storage

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        kept: list[str] = []
        for name in dirnames:
            if name.startswith(".") or name in ("__pycache__", "node_modules", ".venv", "venv"):
                continue
            try:
                if not storage._is_linked(current / name):
                    kept.append(name)
            except OSError:
                continue
        dirnames[:] = kept
        for fname in filenames:
            if fname.endswith(".py"):
                cand = current / fname
                try:
                    if not storage._is_linked(cand) and cand.is_file():
                        return True
                except OSError:
                    continue
    return False


def format_merge_message(template: str, *, branch: str, task_id: str, title: str) -> str:
    """Safely render ``config.merge_message`` allowing only ``{branch}``, ``{id}``, ``{title}``."""
    from string import Formatter

    if not isinstance(template, str) or not template.strip() or "\x00" in template:
        raise ConfigError("merge_message must be a non-empty string without NUL bytes")
    try:
        fields = list(Formatter().parse(template))
    except ValueError as exc:
        raise ConfigError(f"invalid merge_message template: {exc}") from exc
    for _literal, field_name, format_spec, conversion in fields:
        if field_name is None:
            continue
        if field_name not in ("branch", "id", "title") or format_spec or conversion:
            raise ConfigError(
                f"invalid placeholder in merge_message: only {{branch}}, {{id}}, {{title}} are supported"
            )
    try:
        rendered = template.format(branch=branch, id=task_id, title=title)
    except (KeyError, ValueError, IndexError, AttributeError) as exc:
        raise ConfigError(f"invalid merge_message template: {exc}") from exc
    if not rendered.strip() or "\x00" in rendered:
        raise ConfigError("rendered merge_message must be non-empty and contain no NUL bytes")
    return rendered


def write_agent_rules(repo_root: Path, filename: str = "AGENTS.md") -> tuple[Path, str]:
    """Create or idempotently update an agent rules snippet inside ``repo_root``.

    Returns ``(resolved_path, action)`` where ``action`` is ``created``,
    ``updated``, or ``appended``. Rejects paths that escape ``repo_root`` or
    traverse/overwrite symlinks, junctions, or non-regular files.
    """
    from . import storage

    raw = (filename or "AGENTS.md").strip()
    if not raw or "\x00" in raw:
        raise ConfigError("agent rules path must not be empty")
    try:
        root_resolved = storage._native_path(repo_root.resolve())
        root_native = storage._native_path(repo_root.absolute())
        raw_path = Path(raw)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigError(f"invalid agent rules path {filename!r}: {exc}") from exc
    if (raw_path.drive or raw_path.anchor) and not raw_path.is_absolute():
        raise ConfigError(f"agent rules path must stay inside repository: {filename!r}")

    if raw_path.is_absolute():
        norm_abs = storage._native_path(raw_path)
        rel_parts: tuple[str, ...] | None = None
        for anchor in (root_resolved, root_native):
            try:
                rel_parts = norm_abs.relative_to(anchor).parts
                break
            except ValueError:
                continue
        if rel_parts is None:
            raise ConfigError(f"agent rules path must stay inside repository: {filename!r}")
    else:
        rel_parts = raw_path.parts

    # Walk lexical path components strictly inside root_resolved, rejecting any symlink/reparse
    # component (including those traversed before a '..' or via an absolute path).
    stack: list[str] = []
    for part in rel_parts:
        if not part or part == ".":
            continue
        if part == "..":
            if not stack:
                raise ConfigError(f"agent rules path must stay inside repository: {filename!r}")
            cur = root_resolved.joinpath(*stack)
            try:
                if storage._is_linked(cur):
                    raise ConfigError(f"refusing to write agent rules through symlink: {filename!r}")
            except OSError as exc:
                raise ConfigError(f"cannot inspect agent rules path {filename!r}: {exc}") from exc
            stack.pop()
            continue
        stack.append(part)
        cur = root_resolved.joinpath(*stack)
        try:
            if storage._is_linked(cur):
                raise ConfigError(f"refusing to write agent rules through symlink: {filename!r}")
        except OSError as exc:
            raise ConfigError(f"cannot inspect agent rules path {filename!r}: {exc}") from exc

    if not stack:
        raise ConfigError(f"agent rules path is a directory: {filename!r}")
    lexical_target = root_resolved.joinpath(*stack)
    try:
        resolved_target = lexical_target.resolve()
        resolved_target.relative_to(root_resolved)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigError(f"agent rules path must stay inside repository: {filename!r}") from exc
    if resolved_target == root_resolved or lexical_target.is_dir():
        raise ConfigError(f"agent rules path is a directory: {filename!r}")

    block = f"{AGENT_RULES_START}\n{AGENT_RULES_BODY.rstrip()}\n{AGENT_RULES_END}\n"
    if not os.path.lexists(lexical_target):
        try:
            storage.atomic_write_text(lexical_target, block)
        except OSError as exc:
            raise ConfigError(f"cannot write agent rules {filename!r}: {exc}") from exc
        return lexical_target, "created"

    try:
        existing = storage._read_regular_bytes(lexical_target).decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read agent rules {filename!r}: {exc}") from exc
    pattern = re.compile(
        re.escape(AGENT_RULES_START) + r".*?" + re.escape(AGENT_RULES_END) + r"\n?",
        flags=re.DOTALL,
    )
    if pattern.search(existing):
        updated = pattern.sub(block, existing, count=1)
        try:
            storage.atomic_write_text(lexical_target, updated)
        except OSError as exc:
            raise ConfigError(f"cannot write agent rules {filename!r}: {exc}") from exc
        return lexical_target, "updated"

    sep = "" if not existing else ("\n" if existing.endswith("\n\n") else ("\n" if existing.endswith("\n") else "\n\n"))
    try:
        storage.atomic_write_text(lexical_target, existing + sep + block)
    except OSError as exc:
        raise ConfigError(f"cannot write agent rules {filename!r}: {exc}") from exc
    return lexical_target, "appended"


@gitops.per_worktree()
def find_repo_root(start: str | os.PathLike | None = None) -> Path:
    """Return the absolute path of the enclosing repository's root.

    Uses ``git rev-parse --show-toplevel``, so inside a linked worktree it
    returns that worktree's own root, not the main worktree's.
    """
    if start is None:
        start = os.getcwd()
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(start),
            env=gitops.git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except FileNotFoundError as exc:  # git is not on PATH
        raise ConfigError("git executable not found on PATH") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise ConfigError(f"could not locate repository root: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip()
        if "not a git repository" in detail.lower():
            raise ConfigError("not inside a git repository")
        raise ConfigError(
            f"could not locate repository root: {detail or 'unknown error'}"
        )
    # Preserve directory names with trailing spaces. Stripping them can
    # redirect a scan or MCP server to a different, adjacent checkout.
    return Path(proc.stdout.removesuffix("\n")).resolve()


def _git_path_record(path: Path) -> str:
    """Read one bounded path record without following metadata file symlinks."""
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        return ""
    with path.open("rb") as handle:
        raw = handle.read(4097)
    if len(raw) > 4096 or b"\0" in raw:
        return ""
    # A POSIX path can itself contain newlines, including in a backlink.
    line = raw[:-2] if raw.endswith(b"\r\n") else raw.removesuffix(b"\n")
    return line.decode("utf-8")


def _git_ref_record(path: Path) -> str:
    """Unlike a path, a loose ref must occupy exactly one line."""
    record = _git_path_record(path)
    return "" if "\n" in record or "\r" in record else record


_GIT_HEAD_OID_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_BAD_REF_CHARS = frozenset("~^:?*[\\")


def _valid_git_ref_name(ref: str) -> bool:
    """Validate symbolic HEAD ref syntax per git-check-ref-format(1)."""
    if not ref.startswith("refs/") or ref.endswith(("/", ".")) or ".." in ref or "@{" in ref:
        return False
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F or ch in _BAD_REF_CHARS for ch in ref):
        return False
    parts = ref.split("/")
    if len(parts) < 2:
        return False
    for part in parts:
        if not part or part.startswith(".") or part.endswith(".lock"):
            return False
    return True


def _valid_head_file(path: Path) -> bool:
    try:
        head = _git_ref_record(path)
    except (OSError, ValueError):
        return False
    if not head:
        return False
    if head == "ref: refs/heads/.invalid":
        # Reftable keeps the actual symbolic ref in its per-checkout table.
        table = path.parent / "reftable"
        return table.is_dir() and not table.is_symlink()
    if head.startswith("ref: "):
        return _valid_git_ref_name(head[5:].lstrip(" \t"))
    return bool(_GIT_HEAD_OID_RE.fullmatch(head))


def _checkout_info(directory: Path) -> tuple[str, Path | None, Path | None]:
    """Return the checkout kind, validated common directory and per-checkout Git directory."""
    marker = directory / ".git"
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return "unversioned", None, None
    except OSError:
        return "invalid", None, None

    def git_dir(path: Path) -> bool:
        return (
            _valid_head_file(path / "HEAD")
            and (path / "objects").is_dir() and not (path / "objects").is_symlink()
            and (path / "refs").is_dir() and not (path / "refs").is_symlink()
        )

    try:
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return "invalid", None, None
        if stat.S_ISDIR(info.st_mode):
            admin = marker.resolve(strict=True)
            return ("main", admin, admin) if git_dir(admin) else ("invalid", None, None)
        pointer = _git_path_record(marker)
        if not pointer.startswith("gitdir: ") or not pointer[8:].strip():
            return "invalid", None, None
        target = directory / pointer[8:]
        if target.is_symlink():
            return "invalid", None, None
        admin = target.resolve(strict=True)
        if not admin.is_dir() or not _valid_head_file(admin / "HEAD"):
            return "invalid", None, None
        try:
            record = _git_path_record(admin / "commondir")
        except FileNotFoundError:
            return ("separate", admin, admin) if git_dir(admin) else ("invalid", None, None)
        backlink = _git_path_record(admin / "gitdir")
        if not record.strip() or not backlink.strip():
            return "invalid", None, None
        if (admin / backlink).resolve(strict=True) != marker.resolve(strict=True):
            return "invalid", None, None
        common = (admin / record).resolve(strict=True)
        return ("linked", common, admin) if git_dir(common) else ("invalid", None, None)
    except (OSError, ValueError, RuntimeError):
        return "invalid", None, None


def checkout_kind(directory: Path) -> str:
    """Classify checkout metadata without letting Git discover a parent repo."""
    return _checkout_info(directory)[0]


def linked_coordinator_root(directory: Path) -> Path | None:
    """Return the main checkout root for a validated linked worktree with zero Git calls."""
    kind, common, _ = _checkout_info(directory)
    if kind != "linked" or common is None or common.name != ".git":
        return None
    candidate = common.parent
    dot_git = candidate / ".git"
    try:
        if dot_git.is_dir() and not dot_git.is_symlink() and dot_git.resolve(strict=True) == common:
            return candidate
    except OSError:
        return None
    return None


@gitops.per_worktree()
def find_board_root(start: str | os.PathLike | None = None) -> Path:
    """Prefer the coordinator even if a linked checkout inherited its config."""
    return find_board_and_worktrees(start)[0]


@gitops.per_worktree()
def find_board_and_worktrees(
    start: str | os.PathLike | None = None,
) -> tuple[Path, list[dict[str, str]]]:
    """Share the registry used to locate the board with read-only callers."""
    repo_root = find_repo_root(start)
    kind = checkout_kind(repo_root)
    if kind == "invalid":
        raise ConfigError("invalid Git checkout metadata")
    entries = []
    try:
        entries = gitops.worktree_list(cwd=repo_root)
        main_root = gitops.coordinator_root(entries)
    except gitops.GitError:
        if (repo_root / ".git").is_file():
            raise
        main_root = None
    if kind == "linked" and not any(
        not entry.get("prunable") and not entry.get("bare") and Path(entry["path"]).resolve() == repo_root
        for entry in entries
    ):
        raise ConfigError("unregistered Git worktree")
    if kind == "separate":
        return repo_root, entries
    if (main_root is not None and main_root != repo_root
            and read_board_config(main_root) is not None):
        return main_root, entries
    if read_board_config(repo_root) is not None:
        return repo_root, entries
    return main_root or repo_root, entries


@dataclass
class Config:
    """Loaded repository configuration.

    Known keys are exposed as attributes; unknown keys are kept in
    :attr:`extra` so they survive a round trip.
    """

    target: str = DEFAULTS["target"]
    worktree_root: str = DEFAULTS["worktree_root"]
    branch_pattern: str = DEFAULTS["branch_pattern"]
    test: str = DEFAULTS["test"]
    id_prefix: str = DEFAULTS["id_prefix"]
    test_timeout: int = DEFAULTS["test_timeout"]
    merge_message: str = DEFAULTS["merge_message"]
    isolate_home: bool = DEFAULTS["isolate_home"]
    require_ready_for_done: bool = DEFAULTS["require_ready_for_done"]
    stale_hours: int = DEFAULTS["stale_hours"]
    extra: dict[str, Any] = field(default_factory=dict)
    repo_root: Path = field(default_factory=Path)
    config_path: Path = field(default_factory=Path)
    lang: str = ""
    sessions: bool = DEFAULTS["sessions"]

    def __post_init__(self) -> None:
        if self.lang not in ("", "en", "zh"):
            raise ConfigError("config key 'lang' must be 'en', 'zh' or empty")


def sessions_enabled(cfg: Config | None = None) -> bool:
    """The environment can opt out even without a loaded board."""
    disabled = os.environ.get("ATB_NO_SESSIONS", "").strip().lower()
    return disabled not in {"1", "true", "yes", "on"} and (cfg is None or cfg.sessions)


def normalize_lang(value: str) -> str:
    """Reduce locale-style language tags to a supported language code."""
    match = re.fullmatch(
        r"(en|zh)(?:[-_][a-z]{4})?(?:[-_](?:[a-z]{2}|[0-9]{3}))?(?:\.utf-?8)?",
        value.strip(), re.ASCII | re.IGNORECASE,
    )
    return match[1].lower() if match else ""


def resolve_lang(
    explicit: str | None = None, cfg: Config | None = None, *, default: str = "zh"
) -> str:
    """Prefer explicit choices. An explicitly empty ATB_LANG keeps legacy defaults."""
    for value in (explicit, os.environ.get("ATB_LANG"), cfg.lang if cfg else None):
        if value and (code := normalize_lang(value)):
            return code
    if default != "en" and "ATB_LANG" not in os.environ:
        locale = os.getenv("LC_ALL") or os.getenv("LC_MESSAGES") or os.getenv("LANG", "")
        if normalize_lang(locale) == "en":
            return "en"
    return default


#: Allowed keys under [budgets.<agent>]; both are optional, token-only.
BUDGET_KEYS = ("tokens_per_day", "tokens_per_week")


@dataclass
class Budget:
    """Optional per-agent token budgets (no money)."""

    tokens_per_day: int | None = None
    tokens_per_week: int | None = None


def parse_budgets(raw: Any) -> tuple[dict[str, Budget], list[str]]:
    """Validate ``[budgets.<agent>]`` tables.

    Returns ``(budgets, errors)``. Invalid entries are reported by errors and
    skipped — a typo in the config must not make every atb command fail; only
    ``atb doctor`` surfaces it. Agents without a valid budget are omitted.
    """
    budgets: dict[str, Budget] = {}
    errors: list[str] = []
    if raw is None:
        return budgets, errors
    if not isinstance(raw, dict):
        return {}, ["[budgets] must be a table of agent tables"]
    for agent, table in raw.items():
        if not isinstance(table, dict):
            errors.append(f"budgets.{agent} must be a table")
            continue
        budget = Budget()
        valid = True
        for key, value in table.items():
            if key not in BUDGET_KEYS:
                errors.append(
                    f"budgets.{agent}.{key} is not a known key "
                    f"(use {' / '.join(BUDGET_KEYS)})"
                )
                valid = False
                continue
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or value <= 0
            ):
                errors.append(
                    f"budgets.{agent}.{key} must be a positive integer, "
                    f"got {value!r}"
                )
                valid = False
                continue
            setattr(budget, key, value)
        if valid and (budget.tokens_per_day or budget.tokens_per_week):
            budgets[str(agent)] = budget
    return budgets, errors


def configured_budgets(config: Config) -> tuple[dict[str, Budget], list[str]]:
    """Parse the budgets stored in the config's preserved unknown keys."""
    return parse_budgets(config.extra.get("budgets"))


#: Allowed keys under ``[templates.<name>]``; all are optional.
TEMPLATE_KEYS = ("agent", "allow", "deny", "test", "body")
_TEMPLATE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")


@dataclass(frozen=True)
class TaskTemplate:
    """Optional named task template under ``[templates.<name>]``."""

    name: str
    agent: str = ""
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    test: str = ""
    body: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize this template as a plain JSON-friendly dict."""
        return {
            "name": self.name,
            "agent": self.agent,
            "allow": list(self.allow),
            "deny": list(self.deny),
            "test": self.test,
            "body": self.body,
        }


def parse_templates(raw: Any) -> tuple[dict[str, TaskTemplate], list[str]]:
    """Validate ``[templates.<name>]`` tables.

    Returns ``(templates, errors)``. Invalid entries are reported in ``errors``
    and skipped so a config typo never breaks ``load_config()`` or unrelated
    commands; ``atb doctor`` and template lookups can surface them cleanly.
    """
    templates: dict[str, TaskTemplate] = {}
    errors: list[str] = []
    if raw is None:
        return templates, errors
    if not isinstance(raw, dict):
        return {}, ["[templates] must be a table of template tables"]

    for raw_name, table in raw.items():
        if not isinstance(raw_name, str) or not _TEMPLATE_NAME_RE.fullmatch(raw_name):
            errors.append(
                f"templates.{raw_name!r} has an invalid name "
                "(must match ^[a-zA-Z0-9][a-zA-Z0-9_-]*$)"
            )
            continue
        if not isinstance(table, dict):
            errors.append(f"templates.{raw_name} must be a table")
            continue

        agent = ""
        allow: tuple[str, ...] = ()
        deny: tuple[str, ...] = ()
        test = ""
        body = ""
        valid = True

        for key, value in table.items():
            if key not in TEMPLATE_KEYS:
                errors.append(
                    f"templates.{raw_name}.{key} is not a known key "
                    f"(use {' / '.join(TEMPLATE_KEYS)})"
                )
                valid = False
                continue
            if key in ("agent", "test", "body"):
                if not isinstance(value, str):
                    errors.append(
                        f"templates.{raw_name}.{key} must be a string, "
                        f"got {type(value).__name__}"
                    )
                    valid = False
                    continue
                if key == "agent":
                    agent = value.strip()
                elif key == "test":
                    test = value.strip()
                else:
                    body = value
            else:
                if not isinstance(value, list):
                    errors.append(
                        f"templates.{raw_name}.{key} must be a list of "
                        f"non-empty strings, got {type(value).__name__}"
                    )
                    valid = False
                    continue
                cleaned: list[str] = []
                list_ok = True
                for item in value:
                    if not isinstance(item, str) or not item.strip():
                        errors.append(
                            f"templates.{raw_name}.{key} items must be "
                            f"non-empty strings, got {item!r}"
                        )
                        valid = False
                        list_ok = False
                        continue
                    cleaned.append(item.strip())
                if list_ok:
                    if key == "allow":
                        allow = tuple(cleaned)
                    else:
                        deny = tuple(cleaned)

        if valid:
            templates[raw_name] = TaskTemplate(
                name=raw_name,
                agent=agent,
                allow=allow,
                deny=deny,
                test=test,
                body=body,
            )

    return templates, errors


def configured_templates(cfg: Config) -> tuple[dict[str, TaskTemplate], list[str]]:
    """Parse the named task templates stored in the config's preserved unknown keys."""
    return parse_templates(cfg.extra.get("templates"))


def read_board_config(repo_root: Path, *, directory_ctx=None) -> bytes | None:
    """Only a missing board or config may trigger uninitialized defaults."""
    from ._fingerprint import board_directory

    directory_ctx = directory_ctx or board_directory
    try:
        with directory_ctx(repo_root) as repo:
            with directory_ctx(repo.path / ".taskboard", repo) as board:
                return board.read_regular("config.toml", 256 * 1024)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ConfigError(f"expected a regular .taskboard/config.toml of at most 256 KiB: {exc}") from exc


def load_config(repo_root: str | os.PathLike) -> Config:
    """Read the board configuration with defaults filled in."""
    root = Path(repo_root)
    return parse_config(root, read_board_config(root) or b"")


def parse_config(repo_root: Path, raw: bytes) -> Config:
    """Parse an already-read config without reopening its path."""
    config_path = repo_root / ".taskboard" / "config.toml"
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ConfigError(f"invalid config file {config_path}: {exc}") from exc

    if "test_command" in data:
        if "test" in data and data["test"] != data["test_command"]:
            raise ConfigError("conflicting values for 'test' and 'test_command'")
        data["test"] = data.pop("test_command")
    merged: dict[str, Any] = dict(DEFAULTS)
    extra: dict[str, Any] = {}
    for key, value in data.items():
        if key in TYPES:
            expected = TYPES[key]
            if (expected is int and isinstance(value, bool)) or not isinstance(value, expected):
                raise ConfigError(
                    f"config key {key!r} must be a {expected.__name__}, "
                    f"got {type(value).__name__}"
                )
            merged[key] = value
        else:
            extra[key] = value  # unknown keys are preserved, not rejected

    if merged["test_timeout"] <= 0:
        raise ConfigError("config key 'test_timeout' must be > 0")
    if merged["stale_hours"] < 0:
        raise ConfigError("config key 'stale_hours' must be >= 0")

    return Config(
        target=merged["target"],
        worktree_root=merged["worktree_root"],
        branch_pattern=merged["branch_pattern"],
        test=merged["test"],
        id_prefix=merged["id_prefix"],
        test_timeout=merged["test_timeout"],
        merge_message=merged["merge_message"],
        isolate_home=merged["isolate_home"],
        require_ready_for_done=merged["require_ready_for_done"],
        stale_hours=merged["stale_hours"],
        lang=merged["lang"],
        sessions=merged["sessions"],
        extra=extra,
        repo_root=repo_root,
        config_path=config_path,
    )


def resolve_worktree_root(
    config: Config, repo_root: str | os.PathLike | None = None
) -> Path:
    """Resolve ``config.worktree_root`` to an absolute path.

    ``{repo}`` is replaced with the repository directory name; relative paths
    are interpreted against the repository root.
    """
    root = Path(repo_root) if repo_root is not None else config.repo_root
    raw = config.worktree_root.replace("{repo}", root.name)
    path = Path(raw)
    if not path.is_absolute():
        path = root / path
    return path.resolve()


def _parse_git_version(output: str) -> tuple[int, int] | None:
    """Extract a ``(major, minor)`` version tuple from ``git --version``."""
    match = re.search(r"(\d+)\.(\d+)", output)
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)))


def git_version() -> tuple[int, int] | None:
    """Return the installed git ``(major, minor)`` version, or ``None``."""
    try:
        proc = subprocess.run(
            ["git", "--version"],
            env=gitops.git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return _parse_git_version(proc.stdout)
