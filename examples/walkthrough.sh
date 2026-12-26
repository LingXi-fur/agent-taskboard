#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
ATB_SRC="${ATB_SRC:-$REPO_ROOT/src}"

TMP_ROOT="$(mktemp -d)"
CURRENT_STEP="startup"
on_exit() {
  local rc=$?
  rm -rf "$TMP_ROOT"
  if [ "$rc" -ne 0 ]; then
    echo "WALKTHROUGH FAILED at step: ${CURRENT_STEP} (exit ${rc})" >&2
  fi
}
trap on_exit EXIT

step() {
  CURRENT_STEP="$1"
  echo
  echo "=== $CURRENT_STEP ==="
}

assert_contains() {
  local needle="$1"
  local haystack="$2"
  case "$haystack" in
    *"$needle"*) ;;
    *)
      echo "expected output to contain: $needle" >&2
      printf '%s\n' "$haystack" >&2
      exit 1
      ;;
  esac
}

assert_not_contains() {
  local needle="$1"
  local haystack="$2"
  case "$haystack" in
    *"$needle"*)
      echo "expected output NOT to contain: $needle" >&2
      printf '%s\n' "$haystack" >&2
      exit 1
      ;;
  esac
}

expect_fail_contains() {
  local needle="$1"
  shift
  local output rc
  set +e
  output="$("$@" 2>&1)"
  rc=$?
  set -e
  printf '%s\n' "$output"
  if [ "$rc" -eq 0 ]; then
    echo "expected non-zero exit for: $*" >&2
    exit 1
  fi
  assert_contains "$needle" "$output"
}

# Keep any parse cache, git config, HOME lookups, and agent stores inside the
# throwaway directory rather than touching the user's real HOME or ~/.taskboard.
export HOME="$TMP_ROOT/home"
mkdir -p "$HOME"
export XDG_CACHE_HOME="$TMP_ROOT/xdg-cache"
export XDG_DATA_HOME="$TMP_ROOT/xdg-data"
export XDG_CONFIG_HOME="$TMP_ROOT/xdg-config"
export PYTHONPYCACHEPREFIX="$TMP_ROOT/pycache"
unset GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_INDEX_FILE GIT_OBJECT_DIRECTORY
export GIT_CONFIG_GLOBAL="$TMP_ROOT/empty-gitconfig"
: > "$GIT_CONFIG_GLOBAL"
export ATB_CACHE_DIR="$TMP_ROOT/atb-cache"
EMPTY_STORES="$TMP_ROOT/empty-stores"
mkdir -p "$EMPTY_STORES"
export ATB_ANTIGRAVITY_DIR="$EMPTY_STORES"
export ATB_CLAUDE_HOME="$EMPTY_STORES"
export ATB_CLINE_HOME="$EMPTY_STORES"
export ATB_CODEX_HOME="$EMPTY_STORES"
export ATB_CURSOR_HOME="$EMPTY_STORES"
export ATB_GEMINI_HOME="$EMPTY_STORES"
export ATB_OPENCODE_HOME="$EMPTY_STORES"
export ATB_WINDSURF_HOME="$EMPTY_STORES"

DEMO_REPO="$TMP_ROOT/demo-repo"
mkdir -p "$DEMO_REPO"
cd "$DEMO_REPO"

git init -b main -q
git config user.name "Demo User"
git config user.email "demo@example.com"

mkdir -p src tests
cat > .gitignore <<'EOF'
__pycache__/
*.pyc
EOF
cat > src/app.py <<'EOF'
def greet(name: str) -> str:
    return f"Hello, {name}!"
EOF

cat > src/core.py <<'EOF'
VERSION = "0.1.0"
EOF

cat > tests/test_app.py <<'EOF'
import unittest
from src.app import greet

class AppTests(unittest.TestCase):
    def test_greet(self):
        self.assertEqual(greet("atb"), "Hello, atb!")

if __name__ == "__main__":
    unittest.main()
EOF

git add .
git commit -m "chore: initial demo repo" -q

# Pick an interpreter that exists: python3 on POSIX, python on some Windows
# Git Bash setups that only expose ``python``.
PYTHON="${PYTHON:-python3}"
command -v "$PYTHON" >/dev/null 2>&1 || PYTHON=python

atb() {
  PYTHONPATH="$ATB_SRC" "$PYTHON" -m agent_taskboard "$@"
}

