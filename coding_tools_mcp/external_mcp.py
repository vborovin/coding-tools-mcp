"""Локальный MCP-клиент с изолированной политикой доступа к внешним инструментам."""

from __future__ import annotations

import ipaddress
import json
import re
import threading
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from referencing import Registry
from referencing.exceptions import NoSuchResource

from .errors import JsonRpcError
from .tool_results import make_tool_result

NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
EXTERNAL_TOOLS = (
    "mcp_list_servers", "mcp_list_tools", "mcp_describe_tool",
    "mcp_read_tool", "mcp_call_tool",
)


@dataclass(frozen=True)
class ExternalSpec:
    url: str
    description: str
    token_file: Path | None
    token_prefix: str
    timeout: float
    read_allow: frozenset[str]
    call_allow: frozenset[str]


def parse_external(doc: Any) -> dict[str, ExternalSpec]:
    if not isinstance(doc, dict):
        raise ValueError("mcp_servers должен быть таблицей")
    result: dict[str, ExternalSpec] = {}
    for name, raw in doc.items():
        if not NAME.fullmatch(name):
            raise ValueError(f"Недопустимое имя внешнего MCP: {name}")
        if not isinstance(raw, dict) or set(raw) - {
            "url", "description", "enabled", "timeout_seconds", "auth", "policy",
        }:
            raise ValueError(f"Некорректная конфигурация MCP {name}")
        if type(raw.get("enabled", True)) is not bool:
            raise ValueError(f"MCP {name}: enabled должен быть boolean")
        if not raw.get("enabled", True):
            continue
        url = raw.get("url")
        if not isinstance(url, str):
            raise ValueError(f"MCP {name}: нужен URL")
        parsed = urllib.parse.urlsplit(url)
        # Не допускаем произвольные адреса, hostname, учетные данные и redirect.
        if (parsed.scheme != "http" or parsed.username or parsed.password
                or parsed.query or parsed.fragment or not parsed.path.startswith("/")
                or parsed.hostname not in {"127.0.0.1", "::1"}):
            raise ValueError(f"MCP {name}: разрешен только loopback HTTP с IP-адресом")
        try:
            if parsed.port is None or not ipaddress.ip_address(parsed.hostname).is_loopback:
                raise ValueError("Недопустимый порт")
        except (ValueError, TypeError) as exc:
            raise ValueError(f"MCP {name}: некорректный адрес") from exc
        auth = raw.get("auth", {})
        if not isinstance(auth, dict) or set(auth) - {"type", "path", "prefix"}:
            raise ValueError(f"MCP {name}: некорректный auth")
        auth_type = auth.get("type", "none")
        if auth_type not in {"none", "bearer_file"}:
            raise ValueError(f"MCP {name}: неизвестный тип auth")
        token_file = None
        if auth_type == "bearer_file":
            value = auth.get("path")
            if not isinstance(value, str) or not Path(value).expanduser().is_absolute():
                raise ValueError(f"MCP {name}: auth.path должен быть абсолютным")
            token_file = Path(value).expanduser()
        elif "path" in auth or "prefix" in auth:
            raise ValueError(f"MCP {name}: лишние параметры auth")
        prefix = auth.get("prefix", "")
        if not isinstance(prefix, str) or "\r" in prefix or "\n" in prefix:
            raise ValueError(f"MCP {name}: недопустимый prefix")
        policy = raw.get("policy", {})
        if not isinstance(policy, dict) or set(policy) - {"default", "read_allow", "call_allow"}:
            raise ValueError(f"MCP {name}: некорректная policy")
        if policy.get("default", "deny") != "deny":
            raise ValueError(f"MCP {name}: поддерживается только default=deny")
        lists = []
        for field in ("read_allow", "call_allow"):
            value = policy.get(field, [])
            if (not isinstance(value, list) or not all(
                isinstance(tool, str) and tool and len(tool) <= 256 for tool in value
            )):
                raise ValueError(f"MCP {name}: {field} должен быть массивом имен")
            lists.append(frozenset(value))
        timeout = raw.get("timeout_seconds", 30)
        if type(timeout) not in (int, float) or not 1 <= timeout <= 120:
            raise ValueError(f"MCP {name}: timeout_seconds вне допустимого диапазона")
        result[name] = ExternalSpec(url, str(raw.get("description", "")),
                                    token_file, prefix, float(timeout), *lists)
    return result


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str,
                         headers: Any, newurl: str) -> None:
        return None


