from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from coding_tools_mcp.multi_workspace import MultiConfig, MultiRuntime, linked_git_dir
from coding_tools_mcp.server import RuntimePolicy, ShellEnvPolicy, landlock_abi_version
from coding_tools_mcp.workspace_admin import config_lock, main


@unittest.skipUnless(os.name == "posix" and shutil.which("git"), "Нужны POSIX и Git")
class WorkspaceAdminTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, {"CODING_TOOLS_MCP_RUNTIME_ROOT": str(self.root / "runtime")})
        env.start()
        self.addCleanup(env.stop)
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

    def test_hot_add_and_remove(self) -> None:
        other = self.root / "other"
        other.mkdir()
        with config_lock(self.config, "serve"):
            self.assertEqual(self.cli("add", "other", str(other)), 0)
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

    @unittest.skipUnless(landlock_abi_version() >= 3, "Нужен Landlock ABI >= 3")
    def test_remote_managed_worktree_lifecycle(self) -> None:
        pool = self.root / "pool"
        pool.mkdir()
        with self.config.open("a", encoding="utf-8") as stream:
            stream.write(f'worktree_pool = "{pool.as_posix()}"\nmanaged_worktree_git_write = true\n')
            stream.write(f'\n[workspaces.main.shell_env_set]\nCARGO_TARGET_DIR = "{(self.repo / "target").as_posix()}"\n')
        runtime = MultiRuntime(MultiConfig.load(self.config), RuntimePolicy("safe", ShellEnvPolicy(), False))
        self.addCleanup(runtime.close)
        self.assertTrue(runtime.call_tool("worktree_remove", {"workspace": "main"})["isError"])
        result = runtime.call_tool("worktree_create", {
            "workspace": "main", "name": "task", "branch": "feature/managed",
        })
        self.assertFalse(result["isError"], result)
        child = pool / "task"
        self.assertTrue(child.is_dir())
        spec = runtime.config.workspaces["task"]
        self.assertEqual(spec.shell.set["CARGO_TARGET_DIR"], str(child / "target"))
        self.assertTrue(spec.managed_worktree)
        self.assertTrue(runtime.call_tool("worktree_create", {
            "workspace": "main", "name": "task", "branch": "feature/other",
        })["isError"])
        info = runtime.call_tool("server_info", {"workspace": "task"})["structuredContent"]
        self.assertEqual(info["workspace"], str(child))
        result = runtime.call_tool("exec_command", {
            "workspace": "task",
            "cmd": 'git -c user.name=Test -c user.email=test@example.com commit --allow-empty -m "test"',
            "yield_time_ms": 1000,
        })["structuredContent"]
        self.assertEqual(result["exit_code"], 0, result)
        # Удаление должно сохранить незакоммиченные данные.
        dirty = child / "dirty.txt"
        dirty.write_text("keep", encoding="utf-8")
        self.assertTrue(runtime.call_tool("worktree_remove", {"workspace": "task"})["isError"])
        self.assertTrue(dirty.exists())
        dirty.unlink()
        removed = runtime.call_tool("worktree_remove", {"workspace": "task"})
        self.assertFalse(removed["isError"], removed)
        self.assertFalse(child.exists())
        self.assertNotIn("task", runtime.config.workspaces)
        self.git("show-ref", "--verify", "refs/heads/feature/managed")

    def test_remote_worktree_requires_opt_in(self) -> None:
        runtime = MultiRuntime(MultiConfig.load(self.config), RuntimePolicy("safe", ShellEnvPolicy(), False))
        self.addCleanup(runtime.close)
        result = runtime.call_tool("worktree_create", {
            "workspace": "main", "name": "task", "branch": "feature/denied",
        })
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["error"]["code"], "WORKTREE_DENIED")