step "0. atb scan --json (before init)"
# Start work outside the default demo-repo-tasks/ directory, without a board.
EXTERNAL="$TMP_ROOT/external-greeting"
git worktree add -q -b codex/unicode-greeting "$EXTERNAL"
cat > "$EXTERNAL/tests/test_unicode.py" <<'EOF'
import unittest
from pathlib import Path
from src.app import greet

class UnicodeTests(unittest.TestCase):
    def test_unicode_name(self):
        self.assertEqual(greet("世界"), "Hello, 世界!")
        print("Test worktree:", Path.cwd().name)
EOF
atb scan --json | "$PYTHON" -c '
import json, sys
rows = {row["branch"]: row for row in json.load(sys.stdin)["worktrees"]}
assert rows["codex/unicode-greeting"]["uncommitted"] == ["tests/test_unicode.py"], rows
print("Found before init:", ", ".join(rows))
'
test ! -e .taskboard

step "1. atb init"
atb init

step "1b. named task templates (atb new --list-templates & --template --dry-run)"
cat >> .taskboard/config.toml <<'EOF'

[templates.bugfix]
agent = "claude"
allow = ["src/**", "tests/**"]
deny = ["src/core.py"]
EOF
TPL_OUT="$(atb new --list-templates)"
printf '%s\n' "$TPL_OUT"
assert_contains "bugfix:" "$TPL_OUT"
assert_contains "agent=claude" "$TPL_OUT"
TPL_PREVIEW="$(atb new "Template preview" --template bugfix --dry-run)"
assert_contains 'agent = "claude"' "$TPL_PREVIEW"
assert_contains 'deny = ["src/core.py"]' "$TPL_PREVIEW"

step "2. atb new (T001 & T002)"
cat > "$TMP_ROOT/T001-body.md" <<'EOF'
## 背景

Update the greeting helper in `src/app.py`.

## 验收

- [ ] Greeting is updated and `python3 -m unittest discover -s tests` passes.
EOF
cat > "$TMP_ROOT/T002-body.md" <<'EOF'
## 背景

Localize the greeting in `src/app.py`.

## 验收

- [ ] Greeting is localized and the updated test passes.
EOF
atb new "Update greeting message" --agent claude --allow "src/app.py" --allow "tests/**" --deny "src/core.py" --body "@../T001-body.md"
atb new "Localize greeting" --agent opencode --allow "src/app.py" --allow "tests/**" --deny "src/core.py" --body "@../T002-body.md"
git add .taskboard
git commit -m "chore: add T001 and T002 task sheets" -q

step "3. atb lint (good sheets before dispatch)"
LINT_OUT="$(atb lint)"
printf '%s\n' "$LINT_OUT"
assert_contains "ok: 2 task(s) checked, 0 error(s), 0 warning(s)" "$LINT_OUT"

step "4. atb lint catches a deliberately broken task sheet"
atb new "Broken sheet for lint demo" --agent claude --allow "src/app.py" --deny "src/app.py" --no-lint >/dev/null
expect_fail_contains "error T003 allow-deny-overlap" atb lint
rm -f .taskboard/tasks/T003.md

step "5. atb start (T001 & T002)"
atb start T001
atb start T002
git add .taskboard/tasks
git commit -m "chore: mark T001 and T002 doing" -q

WT1="$TMP_ROOT/demo-repo-tasks/T001"
WT2="$TMP_ROOT/demo-repo-tasks/T002"

# T001: modifies allowed src/app.py line 2 AND out-of-scope denied src/core.py.
# Use an old commit date plus worktree mtime so `atb status --stale` can show
# the stuck-task marker deterministically without sleeping.
cat > "$WT1/src/app.py" <<'EOF'
def greet(name: str) -> str:
    return f"Hi, {name}!"
EOF
cat > "$WT1/src/core.py" <<'EOF'
VERSION = "0.2.0"
EOF
git -C "$WT1" add src/app.py src/core.py
GIT_AUTHOR_DATE="2026-01-01T00:00:00Z" \
GIT_COMMITTER_DATE="2026-01-01T00:00:00Z" \
  git -C "$WT1" commit -m "feat: update greeting and bump core" -q
touch -t 202601010000 "$WT1/.git"

# T002: modifies the exact same line in src/app.py (real merge conflict with T001) and updates test
cat > "$WT2/src/app.py" <<'EOF'
def greet(name: str) -> str:
    return f"你好, {name}!"
EOF
cat > "$WT2/tests/test_app.py" <<'EOF'
import unittest
from src.app import greet

