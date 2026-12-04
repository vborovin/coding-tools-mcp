from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from coding_tools_mcp.multi_workspace import MultiConfig, linked_git_dir
from coding_tools_mcp.workspace_admin import config_lock, main


@unittest.skipUnless(os.name == "posix" and shutil.which("git"), "Нужны POSIX и Git")
class WorkspaceAdminTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                 "commit", "--allow-empty", "-qm", "init")
        self.config = self.root / "workspaces.toml"
        self.config.write_text(f'[workspaces.main]\nroot = "{self.repo.as_posix()}"\n', encoding="utf-8")

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)

    def cli(self, *args: str) -> int:
        return main(["--config", str(self.config), *args])

    def test_hot_add_and_offline_remove(self) -> None:
        other = self.root / "other"
        other.mkdir()
        with config_lock(self.config, "serve"):
            self.assertEqual(self.cli("add", "other", str(other)), 0)
            self.assertEqual(self.cli("remove", "other"), 2)
        self.assertEqual(self.cli("remove", "other"), 0)
        self.assertTrue(other.is_dir())
        self.assertNotIn("other", MultiConfig.load(self.config).workspaces)

    def test_worktree_lifecycle_dirty_refused(self) -> None:
        worktree = self.root / "task"
        with config_lock(self.config, "serve"):
            self.assertEqual(self.cli("worktree-add", "main", "task", str(worktree),
                                      "--branch", "feature/test", "--git-shared-write"), 0)
            config = MultiConfig.load(self.config)
            self.assertEqual(linked_git_dir(config, "task"), self.repo / ".git")
            self.assertTrue(config.workspaces["task"].git_shared_write)
            self.assertEqual(self.cli("worktree-remove", "task"), 2)
        dirty = worktree / "dirty.txt"
        dirty.write_text("keep", encoding="utf-8")
        self.assertEqual(self.cli("worktree-remove", "task"), 2)
        self.assertTrue(dirty.exists())
        dirty.unlink()
        self.assertEqual(self.cli("worktree-remove", "task"), 0)
        self.assertFalse(worktree.exists())
        self.git("show-ref", "--verify", "refs/heads/feature/test")
