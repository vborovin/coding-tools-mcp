from __future__ import annotations

import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from coding_tools_mcp.multi_workspace import MultiConfig, MultiRuntime, _result
from coding_tools_mcp.server import (JsonRpcError, RuntimePolicy, ShellEnvPolicy, landlock_abi_version,
                                    server_card_payload, dispatch_rpc)


class MultiWorkspaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = patch.dict(os.environ, {"CODING_TOOLS_MCP_RUNTIME_ROOT": str(self.root / "runtime")})
        env.start()
        self.addCleanup(env.stop)
        self.config = self.root / "workspaces.toml"
        for name in ("a", "b", "c"):
            path = self.root / name
            path.mkdir()
            (path / "sample.txt").write_text(name, encoding="utf-8")
        self.write_config(("a", "b"))
        self.runtime = MultiRuntime(MultiConfig.load(self.config), RuntimePolicy("safe", ShellEnvPolicy(), False))
        self.addCleanup(self.runtime.close)

    def write_config(self, names: tuple[str, ...]) -> None:
        body = '[server]\ndefault_workspace = "a"\n'
        for name in names:
            body += f'\n[workspaces.{name}]\nroot = "{(self.root / name).as_posix()}"\n'
        self.config.write_text(body, encoding="utf-8")

    def test_lazy_catalog_parallel_reads_and_default(self) -> None:
        names = [tool["name"] for tool in self.runtime.list_tools()["tools"]]
        self.assertIn("list_workspaces", names)
        self.assertFalse(self.runtime._runtimes)
        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [
                pool.submit(self.runtime.call_tool, "read_file", {"workspace": name, "path": "sample.txt"})
                for name in ("a", "b")
            ]
            self.assertEqual([call.result()["structuredContent"]["content"].strip() for call in calls], ["a", "b"])
        self.assertEqual(self.runtime.call_tool("read_file", {"path": "sample.txt"})["structuredContent"]["content"].strip(), "a")
        self.assertIsNot(self.runtime._runtimes["a"].command_manager, self.runtime._runtimes["b"].command_manager)

    def test_explicit_extra_and_legacy_override(self) -> None:
        self.config.write_text(
            f'[defaults]\nexec_allow_roots = ["/proc"]\nexec_write_roots = ["{self.root / "cache"}"]\n'
            'shell_env_include_only = ["ONE"]\nshell_env_exclude = ["SECRET"]\n'
            '[defaults.shell_env_set]\nCOMMON = "yes"\nOVERRIDE = "default"\n'
            f'[workspaces.a]\nroot = "{self.root / "a"}"\n'
            'exec_allow_roots_extra = ["/proc", "/sys"]\n'
            f'exec_write_roots_extra = ["{self.root / "other-cache"}"]\n'
            'shell_env_include_only_extra = ["ONE", "TWO"]\nshell_env_exclude_extra = ["TOKEN"]\n'
            '[workspaces.a.shell_env_set_extra]\nOVERRIDE = "local"\nLOCAL = "yes"\n'
            f'[workspaces.b]\nroot = "{self.root / "b"}"\n'
            'exec_allow_roots = []\nexec_write_roots = []\n'
            'shell_env_include_only = []\nshell_env_exclude = []\n'
            '[workspaces.b.shell_env_set]\nLOCAL = "only"\n', encoding="utf-8",
        )
        config = MultiConfig.load(self.config)
        a, b = config.workspaces["a"], config.workspaces["b"]
        self.assertEqual(a.exec_allow_roots, ("/proc", "/sys"))
        self.assertEqual(a.exec_write_roots, (str(self.root / "cache"), str(self.root / "other-cache")))
        self.assertEqual(a.shell.include_only, ("ONE", "TWO"))
        self.assertEqual(a.shell.exclude, ("SECRET", "TOKEN"))
        self.assertEqual(a.shell.set, {"COMMON": "yes", "OVERRIDE": "local", "LOCAL": "yes"})
        self.assertEqual(b.exec_allow_roots, ())
        self.assertEqual(b.exec_write_roots, ())
        self.assertEqual(b.shell.include_only, ())
        self.assertEqual(b.shell.exclude, ())
        self.assertEqual(b.shell.set, {"LOCAL": "only"})

    def test_extra_rejects_conflicting_or_unsafe_policy(self) -> None:
        original = self.config.read_text()
        for suffix in (
            'exec_allow_roots = []\nexec_allow_roots_extra = ["/proc"]\n',
            'exec_allow_roots_extra = "bad"\n',
            'exec_write_roots_extra = ["/"]\n',
            f'exec_write_roots_extra = ["{self.root / "a"}"]\n',
            '[workspaces.b.shell_env_set_extra]\nKEY = 42\n',
            '[defaults]\nexec_allow_roots_extra = ["/proc"]\n',
        ):
            with self.subTest(suffix=suffix):
                self.config.write_text(original + suffix)
                with self.assertRaises(ValueError):
                    MultiConfig.load(self.config)

    @unittest.skipUnless(landlock_abi_version() >= 3, "Нужен Landlock ABI >= 3")
    def test_extra_hot_reload_applies_and_revokes_read_permission(self) -> None:
        external = self.root / "external"
        external.mkdir()
        source = external / "sample.txt"
        source.write_text("external", encoding="utf-8")
        body = (f'[defaults]\nexec_allow_roots = ["{external}"]\n'
                f'[workspaces.a]\nroot = "{self.root / "a"}"\nexec_allow_roots_extra = []\n'
                f'[workspaces.b]\nroot = "{self.root / "b"}"\nexec_allow_roots = []\n')
        self.config.write_text(body)
        args = {"workspace": "a", "cmd": f'cat "{source}"', "yield_time_ms": 1000}
        result = self.runtime.call_tool("exec_command", args)["structuredContent"]
        self.assertEqual(result["stdout"], "external")
        self.assertTrue(self.runtime.call_tool("exec_command", {**args, "workspace": "b"})["isError"])
        self.config.write_text(body.replace(f'["{external}"]', "[]"))
        self.assertTrue(self.runtime.call_tool("exec_command", args)["isError"])

    def test_multi_protocol_catalog_and_card(self) -> None:
        init = dispatch_rpc(self.runtime, {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                       "clientInfo": {"name": "test", "version": "1"}},
        })
        self.assertIn("workspace_context", init["result"]["instructions"])
        result = dispatch_rpc(self.runtime, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {},
        })
        tools = {item["name"]: item for item in result["result"]["tools"]}
        self.assertIn("worktree_create", tools)
        self.assertTrue(tools["workspace_context"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools["worktree_remove"]["annotations"]["destructiveHint"])
        card = server_card_payload(self.runtime)
        self.assertIn("worktree_remove", card["tools"]["readOnlyHintFalse"])
        self.assertIn("workspace_context", card["tools"]["readOnlyHintTrue"])
        self.assertEqual(self.runtime.health_payload(), {"status": "ok", "workspaces": ["a", "b"]})

    def test_hot_add_and_remove(self) -> None:
        before = self.runtime.list_tools()
        self.write_config(("a", "b", "c"))
        listing = self.runtime.call_tool("list_workspaces", {})["structuredContent"]
        self.assertEqual([item["name"] for item in listing["workspaces"]], ["a", "b", "c"])
        self.assertEqual(before, self.runtime.list_tools())
        self.runtime.call_tool("read_file", {"workspace": "b", "path": "sample.txt"})
        self.write_config(("a", "c"))
        listing = self.runtime.call_tool("list_workspaces", {})["structuredContent"]
        self.assertNotIn("b", [item["name"] for item in listing["workspaces"]])
        self.assertNotIn("b", self.runtime._runtimes)
        self.assertTrue((self.root / "b").is_dir())

    def test_busy_removal_is_deferred(self) -> None:
        from unittest.mock import patch
        from threading import Event

        self.runtime.call_tool("read_file", {"workspace": "b", "path": "sample.txt"})
        runtime = self.runtime._runtimes["b"]
        entered, release = Event(), Event()
        original = runtime.call_tool

        def blocked(*args, **kwargs):
            entered.set()
            release.wait(5)
            return original(*args, **kwargs)

        with patch.object(runtime, "call_tool", side_effect=blocked), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.runtime.call_tool, "read_file", {"workspace": "b", "path": "sample.txt"})
            try:
                self.assertTrue(entered.wait(5))
                self.write_config(("a",))
                listing = self.runtime.call_tool("list_workspaces", {})["structuredContent"]
                self.assertTrue(listing["warnings"])
                self.assertIn("b", self.runtime.config.workspaces)
            finally:
                release.set()
            self.assertFalse(future.result()["isError"])
        self.runtime.call_tool("list_workspaces", {})
        self.assertNotIn("b", self.runtime.config.workspaces)

    @unittest.skipUnless(landlock_abi_version() >= 3, "Нужен Landlock ABI >= 3")
    def test_background_command_keeps_workspace_until_poll(self) -> None:
        started = self.runtime.call_tool("exec_command", {
            "workspace": "b", "cmd": "sleep 20", "yield_time_ms": 0, "timeout_ms": 30000,
        })["structuredContent"]
        self.assertEqual(started["status"], "running", started)
        command_id = started["command_id"]
        self.write_config(("a",))
        listing = self.runtime.call_tool("list_workspaces", {})["structuredContent"]
        self.assertTrue(listing["warnings"])
        self.assertEqual(next(item for item in listing["workspaces"] if item["name"] == "b")["state"], "draining")
        denied = self.runtime.call_tool("read_file", {"workspace": "b", "path": "sample.txt"})
        self.assertEqual(denied["structuredContent"]["error"]["code"], "WORKSPACE_DRAINING")
        result = self.runtime.call_tool("kill_command", {"command_id": command_id})["structuredContent"]
        self.assertTrue(result["ok"], result)
        self.runtime.call_tool("list_workspaces", {})
        self.assertNotIn("b", self.runtime.config.workspaces)

    def test_hot_policy_update_recreates_only_changed_runtime(self) -> None:
        for name in ("a", "b"):
            self.runtime.call_tool("read_file", {"workspace": name, "path": "sample.txt"})
        first, second = self.runtime._runtimes["a"], self.runtime._runtimes["b"]
        with self.config.open("a", encoding="utf-8") as stream:
            stream.write('permission_mode = "trusted"\n[workspaces.b.shell_env_set]\nEXAMPLE = "new"\n')
        listing = self.runtime.call_tool("list_workspaces", {})["structuredContent"]
        self.assertNotIn("warnings", listing)
        self.assertIs(self.runtime._runtimes["a"], first)
        self.assertNotIn("b", self.runtime._runtimes)
        self.assertTrue(second._closed)
        self.runtime.call_tool("read_file", {"workspace": "b", "path": "sample.txt"})
        self.assertIsNot(self.runtime._runtimes["b"], second)
        self.assertEqual(self.runtime.config.workspaces["b"].permission_mode, "trusted")
        self.assertEqual(self.runtime.config.workspaces["b"].shell.set["EXAMPLE"], "new")

    def test_busy_policy_update_drains_only_affected_workspaces(self) -> None:
        from threading import Event

        self.runtime.call_tool("read_file", {"workspace": "b", "path": "sample.txt"})
        old = self.runtime._runtimes["b"]
        entered, release = Event(), Event()
        original = old.call_tool

        def blocked(*args, **kwargs):
            entered.set()
            release.wait(5)
            return original(*args, **kwargs)

        with patch.object(old, "call_tool", side_effect=blocked), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.runtime.call_tool, "read_file", {"workspace": "b", "path": "sample.txt"})
            try:
                self.assertTrue(entered.wait(5))
                with self.config.open("a", encoding="utf-8") as stream:
                    stream.write('permission_mode = "trusted"\n')
                listing = self.runtime.call_tool("list_workspaces", {})["structuredContent"]
                self.assertEqual(listing["workspaces"][1]["pending_action"], "update")
                self.assertEqual(self.runtime.config.workspaces["b"].permission_mode, "safe")
                self.assertFalse(old._closed)
                denied = self.runtime.call_tool("read_file", {"workspace": "b", "path": "sample.txt"})
                self.assertEqual(denied["structuredContent"]["error"]["code"], "WORKSPACE_DRAINING")
                self.assertFalse(self.runtime.call_tool("read_file", {"workspace": "a", "path": "sample.txt"})["isError"])
            finally:
                release.set()
            self.assertFalse(future.result()["isError"])
        self.runtime.call_tool("list_workspaces", {})
        self.assertTrue(old._closed)
        self.assertEqual(self.runtime.config.workspaces["b"].permission_mode, "trusted")

    @unittest.skipUnless(landlock_abi_version() >= 3, "Нужен Landlock ABI >= 3")
    def test_hot_update_preserves_final_poll(self) -> None:
        started = self.runtime.call_tool("exec_command", {
            "workspace": "b", "cmd": "sleep 0.2; echo final", "yield_time_ms": 0,
        })["structuredContent"]
        self.assertEqual(started["status"], "running")
        old = self.runtime._runtimes["b"]
        with self.config.open("a", encoding="utf-8") as stream:
            stream.write('permission_mode = "trusted"\n')
        # Дождаться выхода процесса, но еще не получать результат через MCP.
        with old.commands_lock:
            command = next(iter(old.commands.values()))
        command.process.wait(timeout=5)
        listing = self.runtime.call_tool("list_workspaces", {})["structuredContent"]
        self.assertEqual(listing["workspaces"][1]["pending_action"], "update")
        final = self.runtime.call_tool("write_stdin", {
            "command_id": started["command_id"], "chars": "", "yield_time_ms": 1000,
        })["structuredContent"]
        self.assertEqual(final["exit_code"], 0, final)
        self.assertIn("final", final["stdout"])
        self.runtime.call_tool("list_workspaces", {})
        self.assertTrue(old._closed)
        self.assertEqual(self.runtime.config.workspaces["b"].permission_mode, "trusted")

    def test_hot_update_keeps_root_identity_and_rejects_rebinding(self) -> None:
        self.runtime.call_tool("read_file", {"workspace": "b", "path": "sample.txt"})
        original = self.config.read_text(encoding="utf-8")
        self.config.write_text(original.replace(str(self.root / "b"), str(self.root / "c")), encoding="utf-8")
        listing = self.runtime.call_tool("list_workspaces", {})["structuredContent"]
        self.assertIn("перезапуска", listing["warnings"][0])
        self.assertEqual(self.runtime.config.workspaces["b"].root, self.root / "b")
        self.config.write_text(original + 'permission_mode = "trusted"\n', encoding="utf-8")
        self.runtime.call_tool("list_workspaces", {})
        (self.root / "b").rename(self.root / "old-b")
        (self.root / "b").mkdir()
        (self.root / "b" / "sample.txt").write_text("replacement", encoding="utf-8")
        denied = self.runtime.call_tool("read_file", {"workspace": "b", "path": "sample.txt"})
        self.assertEqual(denied["structuredContent"]["error"]["code"], "WORKSPACE_UNAVAILABLE")

    @unittest.skipUnless(landlock_abi_version() >= 3, "Нужен Landlock ABI >= 3")
    def test_hot_update_changes_real_command_access(self) -> None:
        external = self.root / "external"
        external.mkdir()
        file = external / "sample.txt"
        file.write_text("external-data", encoding="utf-8")
        original = self.config.read_text(encoding="utf-8")
        args = {"workspace": "b", "cmd": f'cat "{file}"', "yield_time_ms": 1000}
        denied = self.runtime.call_tool("exec_command", args)
        self.assertTrue(denied["isError"], denied)
        self.config.write_text(original + f'exec_allow_roots = ["{external}"]\n', encoding="utf-8")
        allowed = self.runtime.call_tool("exec_command", args)["structuredContent"]
        self.assertEqual(allowed["exit_code"], 0, allowed)
        self.assertEqual(allowed["stdout"], "external-data")
        self.config.write_text(original, encoding="utf-8")
        denied = self.runtime.call_tool("exec_command", args)
        self.assertTrue(denied["isError"], denied)
        self.assertEqual(denied["structuredContent"]["error"]["code"], "PERMISSION_REQUIRED")

    @unittest.skipUnless(landlock_abi_version() >= 3, "Нужен Landlock ABI >= 3")
    def test_unobserved_output_does_not_block_reload_indefinitely(self) -> None:
        started = self.runtime.call_tool("exec_command", {
            "workspace": "b", "cmd": "sleep 0.1", "yield_time_ms": 0,
        })["structuredContent"]
        self.assertEqual(started["status"], "running")
        old = self.runtime._runtimes["b"]
        with old.commands_lock:
            command = next(iter(old.commands.values()))
        command.process.wait(timeout=5)
        with self.config.open("a", encoding="utf-8") as stream:
            stream.write('permission_mode = "trusted"\n')
        self.runtime.call_tool("list_workspaces", {})
        self.assertFalse(old._closed)
        with patch("coding_tools_mcp.multi_workspace.RELOAD_OUTPUT_GRACE_SECONDS", 0):
            self.runtime.call_tool("list_workspaces", {})
        self.assertTrue(old._closed)
        self.assertEqual(self.runtime.config.workspaces["b"].permission_mode, "trusted")

    def test_context_is_fresh_and_scoped(self) -> None:
        (self.root / "a" / "AGENTS.md").write_text("only-a", encoding="utf-8")
        (self.root / "b" / "AGENTS.md").write_text("only-b", encoding="utf-8")
        result = self.runtime.call_tool("workspace_context", {"workspace": "b"})["structuredContent"]
        self.assertIn("only-b", result["summary"])
        self.assertNotIn("only-a", result["summary"])
        (self.root / "b" / "AGENTS.md").write_text("updated-b", encoding="utf-8")
        result = self.runtime.call_tool("workspace_context", {"workspace": "b"})["structuredContent"]
        self.assertIn("updated-b", result["summary"])

    def test_unavailable_workspace_does_not_break_other(self) -> None:
        (self.root / "b").rename(self.root / "missing")
        bad = self.runtime.call_tool("read_file", {"workspace": "b", "path": "sample.txt"})
        self.assertTrue(bad["isError"])
        good = self.runtime.call_tool("read_file", {"workspace": "a", "path": "sample.txt"})
        self.assertFalse(good["isError"])

    def test_command_route_conflict(self) -> None:
        with self.assertRaises(JsonRpcError):
            self.runtime.call_tool("write_stdin", {"workspace": "a", "command_id": "mws~b~123"})

    def test_output_is_not_rewritten(self) -> None:
        result = {"structuredContent": {
            "command_id": "123", "stdout": "123",
            "output_refs": {"stdout": "command:123:stdout"},
            "next_action": {"tool": "read_output", "arguments": {"output_ref": "command:123:stdout"}},
        }, "content": [], "isError": False}
        payload = _result("exec_command", result, "b")["structuredContent"]
        self.assertEqual(payload["command_id"], "mws~b~123")
        self.assertEqual(payload["stdout"], "123")
        self.assertEqual(payload["output_refs"]["stdout"], "command:mws~b~123:stdout")
        self.assertEqual(payload["next_action"]["arguments"]["workspace"], "b")

    def test_external_write_root_cannot_be_another_workspace(self) -> None:
        with self.config.open("a", encoding="utf-8") as stream:
            stream.write(f'exec_write_roots = ["{(self.root / "a").as_posix()}"]\n')
        with self.assertRaises(ValueError):
            MultiConfig.load(self.config)

    def test_explicit_cross_workspace_write_is_narrow(self) -> None:
        target = self.root / "a" / "build"
        target.mkdir()
        with self.config.open("a", encoding="utf-8") as stream:
            stream.write(f'allow_cross_workspace_write = true\nexec_write_roots = ["{target.as_posix()}"]\n')
        config = MultiConfig.load(self.config)
        self.assertEqual(config.workspaces["b"].exec_write_roots, (str(target),))
        with self.assertRaises(ValueError):
            self._reject_full_root()

    def _reject_full_root(self) -> None:
        text = self.config.read_text(encoding="utf-8").replace(
            (self.root / "a" / "build").as_posix(), (self.root / "a").as_posix()
        )
        self.config.write_text(text, encoding="utf-8")
        MultiConfig.load(self.config)