class AppTests(unittest.TestCase):
    def test_greet(self):
        self.assertEqual(greet("atb"), "你好, atb!")

if __name__ == "__main__":
    unittest.main()
EOF
git -C "$WT2" add src/app.py tests/test_app.py
git -C "$WT2" commit -m "feat: localize greeting and update test" -q

step "6. atb check T001 (scope violation) & atb diff --stat scope badges"
expect_fail_contains "src/core.py" atb check T001
DIFF_OUT="$(atb diff T001 --stat --no-color)"
printf '%s\n' "$DIFF_OUT"
assert_contains "src/app.py" "$DIFF_OUT"
assert_contains "[ok]" "$DIFF_OUT"
assert_contains "src/core.py" "$DIFF_OUT"
assert_contains "[DENIED]" "$DIFF_OUT"

step "7. atb check T002 --test"
atb check T002 --test

step "8. atb status (including stale marker and --stale filter)"
STATUS_OUT="$(atb status)"
printf '%s\n' "$STATUS_OUT"
assert_contains "⚠" "$STATUS_OUT"
STALE_OUT="$(atb status --stale)"
printf '%s\n' "$STALE_OUT"
assert_contains "T001" "$STALE_OUT"
assert_contains "commits exist but no check --test record" "$STALE_OUT"
assert_not_contains "T002" "$STALE_OUT"

step "9. atb next (coordinator overview)"
atb next

step "10. atb conflicts"
expect_fail_contains "T001 <-> T002: src/app.py" atb conflicts

step "11. atb review T001"
atb review T001

step "12. atb rework T001"
atb rework T001 --note "Revert changes to src/core.py and resolve conflict in src/app.py."

step "13. atb prompt T001 (rework first)"
atb prompt T001 --lang en

step "14. atb dispatch (forwarding checklist)"
atb dispatch

step "15. atb review T002; done --merge --reviewed (overlap with T001 is a notice)"
atb review T002 >/dev/null
git add .taskboard/tasks/T002.md
git commit -m "chore: mark T002 review" -q
VERDICT="$TMP_ROOT/T002-review-verdict.md"
cat > "$VERDICT" <<'EOF'
# 审查结论

## T002：Localize greeting

- **结论**：可合并
EOF
atb done T002 --merge --reviewed "$VERDICT"
git add .taskboard/tasks/T002.md
git commit -m "chore: mark T002 done" -q

step "16. T001 applies the rework note"
cat > "$WT1/src/app.py" <<'EOF'
def greet(name: str) -> str:
    return f"你好, {name}!"
EOF
cat > "$WT1/src/core.py" <<'EOF'
VERSION = "0.1.0"
EOF
git -C "$WT1" add src/app.py src/core.py
git -C "$WT1" commit -m "fix: apply the rework note (match localized greeting)" -q

step "16b. batch check (atb check --all), read-only PR body (atb pr), and hooks status"
CHECK_ALL_OUT="$(atb check --all)"
printf '%s\n' "$CHECK_ALL_OUT"
assert_contains "T001:" "$CHECK_ALL_OUT"
assert_contains "clean" "$CHECK_ALL_OUT"

PR_OUT="$(atb pr T001 --lang en 2>/dev/null)"
printf '%s\n' "$PR_OUT"
assert_contains "## Summary" "$PR_OUT"
assert_contains "## Verification" "$PR_OUT"
assert_not_contains "Revert changes to src/core.py" "$PR_OUT"

HOOKS_OUT="$(atb hooks status)"
printf '%s\n' "$HOOKS_OUT"
assert_contains "pre-commit: not installed" "$HOOKS_OUT"
assert_contains "pre-push: not installed" "$HOOKS_OUT"

step "17. atb board offline HTML export"
atb board --html "$TMP_ROOT/board.html" >/dev/null
test -s "$TMP_ROOT/board.html"

step "18. atb gc (dry-run preview)"
atb gc

step "19. atb doctor (health check)"
atb doctor

step "20. atb gc --apply & atb log T002"
atb gc --apply
atb log T002

step "21. atb stats and offline sessions view"
atb stats
atb sessions --redact --json > "$TMP_ROOT/sessions.json"
"$PYTHON" - "$TMP_ROOT/sessions.json" <<'PY'
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
assert isinstance(data, dict), type(data)
print("sessions export ok")
PY

