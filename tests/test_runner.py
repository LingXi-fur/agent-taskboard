"""Runner launch boundaries, exercised with disposable Git worktrees."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_taskboard import gitops, runner
from agent_taskboard.errors import AtbError
from tests.test_runner_hardening import _git, _git_env, _init_started_task


class LaunchIdentityTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, gitops.worktree_env(), clear=True))
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo, self.wt, self.cfg, self.task = _init_started_task(self.base, command="echo ok")

    def refuse(self, message):
        with patch.object(runner, "write_prompt_file", side_effect=AssertionError), self.assertRaisesRegex(
            AtbError, message
        ):
            runner.execute_run(self.repo, self.cfg, self.task)
        self.assertFalse(runner.agent_runs_dir(self.repo).exists())

    def test_fixture_git_does_not_follow_ambient_redirects(self):
        with patch.dict(os.environ, GIT_DIR=str(self.repo / ".git"), GIT_WORK_TREE=str(self.repo)):
            self.assertNotIn("GIT_DIR", _git_env(self.base))
            self.assertEqual(_git(self.wt, self.base, "branch", "--show-current"), self.task.branch)

    def test_directory_nested_inside_repository_is_not_a_worktree(self):
        self.task.extra["worktree"] = str(self.wt / "src")
        self.refuse("registered Git worktree")

    def test_same_branch_in_another_repository(self):
        other = self.base / "foreign"
        _git(self.repo, self.base, "clone", "-q", str(self.repo), str(other))
        _git(other, self.base, "checkout", "-qb", self.task.branch)
        self.task.extra["worktree"] = str(other)
        self.refuse("registered Git worktree")

    def test_changed_branch_and_detached_head(self):
        _git(self.wt, self.base, "checkout", "-qb", "elsewhere")
        self.refuse("expected branch")
        _git(self.wt, self.base, "checkout", "--detach", "-q")
        self.refuse("detached HEAD")
