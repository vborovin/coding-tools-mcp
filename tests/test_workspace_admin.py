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

    def configure_cargo(self, policy: str, *, target: Path | None = None, pool: Path | None = None) -> Path:
        target = target or self.repo / "target"
        target.mkdir(parents=True, exist_ok=True)
        cargo_home = self.root / "cargo-cache"
        cargo_home.mkdir(exist_ok=True)
        with self.config.open("a", encoding="utf-8") as stream:
            stream.write(f'worktree_target_policy = "{policy}"\n')
            stream.write(f'exec_write_roots = ["{cargo_home.as_posix()}"]\n')
            if pool:
                stream.write(f'worktree_pool = "{pool.as_posix()}"\n')
                stream.write('managed_worktree_git_write = true\n')
            stream.write(f'\n[workspaces.main.shell_env_set]\nCARGO_TARGET_DIR = "{target.as_posix()}"\n')
            stream.write(f'CARGO_HOME = "{cargo_home.as_posix()}"\n')
        return target

    def test_cli_shared_target_does_not_expand_other_permissions(self) -> None:
        target = self.configure_cargo("shared")
        child = self.root / "task"
        self.assertEqual(self.cli("worktree-add", "main", "task", str(child),
                                  "--branch", "feature/shared"), 0)
        config = MultiConfig.load(self.config)
        spec = config.workspaces["task"]
        self.assertEqual(spec.shell.set["CARGO_TARGET_DIR"], str(target))
        self.assertEqual(spec.shell.set["CARGO_HOME"], str(self.root / "cargo-cache"))
        self.assertEqual(set(spec.exec_write_roots), {str(target), str(self.root / "cargo-cache")})
        self.assertFalse(spec.allow_cross_workspace_write)
        self.assertFalse((child / "target").exists())
        self.assertEqual(self.cli("worktree-remove", "task"), 0)
        self.assertTrue(target.is_dir())

    def test_cli_inherit_does_not_add_target_permission(self) -> None:
        target = self.configure_cargo("inherit")
        child = self.root / "task"
        self.assertEqual(self.cli("worktree-add", "main", "task", str(child),
                                  "--branch", "feature/inherit"), 0)
        spec = MultiConfig.load(self.config).workspaces["task"]
        self.assertEqual(spec.shell.set["CARGO_TARGET_DIR"], str(target))
        self.assertNotIn(str(target), spec.exec_write_roots)
        self.assertEqual(spec.shell.set["CARGO_HOME"], str(self.root / "cargo-cache"))

    def test_shared_target_requires_valid_path(self) -> None:
        target = self.configure_cargo("shared")
        original = self.config.read_text(encoding="utf-8")
        for bad in (self.repo, self.repo / ".git", self.root / "unapproved", Path("relative")):
            with self.subTest(target=bad):
                self.config.write_text(original.replace(str(target), str(bad)), encoding="utf-8")
                with self.assertRaises(ValueError):
                    MultiConfig.load(self.config)

    def test_shared_target_must_exist_before_creating(self) -> None:
        target = self.configure_cargo("shared")
        target.rmdir()
        child = self.root / "task"
        self.assertEqual(self.cli("worktree-add", "main", "task", str(child),
                                  "--branch", "feature/missing"), 2)
        self.assertFalse(child.exists())
        self.assertNotIn("task", MultiConfig.load(self.config).workspaces)

    @unittest.skipUnless(landlock_abi_version() >= 3, "Нужен Landlock ABI >= 3")
    def test_remote_shared_target_writable_from_two_worktrees(self) -> None:
        # Проверяем реальную изоляцию Landlock через обычный файл проекта.
        # Явные абсолютные пути в командах по-прежнему запрещены политикой safe.
        probe = self.repo / "probe.py"
        probe.write_text(
            "import os, sys\n"
            "from pathlib import Path\n"
            "target = Path(os.environ['CARGO_TARGET_DIR'])\n"
            "(target / sys.argv[1]).touch()\n"
            "try:\n"
            "    (target.parent / 'outside-target').touch()\n"
            "except PermissionError:\n"
            "    print('outside denied')\n"
            "else:\n"
            "    raise AssertionError('outside write allowed')\n",
            encoding="utf-8",
        )
        self.git("add", "probe.py")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "probe")
        pool = self.root / "pool"
        pool.mkdir()
        target = self.configure_cargo("shared", pool=pool)
        runtime = MultiRuntime(MultiConfig.load(self.config), RuntimePolicy("safe", ShellEnvPolicy(), False))
        self.addCleanup(runtime.close)
        for name in ("first", "second"):
            result = runtime.call_tool("worktree_create", {
                "workspace": "main", "name": name, "branch": f"feature/{name}",
            })
            self.assertFalse(result["isError"], result)
            spec = runtime.config.workspaces[name]
            self.assertEqual(spec.shell.set["CARGO_TARGET_DIR"], str(target))
            self.assertIn(str(target), spec.exec_write_roots)
            self.assertFalse(spec.allow_cross_workspace_write)
            marker = target / name
            result = runtime.call_tool("exec_command", {
                "workspace": name, "cmd": f"python -B probe.py {name}",
                "yield_time_ms": 1000,
            })["structuredContent"]
            self.assertEqual(result["exit_code"], 0, result)
            self.assertTrue(marker.exists())
            self.assertFalse((pool / name / "target").exists())
            self.assertFalse((self.repo / "outside-target").exists())
        for name in ("first", "second"):
            result = runtime.call_tool("worktree_remove", {"workspace": name})
            self.assertFalse(result["isError"], result)
            self.assertTrue((target / name).exists())

    @unittest.skipUnless(landlock_abi_version() >= 3 and shutil.which("git-lfs"), "Нужны Landlock и Git LFS")
    def test_managed_lfs_uses_local_objects_and_reports_missing(self) -> None:
        import hashlib

        self.git("lfs", "install", "--local", "--skip-repo")
        self.git("lfs", "track", "*.bin")
        cached = b"local LFS object\n" * 100
        missing = b"missing LFS object\n" * 100
        (self.repo / "cached.bin").write_bytes(cached)
        (self.repo / "missing.bin").write_bytes(missing)
        self.git("add", ".gitattributes", "cached.bin", "missing.bin")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "LFS files")
        oid = hashlib.sha256(missing).hexdigest()
        objects = self.repo / ".git" / "lfs" / "objects"
        (objects / oid[:2] / oid[2:4] / oid).unlink()
        pool = self.root / "pool"
        pool.mkdir()
        self.configure_cargo("shared", pool=pool)
        runtime = MultiRuntime(MultiConfig.load(self.config), RuntimePolicy("safe", ShellEnvPolicy(), False))
        self.addCleanup(runtime.close)
        created = runtime.call_tool("worktree_create", {
            "workspace": "main", "name": "task", "branch": "feature/lfs",
        })
        self.assertFalse(created["isError"], created)
        result = created["structuredContent"]
        self.assertEqual(result["lfs_missing"], 1, result)
        self.assertTrue(result["warnings"])
        child = pool / "task"
        self.assertEqual((child / "cached.bin").read_bytes(), cached)
        self.assertIn(oid.encode(), (child / "missing.bin").read_bytes())
        self.assertEqual((self.repo / "missing.bin").read_bytes(), missing)
        self.assertFalse((objects / oid[:2] / oid[2:4] / oid).exists())
        # Измененный LFS-файл не должен быть удален.
        (child / "cached.bin").write_bytes(b"modified")
        refused = runtime.call_tool("worktree_remove", {"workspace": "task"})
        self.assertTrue(refused["isError"], refused)
        self.assertEqual((child / "cached.bin").read_bytes(), b"modified")
        (child / "cached.bin").write_bytes(cached)
        removed = runtime.call_tool("worktree_remove", {"workspace": "task"})
        self.assertFalse(removed["isError"], removed)
        self.assertFalse(child.exists())
        cached_oid = hashlib.sha256(cached).hexdigest()
        self.assertEqual((objects / cached_oid[:2] / cached_oid[2:4] / cached_oid).read_bytes(), cached)

    @unittest.skipUnless(landlock_abi_version() >= 3, "Нужен Landlock")
    def test_managed_rejects_nonstandard_filters(self) -> None:
        pool = self.root / "pool"
        pool.mkdir()
        self.configure_cargo("shared", pool=pool)
        runtime = MultiRuntime(MultiConfig.load(self.config), RuntimePolicy("safe", ShellEnvPolicy(), False))
        self.addCleanup(runtime.close)
        for key in ("filter.custom.clean", "filter.lfs.clean", "lfs.extension.custom.clean"):
            with self.subTest(key=key):
                self.git("config", key, "false")
                created = runtime.call_tool("worktree_create", {
                    "workspace": "main", "name": "task", "branch": "feature/denied",
                })
                self.assertTrue(created["isError"], created)
                self.assertIn("нестандартный", created["structuredContent"]["error"]["message"])
                self.assertFalse((pool / "task").exists())
                self.assertNotIn("task", runtime.config.workspaces)
                self.git("config", "--unset", key)