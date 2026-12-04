from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from coding_tools_mcp.multi_workspace import MultiConfig, MultiRuntime
from coding_tools_mcp.server import MCPHandler, RuntimeHTTPServer, RuntimePolicy, ShellEnvPolicy, landlock_abi_version
from coding_tools_mcp.workspace_admin import main
from coding_tools_mcp.workspace_diagnostics import _process_stat, resource_snapshot


class WorkspaceDiagnosticsTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in ("main", "other"):
            (self.root / name).mkdir()
        self.config = self.root / "workspaces.toml"
        self.write_config(8777)
        env = patch.dict(os.environ, {"CODING_TOOLS_MCP_RUNTIME_ROOT": str(self.root / "runtime")})
        env.start()
        self.addCleanup(env.stop)

    def write_config(self, port: int) -> None:
        self.config.write_text(
            f'[server]\nport = {port}\ndefault_workspace = "main"\n'
            f'[workspaces.main]\nroot = "{self.root / "main"}"\n'
            '[workspaces.main.shell_env_set]\nEXAMPLE_SECRET = "not-for-output"\n'
            f'[workspaces.other]\nroot = "{self.root / "other"}"\n',
            encoding="utf-8",
        )

    def test_status_is_lazy_and_does_not_expose_env(self) -> None:
        runtime = MultiRuntime(MultiConfig.load(self.config), RuntimePolicy("safe", ShellEnvPolicy(), False))
        self.addCleanup(runtime.close)
        payload = runtime.diagnostics_payload("status")
        self.assertFalse(runtime._runtimes)
        self.assertEqual([item["state"] for item in payload["workspaces"]], ["idle", "idle"])
        self.assertNotIn("not-for-output", json.dumps(payload))
        self.assertTrue(all(item["policy_current"] for item in payload["workspaces"]))

    @unittest.skipUnless(landlock_abi_version() >= 3, "Нужен Landlock ABI >= 3")
    def test_live_command_and_pending_policy(self) -> None:
        runtime = MultiRuntime(MultiConfig.load(self.config), RuntimePolicy("safe", ShellEnvPolicy(), False))
        self.addCleanup(runtime.close)
        command = runtime.call_tool("exec_command", {
            "workspace": "other", "cmd": "sleep 20 # private-argument", "yield_time_ms": 0,
        })["structuredContent"]
        self.assertEqual(command["status"], "running")
        with self.config.open("a", encoding="utf-8") as stream:
            stream.write('permission_mode = "trusted"\n')
        status = runtime.diagnostics_payload("resources")
        self.assertEqual(status["active_commands"], 1)
        self.assertEqual(status["workspaces"][1]["state"], "draining")
        self.assertFalse(status["workspaces"][1]["policy_current"])
        self.assertTrue(status["workspaces"][0]["policy_current"])
        self.assertEqual(status["commands"][0]["workspace"], "other")
        self.assertNotIn("private-argument", json.dumps(status))
        runtime.call_tool("kill_command", {"command_id": command["command_id"]})

    def test_proc_parser_and_group_accounting(self) -> None:
        proc = self.root / "proc"
        proc.mkdir()
        (proc / "meminfo").write_text("MemTotal: 100 kB\nMemAvailable: 70 kB\nSwapTotal: 20 kB\nSwapFree: 10 kB\n")
        def fake(pid: int, group: int, name: str) -> None:
            fields = ["0"] * 22
            fields[0], fields[2], fields[11], fields[12], fields[21] = "S", str(group), "20", "10", "4"
            path = proc / str(pid)
            path.mkdir()
            (path / "stat").write_text(f"{pid} ({name}) " + " ".join(fields))
        fake(123, 123, "weird ) name")
        fake(124, 123, "cargo")
        fake(125, 125, "other")
        self.assertEqual(_process_stat(proc / "123" / "stat")["comm"], "weird ) name")
        result = resource_snapshot([{"pid": 123, "workspace": "main"}], [str(self.root)], proc=proc)
        self.assertEqual(result["memory"]["ram_available_bytes"], 70 * 1024)
        self.assertEqual(result["commands"][0]["processes"], 2)
        self.assertEqual(result["commands"][0]["build_tools"], ["cargo"])
        self.assertEqual(result["commands"][0]["rss_bytes"], 8 * os.sysconf("SC_PAGE_SIZE"))
        self.assertNotIn("weird", json.dumps(result))

    def test_http_and_cli(self) -> None:
        runtime = MultiRuntime(MultiConfig.load(self.config), RuntimePolicy("safe", ShellEnvPolicy(), False),
                               auth_token="local-test-token")
        server = RuntimeHTTPServer(("127.0.0.1", 0), MCPHandler, runtime)
        self.addCleanup(server.server_close)
        port = server.server_address[1]
        self.write_config(port)
        runtime.config = MultiConfig.load(self.config)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{port}/diagnostics/status"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for headers, code in (({}, 401),
                              ({"Authorization": "Bearer local-test-token", "Origin": "https://example.com"}, 403),
                              ({"Authorization": "Bearer local-test-token", "Host": "example.com"}, 403)):
            with self.subTest(headers=headers):
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    opener.open(urllib.request.Request(url, headers=headers), timeout=5)
                self.assertEqual(raised.exception.code, code)
                raised.exception.close()
        with patch.dict(os.environ, {"CODING_TOOLS_MCP_AUTH_TOKEN": "local-test-token"}):
            for action in ("status", "resources", "doctor"):
                with self.subTest(action=action), contextlib.redirect_stdout(io.StringIO()) as output:
                    code = main(["--config", str(self.config), action, "--json"])
                    result = json.loads(output.getvalue())
                    self.assertIn(code, (0, 2) if action == "doctor" else (0,))
                    self.assertNotIn("not-for-output", output.getvalue())
                    self.assertNotIn("local-test-token", output.getvalue())
                    if action == "doctor":
                        self.assertTrue(result["server_online"])
                        self.assertEqual(len(result["reports"]), 2)
                    else:
                        self.assertTrue(result["ok"])
        self.assertFalse(runtime._runtimes)

    def test_doctor_offline_and_missing_directory(self) -> None:
        with self.config.open("a", encoding="utf-8") as stream:
            stream.write(f'exec_allow_roots = ["{self.root / "missing"}"]\n')
        with patch("coding_tools_mcp.workspace_admin._live_diagnostics", side_effect=ValueError("offline")):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                code = main(["--config", str(self.config), "doctor", "other", "--json"])
        payload = json.loads(output.getvalue())
        self.assertEqual(code, 2)
        self.assertFalse(payload["server_online"])
        self.assertFalse(payload["ok"])
        checks = {item["check"]: item["status"] for item in payload["reports"][0]["checks"]}
        self.assertEqual(checks["read_root"], "error")
        self.assertEqual(checks["active_policy"], "warning")


if __name__ == "__main__":
    unittest.main()
