from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from coding_tools_mcp.multi_workspace import MultiConfig, linked_git_dir
from coding_tools_mcp.workspace_admin import config_lock, main
from coding_tools_mcp.workspace_reconcile import scan


@unittest.skipUnless(os.name == "posix" and shutil.which("git"), "Нужны POSIX и Git")
class ReconcileTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, {"CODING_TOOLS_MCP_RUNTIME_ROOT": str(self.root / "runtime")})
        env.start()
        self.addCleanup(env.stop)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.pool = self.root / "pool"
        self.pool.mkdir()
        self.git("init", "-q")
        (self.repo / "tracked.txt").write_text("initial", encoding="utf-8")
        self.git("add", "tracked.txt")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "init")
        self.config = self.root / "workspaces.toml"
        self.config.write_text(
            f'[workspaces.main]\nroot = "{self.repo}"\nworktree_pool = "{self.pool}"\n'
            'managed_worktree_git_write = true\n',
            encoding="utf-8",
        )

    def git(self, *args: str) -> bytes:
        return subprocess.run(
            ["git", "-C", str(self.repo), *args], check=True, capture_output=True,
        ).stdout

    def cli(self, *args: str) -> tuple[int, str]:
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = main(["--config", str(self.config), "reconcile", *args, "--json"])
        return code, output.getvalue()

    def add_tree(self, name: str) -> Path:
        child = self.pool / name
        self.git("worktree", "add", "-b", "task/" + name, str(child))
        return child

    def register(self, name: str) -> None:
        with self.config.open("a", encoding="utf-8") as stream:
            stream.write(f'\n[workspaces.{name}]\nroot = "{self.pool / name}"\n'
                         'worktree_parent = "main"\nmanaged_worktree = true\n'
                         'git_shared_write = true\n')

    def test_adopt_preserves_dirty_files_and_branch(self) -> None:
        child = self.add_tree("orphan")
        (child / "tracked.txt").write_text("changed", encoding="utf-8")
        (child / "notes.txt").write_text("untracked", encoding="utf-8")
        original = self.config.read_bytes()
        with config_lock(self.config, "serve"):
            code, output = self.cli("main")
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(output)["worktrees"][0]["state"], "orphan_worktree")
            self.assertEqual(self.cli("main", "--adopt", "orphan")[0], 2)
        self.assertEqual(self.config.read_bytes(), original)
        code, output = self.cli("main", "--adopt", "orphan")
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(output)["ok"])
        config = MultiConfig.load(self.config)
        self.assertEqual(linked_git_dir(config, "orphan"), self.repo / ".git")
        self.assertTrue(config.workspaces["orphan"].git_shared_write)
        self.assertEqual((child / "tracked.txt").read_text(), "changed")
        self.assertEqual((child / "notes.txt").read_text(), "untracked")
        self.assertIn(b"refs/heads/task/orphan", self.git("worktree", "list", "--porcelain"))

    def test_forget_after_interrupted_removal(self) -> None:
        child = self.add_tree("gone")
        self.register("gone")
        self.git("worktree", "remove", str(child))
        original = self.config.read_bytes()
        self.assertEqual(scan(MultiConfig.load(self.config))[0]["state"], "missing_worktree")
        with config_lock(self.config, "serve"):
            self.assertEqual(self.cli("main", "--forget", "gone")[0], 2)
        self.assertEqual(self.config.read_bytes(), original)
        self.assertEqual(self.cli("main", "--forget", "gone")[0], 0)
        self.assertNotIn("gone", MultiConfig.load(self.config).workspaces)
        self.assertTrue(self.git("show-ref", "--verify", "refs/heads/task/gone"))

    def test_stale_git_metadata_is_not_forgotten(self) -> None:
        child = self.add_tree("stale")
        self.register("stale")
        shutil.rmtree(child)
        original = self.config.read_bytes()
        rows = scan(MultiConfig.load(self.config))
        self.assertEqual(rows[0]["state"], "stale_git_metadata")
        self.assertEqual(self.cli("main", "--forget", "stale")[0], 2)
        self.assertEqual(self.config.read_bytes(), original)
        self.assertIn(os.fsencode(str(child)), self.git("worktree", "list", "--porcelain"))

    def test_unmanaged_path_symlink_and_conflicting_name(self) -> None:
        (self.pool / "plain").mkdir()
        (self.pool / "plain" / "keep").write_text("data", encoding="utf-8")
        (self.pool / "link").symlink_to(self.repo, target_is_directory=True)
        conflict = self.root / "conflict"
        conflict.mkdir()
        with self.config.open("a", encoding="utf-8") as stream:
            stream.write(f'\n[workspaces.conflict]\nroot = "{conflict}"\n')
        self.add_tree("conflict")
        states = {row["name"]: row["state"] for row in scan(MultiConfig.load(self.config))}
        self.assertEqual(states, {"plain": "unmanaged_path", "link": "invalid_link", "conflict": "name_conflict"})
        original = self.config.read_bytes()
        for name in states:
            self.assertEqual(self.cli("main", "--adopt", name)[0], 2)
        self.assertEqual(self.config.read_bytes(), original)
        self.assertEqual((self.pool / "plain" / "keep").read_text(), "data")

    def test_locked_worktree_not_adopted(self) -> None:
        child = self.add_tree("locked")
        self.git("worktree", "lock", str(child))
        original = self.config.read_bytes()
        self.assertTrue(scan(MultiConfig.load(self.config))[0]["locked"])
        self.assertEqual(self.cli("main", "--adopt", "locked")[0], 2)
        self.assertEqual(self.config.read_bytes(), original)

    def test_interrupted_checkout_is_never_rewritten(self) -> None:
        child = self.pool / "partial"
        self.git("worktree", "add", "--no-checkout", "-b", "task/partial", str(child))
        self.assertFalse((child / "tracked.txt").exists())
        rows = scan(MultiConfig.load(self.config))
        self.assertEqual(rows[0]["state"], "orphan_worktree")
        self.assertFalse(rows[0]["checkout_verified"])
        code, output = self.cli("main", "--adopt", "partial")
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(output)["warnings"])
        self.assertFalse((child / "tracked.txt").exists())

    def test_detached_worktree_not_adopted(self) -> None:
        child = self.pool / "detached"
        self.git("worktree", "add", "--detach", str(child), "HEAD")
        self.assertTrue(scan(MultiConfig.load(self.config))[0]["detached"])
        self.assertEqual(self.cli("main", "--adopt", "detached")[0], 2)


if __name__ == "__main__":
    unittest.main()
