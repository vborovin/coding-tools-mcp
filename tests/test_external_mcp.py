"""Регрессионные проверки внешнего MCP-шлюза без запуска реального BB."""

from __future__ import annotations

import json
import io
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from coding_tools_mcp.external_mcp import (
    ExternalConnection, ExternalRegistry, ExternalSpec, external_tool_definitions,
    parse_external,
)
from coding_tools_mcp.multi_workspace import MultiConfig, MultiRuntime
from coding_tools_mcp.server import RuntimePolicy, ShellEnvPolicy, dispatch_rpc


class FakeConnection:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def invoke(self, method: str, params: dict) -> dict:
        self.calls.append((method, params))
        if method == "tools/list":
            if params.get("cursor"):
                return {"tools": [{
                    "name": "mutate", "inputSchema": {"type": "object"},
                    "annotations": {"readOnlyHint": False},
                }]}
            return {"tools": [{
                "name": "read", "description": "Чтение",
                "inputSchema": {"type": "object", "properties": {
                    "n": {"type": "integer", "minimum": 1},
                }, "required": ["n"], "additionalProperties": False},
                "annotations": {"readOnlyHint": True},
            }], "nextCursor": "next"}
        if method == "tools/call":
            return {"content": [{"type": "text", "text": "OK"},
                                {"type": "image", "data": "aGVsbG8=", "mimeType": "image/png"}],
                    "structuredContent": {"value": 42}, "isError": False}
        raise AssertionError(method)


