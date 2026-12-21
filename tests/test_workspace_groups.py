from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from coding_tools_mcp.multi_workspace import MultiConfig, MultiRuntime
from coding_tools_mcp.server import RuntimePolicy, ShellEnvPolicy, landlock_abi_version
from coding_tools_mcp.workspace_admin import config_lock, main


class WorkspaceGroupTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, {"CODING_TOOLS_MCP_RUNTIME_ROOT": str(self.root / "runtime")})
        env.start()
        self.addCleanup(env.stop)
        for name in ("work", "personal", "external"):
            (self.root / name).mkdir()
        (self.root / "external" / "sample.txt").write_text("work-only", encoding="utf-8")
        self.path = self.root / "workspaces.toml"
        self.body = (
            '[defaults]\nexec_allow_roots = ["/proc"]\n'
            '[defaults.shell_env_set]\nCOMMON = "yes"\n'
            '[resources.build]\nlimit = 1\n'
            '[groups.work]\nallow_network = true\n'
            f'exec_allow_roots_extra = ["{self.root / "external"}"]\n'
            '[groups.work.shell_env_set_extra]\nWORK_ONLY = "work-only"\n'
            '[groups.work.resource_rules]\nbuild = ["cargo"]\n'
            '[groups.personal]\nallow_network = false\n'
            f'[workspaces.work]\nroot = "{self.root / "work"}"\ngroup = "work"\n'
            '[workspaces.work.shell_env_set_extra]\nPROJECT = "yes"\n'
            f'[workspaces.personal]\nroot = "{self.root / "personal"}"\ngroup = "personal"\n'
        )
        self.path.write_text(self.body, encoding="utf-8")

    def cli(self, *args: str) -> tuple[int, str]:
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = main(["--config", str(self.path), *args])
        return code, output.getvalue()

    def runtime(self) -> MultiRuntime:
        result = MultiRuntime(MultiConfig.load(self.path), RuntimePolicy("safe", ShellEnvPolicy(), False))
        self.addCleanup(result.close)
        return result

    def test_three_levels_and_legacy_override(self) -> None:
        config = MultiConfig.load(self.path)
        work, personal = config.workspaces["work"], config.workspaces["personal"]
        self.assertEqual(config.groups, ("personal", "work"))
        self.assertEqual(work.exec_allow_roots, ("/proc", str(self.root / "external")))
        self.assertEqual(work.shell.set, {"COMMON": "yes", "WORK_ONLY": "work-only", "PROJECT": "yes"})
        self.assertEqual(work.resource_rules, {"build": ("cargo",)})
        self.assertTrue(work.allow_network)
        self.assertEqual(personal.exec_allow_roots, ("/proc",))
        self.assertEqual(personal.shell.set, {"COMMON": "yes"})
        self.assertFalse(personal.allow_network)
        self.assertFalse(personal.resource_rules)
        self.path.write_text(self.body.replace('group = "work"\n', 'group = "work"\nexec_allow_roots = []\n'))
        self.assertEqual(MultiConfig.load(self.path).workspaces["work"].exec_allow_roots, ())

    def test_reject_unknown_group_invalid_unused_group_and_child_override(self) -> None:
        for body in (
            self.body.replace('group = "work"', 'group = "unknown"'),
            self.body + '\n[groups.bad]\nroot = "/tmp"\n',
            self.body + '\n[groups.bad]\nallow_network = "yes"\n',
            self.body + '\n[groups.bad]\nexec_allow_roots = []\nexec_allow_roots_extra = []\n',
            self.body + '\n[groups.bad]\nexec_write_roots_extra = ["/"]\n',
            self.body + f'\n[workspaces.child]\nroot = "{self.root / "child"}"\n'
                        'worktree_parent = "work"\ngroup = "personal"\n',
            self.body.replace('[defaults]\n', '[defaults]\ngroup = "work"\n'),
        ):
            with self.subTest(body=body):
                self.path.write_text(body)
                with self.assertRaises(ValueError):
                    MultiConfig.load(self.path)

    def test_cli_groups_and_no_snapshot_of_group_env(self) -> None:
        with config_lock(self.path, "serve"):
            before = self.path.read_bytes()
            self.assertEqual(self.cli("group-add", "tools", "--dry-run")[0], 0)
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual(self.cli("group-add", "tools", "--set-env", "TOOL=yes")[0], 0)
            self.assertEqual(self.cli("group-update", "tools", "--allow-network")[0], 0)
            self.assertEqual(self.cli("group-remove", "work")[0], 2)
            self.assertEqual(self.cli("update", "work", "--set-env", "LOCAL=yes")[0], 0)
            raw = tomllib.loads(self.path.read_text())["workspaces"]["work"]
            self.assertEqual(raw["shell_env_set_extra"], {"PROJECT": "yes", "LOCAL": "yes"})
            self.assertEqual(self.cli("update", "work", "--unset-env", "WORK_ONLY")[0], 2)
            self.assertEqual(self.cli("update", "work", "--group", "personal")[0], 0)
            spec = MultiConfig.load(self.path).workspaces["work"]
            self.assertNotIn("WORK_ONLY", spec.shell.set)
            self.assertNotIn(str(self.root / "external"), spec.exec_allow_roots)
            self.assertFalse(spec.allow_network)
            self.assertEqual(self.cli("group-remove", "work")[0], 0)
            self.assertEqual(self.cli("update", "work", "--no-group")[0], 0)
            self.assertIsNone(MultiConfig.load(self.path).workspaces["work"].group)
            code, output = self.cli("list", "--group", "personal")
            self.assertEqual(code, 0)
            self.assertEqual(len(output.splitlines()), 1)
            self.assertIn("group=personal", output)
            self.assertIn("tools", self.cli("groups")[1])

    def test_group_and_preset_independent(self) -> None:
        root = self.root / "new"
        root.mkdir()
        preset = self.root / "presets.toml"
        preset.write_text('[presets.stack.shell_env_set_extra]\nSTACK = "dotnet"\n')
        self.assertEqual(self.cli("add", "new", str(root), "--group", "work", "--preset", "stack")[0], 0)
        spec = MultiConfig.load(self.path).workspaces["new"]
        self.assertEqual(spec.shell.set, {"COMMON": "yes", "WORK_ONLY": "work-only", "STACK": "dotnet"})
        self.assertEqual(spec.group, "work")

    @unittest.skipUnless(shutil.which("git"), "Нужен Git")
    def test_worktree_inherits_group_without_copying_group_env(self) -> None:
        repo = self.root / "work"
        def git(*args: str) -> None:
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
        git("init", "-q")
        git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-qm", "init")
        body = self.body.replace('[workspaces.work.shell_env_set_extra]\nPROJECT = "yes"\n', '')
        body = body.replace('WORK_ONLY = "work-only"\n', 'WORK_ONLY = "work-only"\nCARGO_TARGET_DIR = "/tmp/example-target"\n')
        self.path.write_text(body)
        child = self.root / "child"
        self.assertEqual(self.cli("worktree-add", "work", "child", str(child), "--branch", "feature/group")[0], 0)
        config = MultiConfig.load(self.path)
        spec = config.workspaces["child"]
        self.assertEqual(spec.group, "work")
        self.assertEqual(spec.shell.set["CARGO_TARGET_DIR"], str(child / "target"))
        raw = tomllib.loads(self.path.read_text())["workspaces"]["child"]
        self.assertNotIn("group", raw)
        self.assertEqual(raw["shell_env_set_extra"], {"CARGO_TARGET_DIR": str(child / "target")})
        self.assertEqual(self.cli("update", "child", "--group", "personal")[0], 2)
        self.assertEqual(self.cli("update", "work", "--group", "personal")[0], 0)
        spec = MultiConfig.load(self.path).workspaces["child"]
        self.assertEqual(spec.group, "personal")
        self.assertNotIn("WORK_ONLY", spec.shell.set)
        self.assertFalse(spec.allow_network)
        self.assertFalse(spec.resource_rules)

    @unittest.skipUnless(landlock_abi_version() >= 3, "Нужен Landlock ABI >= 3")
    def test_live_group_policy_and_hot_reload(self) -> None:
        runtime = self.runtime()
        def call(name: str, cmd: str):
            return runtime.call_tool("exec_command", {
                "workspace": name, "cmd": cmd, "yield_time_ms": 1000,
            })
        source = self.root / "external" / "sample.txt"
        self.assertEqual(call("work", f'cat "{source}"')["structuredContent"]["stdout"], "work-only")
        self.assertTrue(call("personal", f'cat "{source}"')["isError"])
        self.assertEqual(call("work", "printenv WORK_ONLY")["structuredContent"]["stdout"].strip(), "work-only")
        self.assertEqual(call("personal", "printenv WORK_ONLY")["structuredContent"]["exit_code"], 1)
        personal = runtime._runtimes["personal"]
        self.assertEqual(self.cli("group-update", "work", "--remove-read-root", str(self.root / "external"),
                                  "--unset-env", "WORK_ONLY")[0], 0)
        self.assertTrue(call("work", f'cat "{source}"')["isError"])
        self.assertEqual(call("work", "printenv WORK_ONLY")["structuredContent"]["exit_code"], 1)
        self.assertIs(runtime._runtimes["personal"], personal)
        rows = runtime.call_tool("list_workspaces", {})["structuredContent"]["workspaces"]
        self.assertEqual([row["group"] for row in rows], ["work", "personal"])
        live = runtime.diagnostics_payload("status")
        with patch("coding_tools_mcp.workspace_admin._live_diagnostics", return_value=live):
            code, output = self.cli("status", "--group", "personal", "--json")
            self.assertEqual(code, 0)
            self.assertEqual([row["name"] for row in json.loads(output)["workspaces"]], ["personal"])
            code, output = self.cli("doctor", "--group", "personal", "--json")
            self.assertEqual(code, 0)
            self.assertEqual([row["workspace"] for row in json.loads(output)["reports"]], ["personal"])

    @unittest.skipUnless(landlock_abi_version() >= 3, "Нужен Landlock ABI >= 3")
    def test_group_reload_waits_only_for_affected_commands(self) -> None:
        runtime = self.runtime()
        started = runtime.call_tool("exec_command", {
            "workspace": "work", "cmd": "sleep 20", "yield_time_ms": 0,
        })["structuredContent"]
        self.assertEqual(started["status"], "running")
        self.assertEqual(self.cli("group-update", "work", "--no-allow-network")[0], 0)
        rows = runtime.call_tool("list_workspaces", {})["structuredContent"]["workspaces"]
        work, personal = rows
        self.assertEqual(work["state"], "draining")
        self.assertNotEqual(personal.get("state"), "draining")
        self.assertTrue(runtime.config.workspaces["work"].allow_network)
        self.assertTrue(runtime.call_tool("exec_command", {
            "workspace": "personal", "cmd": "echo ok", "yield_time_ms": 1000,
        })["structuredContent"]["ok"])
        runtime.call_tool("kill_command", {"command_id": started["command_id"]})
        runtime.call_tool("list_workspaces", {})
        self.assertFalse(runtime.config.workspaces["work"].allow_network)

    @unittest.skipUnless(shutil.which("git") and landlock_abi_version() >= 3, "Нужны Git и Landlock")
    def test_managed_worktree_group_and_shared_target(self) -> None:
        repo = self.root / "work"
        def git(*args: str) -> None:
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
        git("init", "-q")
        git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-qm", "init")
        pool = self.root / "pool"
        pool.mkdir()
        target = repo / "target"
        target.mkdir()
        body = self.body.replace(
            'group = "work"\n[workspaces.work.shell_env_set_extra]',
            f'group = "work"\nworktree_pool = "{pool}"\nmanaged_worktree_git_write = true\n'
            'worktree_target_policy = "shared"\n[workspaces.work.shell_env_set_extra]',
        ).replace('PROJECT = "yes"\n', f'PROJECT = "yes"\nCARGO_TARGET_DIR = "{target}"\n')
        self.path.write_text(body)
        runtime = self.runtime()
        result = runtime.call_tool("worktree_create", {
            "workspace": "work", "name": "task", "branch": "feature/managed-group",
        })
        self.assertFalse(result["isError"], result)
        spec = runtime.config.workspaces["task"]
        self.assertEqual(spec.group, "work")
        self.assertEqual(spec.shell.set["WORK_ONLY"], "work-only")
        self.assertEqual(spec.shell.set["CARGO_TARGET_DIR"], str(target))
        self.assertIn(str(target), spec.exec_write_roots)
        raw = tomllib.loads(self.path.read_text())["workspaces"]["task"]
        self.assertNotIn("group", raw)
        self.assertNotIn("WORK_ONLY", raw["shell_env_set_extra"])
        self.assertFalse(runtime.call_tool("worktree_remove", {"workspace": "task"})["isError"])
