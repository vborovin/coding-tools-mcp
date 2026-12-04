from __future__ import annotations

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from coding_tools_mcp.multi_workspace import MultiConfig, MultiRuntime, _result
from coding_tools_mcp.server import JsonRpcError, RuntimePolicy, ShellEnvPolicy


class MultiWorkspaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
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

    def test_hot_add_and_reject_removal(self) -> None:
        before = self.runtime.list_tools()
        self.write_config(("a", "b", "c"))
        listing = self.runtime.call_tool("list_workspaces", {})["structuredContent"]
        self.assertEqual([item["name"] for item in listing["workspaces"]], ["a", "b", "c"])
        self.assertEqual(before, self.runtime.list_tools())
        self.write_config(("a", "c"))
        listing = self.runtime.call_tool("list_workspaces", {})["structuredContent"]
        self.assertTrue(listing["warnings"])
        self.assertIn("b", [item["name"] for item in listing["workspaces"]])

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