class ExternalConnection:
    """Одна последовательная MCP-сессия, без повторного запуска tools/call."""

    def __init__(self, spec: ExternalSpec):
        self.spec = spec
        self.lock = threading.RLock()
        self.session_id: str | None = None
        self.version = "2025-11-25"
        self.ready = False
        self.serial = 0
        self.opener = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))

    def close(self) -> None:
        with self.lock:
            self.ready = False
            self.session_id = None

    def _request(self, method: str, params: dict[str, Any], *, notification: bool = False) -> Any:
        self.serial += 1
        identifier = self.serial
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            body["id"] = identifier
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": self.version,
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.spec.token_file is not None:
            # Прочитываем токен при каждом вызове, ротация не требует рестарта.
            token = self.spec.token_file.read_text(encoding="utf-8").strip()
            if not token or any(char.isspace() for char in token):
                raise ValueError("Пустой или некорректный Bearer-токен")
            headers["Authorization"] = "Bearer " + self.spec.token_prefix + token
        request = urllib.request.Request(
            self.spec.url, data=json.dumps(body).encode("utf-8"),
            headers=headers, method="POST",
        )
        with self.opener.open(request, timeout=self.spec.timeout) as response:
            if response.headers.get("Mcp-Session-Id"):
                self.session_id = response.headers["Mcp-Session-Id"]
            if notification:
                return None
            if response.headers.get_content_type() == "text/event-stream":
                # SSE: несколько событий, ответ выбираем строго по id вызова.
                data: list[str] = []
                consumed = 0
                while True:
                    line = response.readline(65537)
                    consumed += len(line)
                    if len(line) > 65536 or consumed > 4 * 1024 * 1024:
                        raise ValueError("Превышен размер ответа MCP")
                    if not line:
                        break
                    decoded = line.decode("utf-8").rstrip("\r\n")
                    if decoded.startswith("data:"):
                        data.append(decoded[5:].lstrip())
                    elif not decoded and data:
                        event = json.loads("\n".join(data))
                        if isinstance(event, dict) and event.get("id") == identifier:
                            return self._extract(event)
                        data.clear()
                raise ValueError("MCP SSE не содержит ответ на запрос")
            raw = response.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise ValueError("Превышен размер ответа MCP")
            event = json.loads(raw)
            if not isinstance(event, dict) or event.get("id") != identifier:
                raise ValueError("Идентификатор ответа MCP не совпадает с запросом")
            return self._extract(event)

    @staticmethod
    def _extract(value: Any) -> Any:
        if not isinstance(value, dict) or value.get("jsonrpc") != "2.0":
            raise ValueError("Неверный формат MCP JSON-RPC")
        if "error" in value:
            error = value["error"]
            raise ValueError(str(error.get("message", "Ошибка upstream MCP")) if isinstance(error, dict)
                             else "Ошибка upstream MCP")
        if "result" not in value:
            raise ValueError("В ответе MCP отсутствует result")
        return value["result"]

    def invoke(self, method: str, params: dict[str, Any]) -> Any:
        with self.lock:
            try:
                if not self.ready:
                    result = self._request("initialize", {
                        "protocolVersion": self.version,
                        "capabilities": {},
                        "clientInfo": {"name": "coding-tools-mcp-gateway", "version": "0.5"},
                    })
                    if not isinstance(result, dict):
                        raise ValueError("Некорректный initialize")
                    version = result.get("protocolVersion")
                    if not isinstance(version, str) or version not in {
                        "2025-11-25", "2025-06-18", "2025-03-26",
                    }:
                        raise ValueError("Upstream вернул неподдерживаемую версию MCP")
                    self.version = version
                    self._request("notifications/initialized", {}, notification=True)
                    self.ready = True
                return self._request(method, params)
            except Exception:
                # После потери сессии следующая независимая операция сможет
                # выполнить initialize. Сам tools/call никогда не повторяется.
                self.ready = False
                self.session_id = None
                raise