class ExternalMCPTests(unittest.TestCase):
    def setUp(self) -> None:
        self.spec = ExternalSpec(
            "http://127.0.0.1:38886/mcp", "BB", None, "", 10,
            frozenset({"read"}), frozenset({"mutate"}),
        )
        self.registry = ExternalRegistry({"bb": self.spec})
        self.fake = FakeConnection()
        self.registry.connections["bb"] = self.fake

    def test_fixed_tools_and_readonly_annotations(self) -> None:
        names = {item["name"]: item for item in external_tool_definitions()}
        self.assertEqual(len(names), 5)
        self.assertTrue(names["mcp_read_tool"]["annotations"]["readOnlyHint"])
        self.assertFalse(names["mcp_call_tool"]["annotations"]["readOnlyHint"])

    def test_policy_default_deny_and_readonly(self) -> None:
        catalog = self.registry.execute("mcp_list_tools", {"server": "bb"})
        self.assertFalse(catalog["isError"])
        self.assertEqual({x["name"] for x in catalog["structuredContent"]["tools"]}, {"read", "mutate"})
        self.assertTrue(self.registry.execute("mcp_read_tool", {
            "server": "bb", "tool": "mutate",
        })["isError"])
        self.assertTrue(self.registry.execute("mcp_call_tool", {
            "server": "bb", "tool": "read",
        })["isError"])
        self.assertTrue(self.registry.execute("mcp_read_tool", {
            "server": "bb", "tool": "read", "arguments": {"n": 0},
        })["isError"])
        self.assertFalse(any(method == "tools/call" for method, _ in self.fake.calls))

    def test_read_and_mutating_calls_preserve_result(self) -> None:
        result = self.registry.execute("mcp_read_tool", {
            "server": "bb", "tool": "read", "arguments": {"n": 1},
        })
        self.assertEqual(result["structuredContent"]["value"], 42)
        self.assertEqual(result["content"][1]["type"], "image")
        self.assertFalse(result["isError"])
        result = self.registry.execute("mcp_call_tool", {
            "server": "bb", "tool": "mutate", "arguments": {},
        })
        self.assertFalse(result["isError"])
        self.assertEqual(sum(method == "tools/call" for method, _ in self.fake.calls), 2)

    def test_json_arguments_fallback_and_exclusive_inputs(self) -> None:
        result = self.registry.execute("mcp_read_tool", {
            "server": "bb", "tool": "read", "arguments_json": '{"n": 2}',
        })
        self.assertFalse(result["isError"])
        self.assertEqual(self.fake.calls[-1][1]["arguments"], {"n": 2})
        denied = self.registry.execute("mcp_read_tool", {
            "server": "bb", "tool": "read",
            "arguments": {"n": 1}, "arguments_json": '{"n": 2}',
        })
        self.assertTrue(denied["isError"])

    def test_discovery_works_without_call_permissions(self) -> None:
        self.registry.update({"bb": ExternalSpec(self.spec.url, "", None, "", 10,
                                                frozenset(), frozenset())})
        self.registry.connections["bb"] = self.fake
        result = self.registry.execute("mcp_list_tools", {"server": "bb"})
        self.assertFalse(result["isError"])
        self.assertEqual({tool["name"] for tool in result["structuredContent"]["tools"]},
                         {"read", "mutate"})
        self.assertTrue(self.registry.execute("mcp_describe_tool", {
            "server": "bb", "tool": "read",
        })["structuredContent"]["ok"])
        self.assertTrue(self.registry.execute("mcp_read_tool", {
            "server": "bb", "tool": "read", "arguments": {"n": 2},
        })["isError"])

    def test_config_validation(self) -> None:
        base = {"bb": {"url": self.spec.url, "policy": {
            "read_allow": ["read"], "call_allow": ["mutate"],
        }}}
        self.assertEqual(parse_external(base)["bb"].read_allow, {"read"})
        for url in ("http://example.org/mcp", "https://127.0.0.1/mcp",
                    "http://127.0.0.1:80@evil.org/mcp",
                    "http://localhost:38886/mcp", "http://127.0.0.1:38886/mcp?token=secret"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                parse_external({"bb": {"url": url}})
        with self.assertRaises(ValueError):
            parse_external({"bb": {"url": self.spec.url, "policy": {"default": "allow"}}})

    def test_reload_revokes_connection(self) -> None:
        self.registry.update({})
        self.assertTrue(self.fake.closed)
        self.assertTrue(self.registry.execute("mcp_list_tools", {"server": "bb"})["isError"])

    def test_token_is_read_from_file_per_request(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "token"
            path.write_text("abc", encoding="utf-8")
            spec = ExternalSpec(self.spec.url, "", path, "bbl_", 10,
                                frozenset(), frozenset())
            conn = ExternalConnection(spec)
            headers = []
            class Response:
                headers = Message()
                headers["Content-Type"] = "application/json"
                def __enter__(self): return self
                def __exit__(self, *_): return None
                def read(self, _): return b'{"jsonrpc":"2.0","id":1,"result":{}}'
            def send(req, timeout):
                headers.append(req.get_header("Authorization"))
                return Response()
            with patch.object(conn.opener, "open", side_effect=send):
                conn._request("ping", {})
            self.assertEqual(headers, ["Bearer bbl_abc"])

    def test_sse_response_preserves_session_and_matches_id(self) -> None:
        connection = ExternalConnection(self.spec)
        class Response:
            headers = Message()
            headers["Content-Type"] = "text/event-stream"
            headers["Mcp-Session-Id"] = "session-1"
            def __init__(self):
                self.body = io.BytesIO(
                    b'data: {"jsonrpc":"2.0","id":999,"result":{"wrong":true}}\n\n'
                    b'data: {"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n\n'
                )
            def __enter__(self): return self
            def __exit__(self, *_): return None
            def readline(self, limit): return self.body.readline(limit)
        with patch.object(connection.opener, "open", return_value=Response()):
            result = connection._request("ping", {})
        self.assertEqual(result, {"ok": True})
        self.assertEqual(connection.session_id, "session-1")

    def test_multi_runtime_catalog_and_hot_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "repo"
            workspace.mkdir()
            config = root / "config.toml"
            base = f'[server]\ndefault_workspace = "repo"\n[workspaces.repo]\nroot = "{workspace}"\n'
            config.write_text(base + '[mcp_servers.bb]\nurl = "http://127.0.0.1:38886/mcp"\n')
            with patch.dict("os.environ", {"CODING_TOOLS_MCP_RUNTIME_ROOT": str(root / "runtime")}):
                runtime = MultiRuntime(MultiConfig.load(config), RuntimePolicy(
                    "safe", ShellEnvPolicy(), False,
                ))
                try:
                    names = {tool["name"] for tool in runtime.list_tools()["tools"]}
                    self.assertTrue(set(x["name"] for x in external_tool_definitions()) <= names)
                    result = runtime.call_tool("mcp_list_servers", {})
                    self.assertEqual([x["name"] for x in result["structuredContent"]["servers"]], ["bb"])
                    rpc = dispatch_rpc(runtime, {
                        "jsonrpc": "2.0", "id": 13, "method": "tools/call",
                        "params": {"name": "mcp_list_servers", "arguments": {}},
                    })
                    self.assertEqual(rpc["result"]["structuredContent"]["servers"][0]["name"], "bb")
                    config.write_text(base)
                    result = runtime.call_tool("mcp_list_servers", {})
                    self.assertEqual(result["structuredContent"]["servers"], [])
                    self.assertIn("read_file", {x["name"] for x in runtime.list_tools()["tools"]})
                finally:
                    runtime.close()

    def test_failed_call_does_not_repeat_and_resets_session(self) -> None:
        conn = ExternalConnection(self.spec)
        calls = []

        def fake_request(method, params, *, notification=False):
            calls.append(method)
            if method == "initialize":
                return {"protocolVersion": "2025-11-25"}
            if method == "tools/call":
                raise TimeoutError("Lost response")
            return None

        with patch.object(conn, "_request", side_effect=fake_request):
            with self.assertRaises(TimeoutError):
                conn.invoke("tools/call", {"name": "mutate"})
            self.assertFalse(conn.ready)
            self.assertIsNone(conn.session_id)
        self.assertEqual(calls, ["initialize", "notifications/initialized", "tools/call"])

    def test_remote_schema_reference_cannot_fetch_url(self) -> None:
        original = self.fake.invoke
        def fake_invoke(method, params):
            if method == "tools/list":
                return {"tools": [{"name": "read",
                     "annotations": {"readOnlyHint": True},
                     "inputSchema": {"type": "object", "properties": {
                         "foo": {"$ref": "http://127.0.0.1:9999/schema.json"},
                     }}}]}
            return original(method, params)
        self.fake.invoke = fake_invoke
        result = self.registry.execute("mcp_read_tool", {
            "server": "bb", "tool": "read", "arguments": {"foo": 1},
        })
        self.assertTrue(result["isError"])


if __name__ == "__main__":
    unittest.main()
