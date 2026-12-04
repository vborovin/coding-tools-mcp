from __future__ import annotations

import os
import shlex
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from coding_tools_mcp import server as server_module
from coding_tools_mcp.server import Runtime, ToolFailure


ENV = "CODING_TOOLS_MCP_EXEC_ALLOW_ROOTS"


@unittest.skipUnless(sys.platform == "linux", "Landlock requires Linux")
class ExecReadRootsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.workspace = base / "workspace"
        self.readonly = base / "readonly"
        self.sibling = base / "readonly-other"
        for directory in (self.workspace, self.readonly, self.sibling):
            directory.mkdir()
        self.source = self.readonly / "source.txt"
        self.source.write_text("test data\n", encoding="utf-8")
        self.secret = self.sibling / "source.txt"
        self.secret.write_text("outside\n", encoding="utf-8")
        self.env = patch.dict(os.environ, {
            ENV: str(self.readonly),
            "CODING_TOOLS_MCP_EXEC_WRITE_ROOTS": "",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.runtime = Runtime(self.workspace)
        self.addCleanup(self.runtime.close)

    def test_read_only_commands_and_pipes(self) -> None:
        source = shlex.quote(str(self.source))
        for command in (
            f"cat {source}", f"head -n 1 {source}", f"tail {source}",
            f"stat {source}", f"wc -l {source}", f"ls {source}",
            f"grep test {source}", f"cat {source} | head -n 1",
            f"cat {source} > local.txt",
        ):
            with self.subTest(command=command):
                self.assertTrue(self.runtime._check_command_policy(command, {}))

    def test_write_and_non_read_commands_still_blocked(self) -> None:
        source = shlex.quote(str(self.source))
        for command in (
            f"touch {source}", f"rm {source}", f"cp local.txt {source}",
            f"mv {source} local.txt", f"sed -i s/a/b/ {source}",
            f"echo x > {source}", f"cat {source} > {source}",
            f"cat {source} && touch {source}", f"cat local.txt < {source}",
        ):
            with self.subTest(command=command), self.assertRaises(ToolFailure) as raised:
                self.runtime._check_command_policy(command, {})
            self.assertEqual(raised.exception.code, "PERMISSION_REQUIRED")

    def test_unconfigured_and_symlink_paths_blocked(self) -> None:
        link = self.readonly / "escape"
        link.symlink_to(self.secret)
        local_link = self.workspace / "external"
        local_link.symlink_to(self.source)
        internal_link = self.readonly / "internal"
        internal_link.symlink_to(self.source)
        self.assertTrue(self.runtime._check_command_policy(f"cat {internal_link}", {}))
        for path in (self.secret, link, "./" + local_link.name,
                     self.readonly / ".." / self.sibling.name / self.secret.name,
                     self.readonly / "missing"):
            with self.subTest(path=path):
                with self.assertRaises(ToolFailure) as raised:
                    self.runtime._check_command_policy(f"cat {shlex.quote(str(path))}", {})
                self.assertEqual(raised.exception.code, "PERMISSION_REQUIRED")
        with self.assertRaises(ToolFailure):
            self.runtime.workspace.resolve_existing(str(self.source))

    def test_workspace_config_overrides_environment(self) -> None:
        runtime = Runtime(self.workspace, exec_allow_roots=())
        try:
            with self.assertRaises(ToolFailure):
                runtime._check_command_policy(f"cat {self.source}", {})
        finally:
            runtime.close()
        runtime = Runtime(self.workspace, exec_allow_roots=(str(self.sibling),))
        try:
            self.assertTrue(runtime._check_command_policy(f"cat {self.secret}", {}))
            with self.assertRaises(ToolFailure):
                runtime._check_command_policy(f"cat {self.source}", {})
        finally:
            runtime.close()

    def test_external_read_fails_closed(self) -> None:
        cmd = f"cat {self.source}"
        with patch.object(server_module, "landlock_abi_version", return_value=2), patch.object(
            server_module, "spawn_process"
        ) as spawn:
            with self.assertRaises(ToolFailure) as raised:
                self.runtime.exec_command({"cmd": cmd})
            self.assertEqual(raised.exception.code, "SANDBOX_UNAVAILABLE")
            spawn.assert_not_called()
        with patch.object(server_module, "landlock_abi_version", return_value=3), patch.object(
            server_module, "open_landlock_ruleset",
            side_effect=ToolFailure("SANDBOX_UNAVAILABLE", "test failure", category="security"),
        ), patch.object(server_module, "spawn_process") as spawn:
            with self.assertRaises(ToolFailure) as raised:
                self.runtime.exec_command({"cmd": cmd})
            self.assertEqual(raised.exception.code, "SANDBOX_UNAVAILABLE")
            spawn.assert_not_called()

    def test_real_landlock_read_and_denied_write(self) -> None:
        status = server_module.landlock_status_payload()
        if not status["available"] or status["abi_version"] < 3:
            self.skipTest("Landlock ABI 3 or newer is required")
        result = self.runtime.exec_command({"cmd": f"cat {shlex.quote(str(self.source))}"})
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(result["stdout"], "test data\n")
        # Проверка реальных ограничений ядра, а не только парсера аргументов.
        probe = self.workspace / "probe.py"
        probe.write_text(
            "from pathlib import Path\n"
            f"path = Path({str(self.source)!r})\n"
            "try:\n"
            "    path.write_text('changed')\n"
            "except PermissionError:\n"
            "    print('denied')\n"
            "else:\n"
            "    raise SystemExit(1)\n",
            encoding="utf-8",
        )
        result = self.runtime.exec_command({"cmd": "python3 probe.py"})
        self.assertEqual(result["exit_code"], 0, result)
        self.assertIn("denied", result["stdout"])
        self.assertEqual(self.source.read_text(encoding="utf-8"), "test data\n")


if __name__ == "__main__":
    unittest.main()
