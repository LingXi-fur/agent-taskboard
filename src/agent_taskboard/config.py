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
INSTALLABLE_CLIENTS = (*MCP_CLIENTS, "opencode-v1")
MCP_CONFIG_CHOICES = (*INSTALLABLE_CLIENTS, "all")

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
    )


def detect_target_branch(repo_root: str | os.PathLike) -> str:
    """Detect the repository's default/current branch, falling back to ``main``."""
    root = Path(repo_root)
    try:
        proc = subprocess.run(
            ["git", "symbolic-ref", "--short", "HEAD"],
            cwd=str(root),
            env=gitops.git_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode == 0:
            name = proc.stdout.strip()
            if name:
                return name
    except OSError:
        pass
    for candidate in ("main", "master"):
        if gitops.branch_exists(candidate, cwd=root):
            return candidate
    return DEFAULTS["target"]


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


def detect_test_command(repo_root: str | os.PathLike) -> tuple[str, str]:
    """Infer a sensible test command and stack label from repository files.

    Falls back to ``python3 -m unittest discover -s tests`` so bare/empty repos
    keep the historical default.
    """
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

    def has_file(*, suffix: tuple[str, ...]) -> bool:
        try:
            with os.scandir(root) as files:
                return any(
                    f.name.endswith(suffix) and f.is_file(follow_symlinks=False) for f in files
                )
        except OSError:
            return False

    if marker("Cargo.toml"):
        return ("cargo test", "rust")
    if marker("go.mod"):
        return ("go test ./...", "go")

    if marker("package.json"):
        if marker("bun.lock") or marker("bun.lockb"):
            return ("bun test", "bun")
        try:
            data = json.loads(manifest("package.json"))
        except (ValueError, RecursionError):
            data = {}
        scripts = data.get("scripts") if isinstance(data, dict) else None
        test = scripts.get("test") if isinstance(scripts, dict) else None
        pnpm, yarn = marker("pnpm-lock.yaml"), marker("yarn.lock")
        if isinstance(test, str) and test.strip() and "no test specified" not in test.lower():
            if pnpm:
                return ("pnpm test", "pnpm")
            if yarn:
                return ("yarn test", "yarn")
            return ("npm test", "node")

        deps = data.get("devDependencies") if isinstance(data, dict) else None
        if not isinstance(deps, dict):
            deps = {}
        extensions = ("ts", "js", "mts", "mjs", "cts", "cjs")
        if "vitest" in deps or any(marker(f"vitest.config.{ext}") for ext in extensions):
            runner = "pnpm exec" if pnpm else "yarn" if yarn else "npx"
            return (f"{runner} vitest run", "vitest")
        if "jest" in deps or any(marker(f"jest.config.{ext}") for ext in (*extensions, "json")):
            return ("npx jest", "jest")

    if (marker("pytest.ini") or marker("conftest.py") or _uses_pytest(manifest("pyproject.toml"))
            or "[tool:pytest]" in manifest("setup.cfg")):
        if marker("uv.lock"):
            return ("uv run pytest", "python-uv-pytest")
        return ("pytest", "python-pytest")

    if marker("gradlew"):
        return ("./gradlew test", "gradle")
    if marker("build.gradle") or marker("build.gradle.kts"):
        return ("gradle test", "gradle")
    if marker("pom.xml"):
        return ("mvn test", "maven")
    if has_file(suffix=(".sln", ".csproj")):
        return ("dotnet test", "dotnet")
    if marker("Gemfile") and not (root / "spec").is_symlink() and (root / "spec").is_dir():
        return ("bundle exec rspec", "ruby-rspec")
    if marker("mix.exs"):
        return ("mix test", "elixir")
    if marker("composer.json") and (marker("phpunit.xml") or marker("phpunit.xml.dist")):
        return ("./vendor/bin/phpunit", "php-phpunit")
    if not marker("pyproject.toml") and not marker("setup.py"):
        if re.search(r"(?m)^test\s*:", manifest("Makefile")):
            return ("make test", "make")

    return (DEFAULTS["test"], "python-unittest")


def write_agent_rules(repo_root: Path, filename: str = "AGENTS.md") -> tuple[Path, str]:
    """Create or idempotently update an agent rules snippet inside ``repo_root``.

    Returns ``(resolved_path, action)`` where ``action`` is ``created``,
    ``updated``, or ``appended``. Rejects paths that escape ``repo_root``.
    """
    raw = (filename or "AGENTS.md").strip()
    if not raw:
        raise ConfigError("agent rules path must not be empty")
    root_resolved = repo_root.resolve()
    target = (root_resolved / raw).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise ConfigError(f"agent rules path must stay inside repository: {filename!r}") from exc
    if target.is_dir():
        raise ConfigError(f"agent rules path is a directory: {filename!r}")

    block = f"{AGENT_RULES_START}\n{AGENT_RULES_BODY.rstrip()}\n{AGENT_RULES_END}\n"
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(block, encoding="utf-8")
        return target, "created"

    existing = target.read_text(encoding="utf-8")
    pattern = re.compile(
        re.escape(AGENT_RULES_START) + r".*?" + re.escape(AGENT_RULES_END) + r"\n?",
        flags=re.DOTALL,
    )
    if pattern.search(existing):
        updated = pattern.sub(block, existing, count=1)
        target.write_text(updated, encoding="utf-8")
        return target, "updated"

    sep = "" if not existing else ("\n" if existing.endswith("\n\n") else ("\n" if existing.endswith("\n") else "\n\n"))
    target.write_text(existing + sep + block, encoding="utf-8")
    return target, "appended"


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
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError as exc:  # git is not on PATH
        raise ConfigError("git executable not found on PATH") from exc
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


@gitops.per_worktree()
def find_board_root(start: str | os.PathLike | None = None) -> Path:
    """Prefer the coordinator even if a linked checkout inherited its config."""
    repo_root = find_repo_root(start)
    try:
        main_root = gitops.main_worktree_root(repo_root)
    except gitops.GitError:
        if (repo_root / ".git").is_file():
            raise
        main_root = None
    if (main_root is not None and main_root != repo_root
            and read_board_config(main_root) is not None):
        return main_root
    if read_board_config(repo_root) is not None:
        return repo_root
    return main_root or repo_root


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

    def __post_init__(self) -> None:
        if self.lang not in ("", "en", "zh"):
            raise ConfigError("config key 'lang' must be 'en', 'zh' or empty")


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
    """Resolve atb's language independently of the process locale."""
    for value in (explicit, os.environ.get("ATB_LANG"), cfg.lang if cfg else None):
        if value and (code := normalize_lang(value)):
            return code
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

    merged: dict[str, Any] = dict(DEFAULTS)
    extra: dict[str, Any] = {}
    for key, value in data.items():
        if key in TYPES:
            expected = TYPES[key]
            if not isinstance(value, expected):
                raise ConfigError(
                    f"config key {key!r} must be a {expected.__name__}, "
                    f"got {type(value).__name__}"
                )
            merged[key] = value
        else:
            extra[key] = value  # unknown keys are preserved, not rejected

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
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError:
        return None
    if proc.returncode != 0:
        return None
    return _parse_git_version(proc.stdout)
