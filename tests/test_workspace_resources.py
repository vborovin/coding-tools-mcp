from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from coding_tools_mcp.multi_workspace import MultiConfig, MultiRuntime
from coding_tools_mcp.server import RuntimePolicy, ShellEnvPolicy, landlock_abi_version
from coding_tools_mcp.workspace_admin import main


class ResourceTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, {"CODING_TOOLS_MCP_RUNTIME_ROOT": str(self.root / "runtime")})
        env.start()
        self.addCleanup(env.stop)
        for name in ("a", "b", "c"):
            (self.root / name).mkdir()
        self.path = self.root / "workspaces.toml"
        self.write_config()

    def write_config(self, limit: int = 2) -> None:
        self.path.write_text(
            f'[server]\ndefault_workspace = "a"\n[resources.heavy]\nlimit = {limit}\n'
            '[resources.project]\nlimit = 1\n'
            f'[workspaces.a]\nroot = "{self.root / "a"}"\n'
            '[workspaces.a.resource_rules]\nheavy = ["sleep"]\nproject = ["sleep"]\n'
            f'[workspaces.b]\nroot = "{self.root / "b"}"\n'
            '[workspaces.b.resource_rules]\nheavy = ["sleep"]\nproject = ["sleep"]\n'
            f'[workspaces.c]\nroot = "{self.root / "c"}"\n'
            '[workspaces.c.resource_rules]\nheavy = ["sleep"]\n',
            encoding="utf-8",
        )

    def runtime(self) -> MultiRuntime:
        runtime = MultiRuntime(MultiConfig.load(self.path), RuntimePolicy("safe", ShellEnvPolicy(), False))
        self.addCleanup(runtime.close)
        return runtime

    def run_command(self, runtime: MultiRuntime, workspace: str, cmd: str, **kwargs):
        return runtime.call_tool("exec_command", {
            "workspace": workspace, "cmd": cmd, "yield_time_ms": 0, **kwargs,
        })["structuredContent"]

    def test_invalid_resource_configuration(self) -> None:
        original = self.path.read_text()
        for bad in (original.replace("limit = 2", "limit = 0"),
                    original.replace('heavy = ["sleep"]', 'unknown = ["sleep"]'),
                    original.replace('heavy = ["sleep"]', 'heavy = ["["]'),
                    original.replace("limit = 2", "limit = true")):
            self.path.write_text(bad)
            with self.assertRaises(ValueError):
                MultiConfig.load(self.path)

    def test_existing_worktree_inherits_parent_rules(self) -> None:
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(f'\n[workspaces.child]\nroot = "{self.root / "child"}"\n'
                         'worktree_parent = "a"\n[workspaces.child.resource_rules]\nheavy = ["build"]\n')
        config = MultiConfig.load(self.path)
        self.assertEqual(config.workspaces["child"].resource_rules,
                         {"heavy": ("sleep", "build"), "project": ("sleep",)})

    def test_cli_resource_configuration(self) -> None:
        def cli(*args: str) -> int:
            return main(["--config", str(self.path), *args])
        before = self.path.read_bytes()
        self.assertEqual(cli("resource-limit", "ue", "1", "--dry-run"), 0)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(cli("resource-limit", "ue", "1"), 0)
        self.assertEqual(cli("update", "a", "--resource-rule", r"ue=UnrealBuildTool|Build\.sh"), 0)
        config = MultiConfig.load(self.path)
        self.assertEqual(config.resources["ue"], 1)
        self.assertEqual(config.workspaces["a"].resource_rules["ue"], (r"UnrealBuildTool|Build\.sh",))
        self.assertIn("project", config.workspaces["a"].resource_rules)
        self.assertEqual(cli("update", "a", "--remove-resource-rule", "ue"), 0)
        self.assertNotIn("ue", MultiConfig.load(self.path).workspaces["a"].resource_rules)
        self.assertEqual(cli("resource-limit", "ue", "0"), 2)

    @unittest.skipUnless(landlock_abi_version() >= 3 and shutil.which("git"), "Нужны Landlock и Git")
    def test_real_worktree_shares_parent_resource(self) -> None:
        parent = self.root / "a"
        def git(*args: str) -> None:
            subprocess.run(["git", "-C", str(parent), *args], check=True, capture_output=True)
        git("init", "-q")
        git("-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--allow-empty", "-qm", "init")
        child = self.root / "child"
        self.assertEqual(main(["--config", str(self.path), "worktree-add", "a", "child",
                               str(child), "--branch", "task/child"]), 0)
        runtime = self.runtime()
        started = self.run_command(runtime, "child", "sleep 20")
        self.assertEqual(started["status"], "running", started)
        self.assertEqual(self.run_command(runtime, "a", "sleep 0.1")["error"]["code"], "RESOURCE_BUSY")
        self.assertEqual(main(["--config", str(self.path), "update", "a",
                               "--resource-rule", "project=echo"]), 0)
        # Изменение родительских правил затрагивает и уже созданного потомка.
        listing = runtime.call_tool("list_workspaces", {})["structuredContent"]
        rows = {item["name"]: item for item in listing["workspaces"]}
        self.assertEqual(rows["child"]["state"], "draining")
        self.assertEqual(rows["a"]["state"], "draining")
        runtime.call_tool("kill_command", {"command_id": started["command_id"]})
        runtime.call_tool("list_workspaces", {})
        self.assertIn("echo", runtime.config.workspaces["child"].resource_rules["project"])
        self.assertEqual(self.run_command(runtime, "child", "echo ok", yield_time_ms=1000)["exit_code"], 0)

    @unittest.skipUnless(landlock_abi_version() >= 3, "Нужен Landlock ABI >= 3")
    def test_atomic_limits_across_workspaces_and_kill_release(self) -> None:
        runtime = self.runtime()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda name: self.run_command(runtime, name, "sleep 20"), ("a", "b")))
        running = [item for item in results if item.get("status") == "running"]
        blocked = [item for item in results if item.get("error", {}).get("code") == "RESOURCE_BUSY"]
        self.assertEqual(len(running), 1, results)
        self.assertEqual(len(blocked), 1, results)
        self.assertEqual(blocked[0]["error"]["details"]["resources"][0]["name"], "project")
        # Не занять heavy при отказе по project.
        other = self.run_command(runtime, "c", "sleep 20")
        self.assertEqual(other["status"], "running", other)
        payload = runtime.diagnostics_payload("status")
        status = {item["name"]: item for item in payload["resources"]}
        self.assertEqual(status["heavy"]["used"], 2)
        self.assertEqual(status["project"]["used"], 1)
        self.assertEqual(self.run_command(runtime, "c", "sleep 20")["error"]["code"], "RESOURCE_BUSY")
        # Обычные команды не занимают сборочный ресурс.
        plain = self.run_command(runtime, "b", "echo ok", timeout_ms=1000)
        self.assertTrue(plain["ok"], plain)
        for command in [running[0], other]:
            runtime.call_tool("kill_command", {"command_id": command["command_id"]})
        self.assertTrue(all(item["used"] == 0 for item in runtime.diagnostics_payload("status")["resources"]))

    @unittest.skipUnless(landlock_abi_version() >= 3, "Нужен Landlock ABI >= 3")
    def test_completion_and_timeout_release_without_poll(self) -> None:
        runtime = self.runtime()
        for cmd, timeout in (("sleep 0.1", 5000), ("sleep 20", 100)):
            result = self.run_command(runtime, "a", cmd, timeout_ms=timeout)
            self.assertEqual(result["status"], "running", result)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                status = runtime.diagnostics_payload("status")["resources"]
                if all(item["used"] == 0 for item in status):
                    break
                time.sleep(0.02)
            self.assertTrue(all(item["used"] == 0 for item in status), status)
        result = self.run_command(runtime, "b", "sleep 0.1")
        self.assertTrue(result["ok"], result)

    @unittest.skipUnless(landlock_abi_version() >= 3, "Нужен Landlock ABI >= 3")
    def test_surviving_process_group_holds_resource(self) -> None:
        runtime = self.runtime()
        result = self.run_command(runtime, "a", "sleep 1.5 &", yield_time_ms=1000)
        self.assertEqual(result["exit_code"], 0, result)
        status = runtime.diagnostics_payload("status")["resources"]
        self.assertEqual(status[1]["owners"][0]["state"], "children_running")
        self.assertEqual(self.run_command(runtime, "b", "sleep 0.1")["error"]["code"], "RESOURCE_BUSY")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if all(item["used"] == 0 for item in runtime.diagnostics_payload("status")["resources"]):
                break
            time.sleep(0.05)
        self.assertTrue(all(item["used"] == 0 for item in runtime.diagnostics_payload("status")["resources"]))

    @unittest.skipUnless(landlock_abi_version() >= 3, "Нужен Landlock ABI >= 3")
    def test_failed_spawn_and_policy_rejection_release(self) -> None:
        runtime = self.runtime()
        with patch("coding_tools_mcp.server.spawn_process", side_effect=OSError("test spawn error")):
            result = self.run_command(runtime, "a", "sleep 20")
            self.assertFalse(result["ok"])
        self.assertTrue(all(item["used"] == 0 for item in runtime.diagnostics_payload("status")["resources"]))
        result = self.run_command(runtime, "a", "cat /not-allowed/test.txt # sleep")
        self.assertFalse(result["ok"])
        self.assertTrue(all(item["used"] == 0 for item in runtime.diagnostics_payload("status")["resources"]))

    @unittest.skipUnless(landlock_abi_version() >= 3, "Нужен Landlock ABI >= 3")
    def test_limit_hot_reload_does_not_interrupt_running_command(self) -> None:
        runtime = self.runtime()
        started = self.run_command(runtime, "a", "sleep 20")
        self.assertEqual(started["status"], "running")
        self.write_config(limit=1)
        blocked = self.run_command(runtime, "c", "sleep 20")
        self.assertEqual(blocked["error"]["code"], "RESOURCE_BUSY")
        self.assertEqual(runtime.diagnostics_payload("status")["resources"][0]["limit"], 1)
        self.write_config(limit=2)
        other = self.run_command(runtime, "c", "sleep 20")
        self.assertEqual(other["status"], "running")
        for command in (started, other):
            runtime.call_tool("kill_command", {"command_id": command["command_id"]})


if __name__ == "__main__":
    unittest.main()