def _reject_remote_ref(uri: str) -> Any:
    # Внешняя схема не должна заставлять шлюз загружать URL по $ref.
    raise NoSuchResource(ref=uri)


def external_tool_definitions() -> list[dict[str, Any]]:
    names = {
        "mcp_list_servers": ("Список внешних MCP", {}, []),
        "mcp_list_tools": ("Доступные инструменты внешнего MCP", {"server": {"type": "string"}}, ["server"]),
        "mcp_describe_tool": ("Описание инструмента внешнего MCP", {
            "server": {"type": "string"}, "tool": {"type": "string"}}, ["server", "tool"]),
        "mcp_read_tool": ("Разрешенный read-only вызов внешнего MCP", {
            "server": {"type": "string"}, "tool": {"type": "string"},
            "arguments": {"type": "object", "additionalProperties": True},
            "arguments_json": {"type": "string"}}, ["server", "tool"]),
        "mcp_call_tool": ("Разрешенный изменяющий вызов внешнего MCP", {
            "server": {"type": "string"}, "tool": {"type": "string"},
            "arguments": {"type": "object", "additionalProperties": True},
            "arguments_json": {"type": "string"}}, ["server", "tool"]),
    }
    output = []
    for name, (description, properties, required) in names.items():
        readonly = name != "mcp_call_tool"
        output.append({
            "name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties,
                            "required": required, "additionalProperties": False},
            "annotations": {"readOnlyHint": readonly, "destructiveHint": not readonly,
                            "idempotentHint": name in {"mcp_list_servers", "mcp_list_tools", "mcp_describe_tool"},
                            "openWorldHint": True},
        })
    return output