step "22. atb export --json (stable read-only contract)"
EXPORT="$TMP_ROOT/export.json"
atb export --json > "$EXPORT"
"$PYTHON" - "$EXPORT" <<'PY'
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
assert data["schema"] == 1, data["schema"]
by_id = {task["id"]: task for task in data["tasks"]}
assert "T001" in by_id and by_id["T002"]["status"] == "done", sorted(by_id)
print(f"export ok: schema={data['schema']} tasks={len(by_id)} T002={by_id['T002']['status']}")
PY

step "23. atb mcp --print-config & atb run --list-presets (non-destructive)"
MCP_CFG="$(atb mcp --print-config claude)"
printf '%s\n' "$MCP_CFG"
assert_contains '"mcpServers"' "$MCP_CFG"
assert_contains '"agent-taskboard"' "$MCP_CFG"
RUN_PRESETS="$(atb run --list-presets)"
printf '%s\n' "$RUN_PRESETS"
assert_contains '[runners.claude]' "$RUN_PRESETS"
assert_contains '[runners.codex]' "$RUN_PRESETS"
assert_contains '{prompt_file}' "$RUN_PRESETS"

step "23b. atb top --once --no-color & atb archive (dry-run preview on finished T002)"
TOP_OUT="$(atb top --once --no-color)"
printf '%s\n' "$TOP_OUT"
assert_contains "T001" "$TOP_OUT"
assert_contains "T002" "$TOP_OUT"
ARCHIVE_OUT="$(atb archive)"
printf '%s\n' "$ARCHIVE_OUT"
assert_contains "T002" "$ARCHIVE_OUT"
assert_contains "dry-run" "$ARCHIVE_OUT"
test -f .taskboard/tasks/T002.md
test ! -d .taskboard/archive

step "23c. atb standup (daily multi-agent standup digest, read-only)"
STANDUP_OUT="$(atb standup --format markdown --lang en)"
printf '%s\n' "$STANDUP_OUT"
assert_contains "## Daily Agent Standup" "$STANDUP_OUT"
assert_contains "### Shipped" "$STANDUP_OUT"
assert_contains "T002" "$STANDUP_OUT"
assert_contains "### In Progress" "$STANDUP_OUT"
assert_contains "T001" "$STANDUP_OUT"

step "23d. atb adopt --agent codex --dry-run --json (preview inferred scope)"
atb adopt "$EXTERNAL" --agent codex --dry-run --json | "$PYTHON" -c '
import json, sys
plan = json.load(sys.stdin)
assert plan["dry_run"] and not plan["adopted"] and plan["allow"] == ["tests/**"], plan
print(plan["branch"], "allows", *plan["allow"])
'
test ! -e .taskboard/tasks/T003.md

step "23e. atb adopt the external worktree and run its tests"
ADOPTED_ID="$(atb adopt "$EXTERNAL" --agent codex --json | "$PYTHON" -c '
import json, sys
from pathlib import Path
task = json.load(sys.stdin)
assert task["adopted"] and Path(task["worktree"]).samefile(sys.argv[1]), task
print(task["id"])
' "$EXTERNAL")"
echo "atb check $ADOPTED_ID --test"
atb check "$ADOPTED_ID" --test --json | "$PYTHON" -c '
import json, sys
result = json.load(sys.stdin)["test"]
assert result["exit_code"] == 0 and "Test worktree: external-greeting" in result["output"], result
print(result["output"].strip())
'

step "23f. atb run T001 --status --json and --tail --json (local echo only)"
atb run T001 --cmd 'echo Offline run for {id}' >/dev/null
RUN_STATUS="$(atb run T001 --status --json)"
RUN_TAIL="$(atb run T001 --tail --json)"
"$PYTHON" - "$RUN_STATUS" "$RUN_TAIL" <<'PY'
import json, sys
status, tail = map(json.loads, sys.argv[1:])
assert status["running"] is False, status
assert tail["has_run"] and "Offline run for T001" in tail["log_tail"], tail
print(status["id"], "is idle. Latest log:", tail["log_tail"].strip())
PY

step "24. offline help for serve, mcp, run, diff, pr, hooks, top, archive, workspace, standup and ci"
atb serve --help >/dev/null
atb mcp --help >/dev/null
atb run --help >/dev/null
atb diff --help >/dev/null
atb pr --help >/dev/null
atb hooks --help >/dev/null
atb top --help >/dev/null
atb archive --help >/dev/null
atb workspace --help >/dev/null
atb standup --help >/dev/null
atb ci --help >/dev/null
atb completion bash >/dev/null
echo "serve/mcp/run/diff/pr/hooks/top/archive/workspace/standup/ci/completion offline checks ok"