class ExternalRegistry:
    def __init__(self, specs: dict[str, ExternalSpec]):
        self.specs = specs
        self.connections: dict[str, ExternalConnection] = {}
        self.lock = threading.RLock()

    def update(self, specs: dict[str, ExternalSpec]) -> None:
        with self.lock:
            for name in set(self.connections):
                if name not in specs or specs[name] != self.specs.get(name):
                    self.connections.pop(name).close()
            self.specs = specs

    def close(self) -> None:
        with self.lock:
            for connection in self.connections.values():
                connection.close()
            self.connections.clear()

    def _connection(self, name: str) -> tuple[ExternalSpec, ExternalConnection]:
        with self.lock:
            spec = self.specs.get(name)
            if spec is None:
                raise ValueError("Неизвестный или отключенный внешний MCP")
            if name not in self.connections:
                self.connections[name] = ExternalConnection(spec)
            return spec, self.connections[name]

    def _tools(self, name: str) -> tuple[ExternalSpec, ExternalConnection, dict[str, dict[str, Any]]]:
        spec, connection = self._connection(name)
        items: dict[str, dict[str, Any]] = {}
        cursor = None
        for _ in range(100):
            arguments = {"cursor": cursor} if cursor else {}
            page = connection.invoke("tools/list", arguments)
            if not isinstance(page, dict) or not isinstance(page.get("tools"), list):
                raise ValueError("Некорректный ответ tools/list")
            for tool in page["tools"]:
                if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                    items[tool["name"]] = tool
            following = page.get("nextCursor")
            if not following:
                return spec, connection, items
            if not isinstance(following, str) or following == cursor:
                raise ValueError("Некорректная пагинация MCP")
            cursor = following
        raise ValueError("Превышен лимит страниц tools/list")

    def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "mcp_list_servers":
                if args:
                    raise ValueError("mcp_list_servers не принимает аргументы")
                with self.lock:
                    servers = [{"name": key, "description": spec.description,
                                "read_allow": sorted(spec.read_allow), "call_allow": sorted(spec.call_allow)}
                               for key, spec in sorted(self.specs.items())]
                return make_tool_result(name, {"ok": True, "servers": servers,
                                                 "summary": f"Внешних MCP: {len(servers)}"}, is_error=False)
            server = args.get("server")
            if not isinstance(server, str):
                raise ValueError("Требуется server")
            spec, connection, tools = self._tools(server)
            if name == "mcp_list_tools":
                if set(args) != {"server"}:
                    raise ValueError("Лишние аргументы")
                return make_tool_result(name, {"ok": True, "server": server,
                    "tools": [{"name": key, "description": tools[key].get("description", ""),
                               "read_allowed": key in spec.read_allow, "call_allowed": key in spec.call_allow}
                              for key in sorted(tools)],
                    "summary": f"Инструментов MCP {server}: {len(tools)}"}, is_error=False)
            tool = args.get("tool")
            if not isinstance(tool, str) or tool not in tools:
                raise ValueError("Инструмент не найден")
            if name == "mcp_describe_tool":
                if set(args) != {"server", "tool"}:
                    raise ValueError("Лишние аргументы")
                return make_tool_result(name, {"ok": True, "tool": tools[tool],
                    "summary": f"Схема {server}/{tool}"}, is_error=False)
            if name not in {"mcp_read_tool", "mcp_call_tool"}:
                raise ValueError("Неизвестный диспетчер")
            if set(args) - {"server", "tool", "arguments", "arguments_json"}:
                raise ValueError("Лишние аргументы")
            if "arguments" in args and "arguments_json" in args:
                raise ValueError("Передайте только arguments либо arguments_json")
            if name == "mcp_read_tool":
                annotations = tools[tool].get("annotations")
                if (tool not in spec.read_allow or not isinstance(annotations, dict)
                        or annotations.get("readOnlyHint") is not True):
                    raise ValueError("Инструмент не разрешен для чтения")
            elif tool not in spec.call_allow:
                raise ValueError("Изменяющий вызов запрещен")
            arguments = args.get("arguments", {})
            if "arguments_json" in args:
                raw_arguments = args["arguments_json"]
                if not isinstance(raw_arguments, str) or len(raw_arguments) > 1024 * 1024:
                    raise ValueError("Недопустимый arguments_json")
                arguments = json.loads(raw_arguments)
            if not isinstance(arguments, dict):
                raise ValueError("arguments должен быть объектом")
            schema = tools[tool].get("inputSchema")
            if not isinstance(schema, dict):
                raise ValueError("Upstream не опубликовал inputSchema")
            Draft202012Validator.check_schema(schema)
            Draft202012Validator(
                schema, registry=Registry(retrieve=_reject_remote_ref),
            ).validate(arguments)
            # Никаких автоматических повторов tools/call после сетевого сбоя.
            result = connection.invoke("tools/call", {"name": tool, "arguments": arguments})
            if not isinstance(result, dict) or not isinstance(result.get("content", []), list):
                raise ValueError("Некорректный результат tools/call")
            # Не теряем изображения, структурированные данные и isError upstream.
            return result
        except (ValueError, OSError, urllib.error.URLError, ValidationError, SchemaError,
                TimeoutError, json.JSONDecodeError) as exc:
            # Не передаем наружу URL upstream, токены и содержимое файлов.
            kind = "MCP_ARGUMENT_INVALID" if isinstance(exc, (ValidationError, SchemaError)) else "MCP_UPSTREAM_FAILED"
            message = exc.message if isinstance(exc, ValidationError) else (
                str(exc) if isinstance(exc, ValueError) else "Ошибка соединения или протокола внешнего MCP"
            )
            return make_tool_result(name, {"ok": False, "error": {
                "code": kind, "message": message, "category": "external_mcp", "retryable": False,
            }}, is_error=True)
        except Exception:
            # В частности, jsonschema оборачивает ошибки $ref в собственное
            # исключение. Не допускаем его проброса и утечки данных upstream.
            return make_tool_result(name, {"ok": False, "error": {
                "code": "MCP_UPSTREAM_FAILED",
                "message": "Не удалось безопасно обработать ответ внешнего MCP",
                "category": "external_mcp", "retryable": False,
            }}, is_error=True)
