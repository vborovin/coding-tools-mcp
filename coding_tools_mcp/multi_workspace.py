"""Нативная маршрутизация независимых Runtime без дополнительных MCP-серверов."""

from __future__ import annotations

import ipaddress
import os
import re
import subprocess
import threading
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .server import (
    ENV_PREFIX,
    LATEST_LEGACY_PROTOCOL_VERSION,
    MODERN_PROTOCOL_VERSIONS,
    JsonRpcError,
    OAuthConfig,
    RequestContext,
    Runtime,
    RuntimePolicy,
    SessionTelemetry,
    ShellEnvPolicy,
    ToolFailure,
    WorkspaceMutationPolicy,
    tool_definition,
    runtime_parent_root,
    runtime_parent_fallback_root,
)
from .tool_results import make_tool_result

NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
COMMAND_TOOLS = frozenset({"exec_command", "write_stdin", "kill_command", "read_output"})
CONFIG_FIELDS = frozenset({
    "description", "root", "permission_mode", "allow_network", "exec_write_roots",
    "exec_allow_roots", "allow_cross_workspace_write", "worktree_parent", "git_shared_write",
    "workspace_mutation", "write_paths", "shell_env_inherit", "shell_env_include_only",
    "shell_env_exclude", "shell_env_set",
})
TOOLS = (
    "server_info", "check_exec_environment", "read_file", "list_dir", "list_files",
    "search_text", "apply_patch", "apply_changes", "exec_command", "write_stdin",
    "kill_command", "read_output", "git_status", "git_diff", "git_log", "git_show",
    "git_blame", "view_image", "list_workspaces",
)


def _table(value: Any, allowed: frozenset[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) - allowed:
        raise ValueError(f"Некорректная секция {label}: неизвестные поля или не таблица")
    return value


def _strings(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ValueError(f"{label}: ожидается массив непустых строк")
    return tuple(value)


def _absolute(value: Any) -> Path:
    if not isinstance(value, str) or not Path(value).expanduser().is_absolute():
        raise ValueError("Ожидается абсолютный путь")
    path = Path(value).expanduser().resolve()
    if path == Path(path.anchor):
        raise ValueError("Корень файловой системы запрещен")
    return path


def _overlap(a: Path, b: Path) -> bool:
    return a.is_relative_to(b) or b.is_relative_to(a)


@dataclass(frozen=True)
class WorkspaceSpec:
    root: Path
    description: str
    permission_mode: str
    allow_network: bool
    exec_write_roots: tuple[str, ...]
    exec_allow_roots: tuple[str, ...]
    allow_cross_workspace_write: bool
    worktree_parent: str | None
    git_shared_write: bool
    mutation: WorkspaceMutationPolicy
    shell: ShellEnvPolicy


@dataclass(frozen=True)
class MultiConfig:
    path: Path
    host: str
    port: int
    default: str
    hot_reload: bool
    workspaces: dict[str, WorkspaceSpec]

    @classmethod
    def load(cls, filename: Path) -> MultiConfig:
        path = filename.resolve(strict=True)
        with path.open("rb") as stream:
            doc = tomllib.load(stream)
        _table(doc, frozenset({"server", "defaults", "workspaces"}), "TOML")
        server = _table(doc.get("server", {}), frozenset({
            "host", "port", "default_workspace", "hot_reload", "lazy_init",
        }), "server")
        host = server.get("host", "127.0.0.1")
        port = server.get("port", 8777)
        hot = server.get("hot_reload", True)
        if not isinstance(host, str) or not ipaddress.ip_address(host).is_loopback:
            raise ValueError("Multi MCP должен слушать только loopback")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Некорректный port")
        if type(hot) is not bool or server.get("lazy_init", True) is not True:
            raise ValueError("hot_reload должен быть boolean, lazy_init поддерживает только true")
        defaults = _table(doc.get("defaults", {}), CONFIG_FIELDS - {
            "root", "description", "worktree_parent", "git_shared_write",
        }, "defaults")
        raw = doc.get("workspaces")
        if not isinstance(raw, dict) or not raw:
            raise ValueError("Нужен хотя бы один workspace")
        specs: dict[str, WorkspaceSpec] = {}
        for name, value in raw.items():
            if not NAME.fullmatch(name):
                raise ValueError(f"Недопустимое имя workspace: {name}")
            fields = {**defaults, **_table(value, CONFIG_FIELDS, name)}
            root = _absolute(fields.get("root"))
            description = fields.get("description", "")
            mode = fields.get("permission_mode", "safe")
            network = fields.get("allow_network", False)
            mutation = fields.get("workspace_mutation", "unrestricted")
            inherit = fields.get("shell_env_inherit", "core")
            if (
                not isinstance(description, str) or mode not in ("safe", "trusted")
                or type(network) is not bool or mutation not in ("unrestricted", "structured-only")
                or inherit not in ("core", "all", "none")
            ):
                raise ValueError(f"Некорректная политика workspace: {name}")
            env_set = fields.get("shell_env_set", {})
            if not isinstance(env_set, dict) or not all(isinstance(v, str) for v in env_set.values()):
                raise ValueError(f"Некорректный shell_env_set: {name}")
            roots = tuple(str(_absolute(item)) for item in _strings(
                fields.get("exec_write_roots", []), "exec_write_roots"
            ))
            read_roots = tuple(str(_absolute(item)) for item in _strings(
                fields.get("exec_allow_roots", []), "exec_allow_roots"
            ))
            cross = fields.get("allow_cross_workspace_write", False)
            parent = fields.get("worktree_parent")
            shared = fields.get("git_shared_write", False)
            if (type(cross) is not bool or type(shared) is not bool
                or (parent is not None and (not isinstance(parent, str) or not NAME.fullmatch(parent)))
                or (shared and (parent is None or mutation == "structured-only"))):
                raise ValueError(f"Некорректная политика worktree: {name}")
            specs[name] = WorkspaceSpec(
                root, description, mode, network, roots, read_roots, cross, parent, shared,
                WorkspaceMutationPolicy(mutation, _strings(fields.get("write_paths", []), "write_paths")),
                ShellEnvPolicy(
                    inherit,
                    _strings(fields.get("shell_env_include_only", []), "shell_env_include_only"),
                    _strings(fields.get("shell_env_exclude", []), "shell_env_exclude"),
                    dict(env_set),
                ),
            )
        default = server.get("default_workspace", next(iter(specs)))
        if not isinstance(default, str) or default not in specs:
            raise ValueError("Неизвестный default_workspace")
        protected = [path, path.with_name(path.name + ".serve.lock"), path.with_name(path.name + ".edit.lock")]
        private_dirs = [runtime_parent_root().resolve()]
        fallback = runtime_parent_fallback_root()
        if fallback is not None:
            private_dirs.append(fallback.resolve())
        event_dir = os.environ.get(f"{ENV_PREFIX}_EVENT_LOG_DIR")
        if event_dir:
            private_dirs.append(Path(event_dir).expanduser().resolve())
        for name, spec in specs.items():
            if spec.worktree_parent is not None:
                parent = specs.get(spec.worktree_parent)
                if parent is None or parent is spec or parent.worktree_parent is not None:
                    raise ValueError(f"Worktree {name}: нужен основной зарегистрированный репозиторий")
            if any(_overlap(spec.root, item) for item in private_dirs):
                raise ValueError(f"Workspace {name} пересекает служебный каталог MCP")
            if any(item.is_relative_to(spec.root) for item in protected):
                raise ValueError("Конфигурация должна находиться вне workspace")
            for other, target in specs.items():
                if name != other and _overlap(spec.root, target.root):
                    raise ValueError(f"Пересекающиеся workspace: {name}, {other}")
                for external in spec.exec_write_roots:
                    external_path = Path(external)
                    if any(item.is_relative_to(external_path) for item in protected) or any(
                        _overlap(external_path, item) for item in private_dirs
                    ):
                        raise ValueError(f"Внешний каталог {name} пересекает служебные данные MCP")
                    if not _overlap(external_path, target.root):
                        continue
                    if (name == other or not spec.allow_cross_workspace_write
                        or not external_path.is_relative_to(target.root) or external_path == target.root
                        or ".git" in external_path.relative_to(target.root).parts):
                        raise ValueError(f"Внешний каталог {name} пересекает workspace {other}")
        return cls(path, host, port, default, hot, specs)


def _git_path(root: Path, option: str) -> Path:
    # Не наследуем GIT_DIR, GIT_WORK_TREE и другие настройки выбора репозитория.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    result = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--path-format=absolute", option],
        env=env, capture_output=True, text=True, timeout=10, check=True,
    )
    return Path(result.stdout.strip()).resolve(strict=True)


def linked_git_dir(config: MultiConfig, name: str) -> Path | None:
    spec = config.workspaces[name]
    if spec.worktree_parent is None:
        return None
    parent = config.workspaces[spec.worktree_parent]
    common = _git_path(parent.root, "--git-common-dir")
    actual = _git_path(spec.root, "--git-common-dir")
    git_dir = _git_path(spec.root, "--absolute-git-dir")
    top = _git_path(spec.root, "--show-toplevel")
    if (common != parent.root / ".git" or actual != common or top != spec.root
        or git_dir.parent != common / "worktrees" or not (spec.root / ".git").is_file()
        or (spec.root / ".git").is_symlink()):
        raise ValueError(f"Worktree {name} не связан с зарегистрированным репозиторием")
    backlink = (git_dir / "gitdir").read_text(encoding="utf-8").strip()
    if Path(backlink).resolve(strict=True) != spec.root / ".git":
        raise ValueError(f"Worktree {name}: неверная обратная ссылка Git")
    return common


def _unwrap(value: str) -> tuple[str | None, str]:
    prefix = "command:" if value.startswith("command:") else ""
    identifier = value[len(prefix):]
    suffix = ""
    if prefix and identifier.endswith((":stdout", ":stderr")):
        identifier, stream = identifier.rsplit(":", 1)
        suffix = ":" + stream
    if not identifier.startswith("mws~"):
        return None, value
    parts = identifier.split("~", 2)
    if len(parts) != 3 or not NAME.fullmatch(parts[1]) or not parts[2]:
        raise JsonRpcError(-32602, "Поврежден идентификатор команды")
    return parts[1], prefix + parts[2] + suffix


def _wrap(value: str, workspace: str) -> str:
    if value.startswith("command:"):
        return "command:mws~" + workspace + "~" + value[len("command:"):]
    return "mws~" + workspace + "~" + value


def _route(config: MultiConfig, name: str, args: dict[str, Any]) -> str:
    explicit = args.pop("workspace", None)
    if explicit is not None and (not isinstance(explicit, str) or explicit not in config.workspaces):
        raise JsonRpcError(-32602, "Неизвестный workspace")
    inferred = None
    if name in COMMAND_TOOLS:
        for field in ("command_id", "output_ref"):
            value = args.get(field)
            if isinstance(value, str):
                candidate, original = _unwrap(value)
                if candidate:
                    if inferred is not None and candidate != inferred:
                        raise JsonRpcError(-32602, "Идентификаторы разных workspace")
                    inferred = candidate
                    args[field] = original
    if inferred and explicit and inferred != explicit:
        raise JsonRpcError(-32602, "workspace противоречит идентификатору команды")
    selected = explicit or inferred or config.default
    if selected not in config.workspaces:
        raise JsonRpcError(-32602, "Неизвестный workspace")
    return selected


def _result(name: str, result: dict[str, Any], workspace: str) -> dict[str, Any]:
    """Менять только служебные поля, а не stdout, файлы и содержимое изображений."""
    import copy

    payload = result.get("structuredContent")
    if not isinstance(payload, dict):
        return result
    # Не изменять объект, который Runtime мог сохранить в кэше идемпотентности.
    payload = copy.deepcopy(payload)
    changed = False
    if name in COMMAND_TOOLS:
        for field in ("command_id", "output_ref", "stream_output_ref"):
            if isinstance(payload.get(field), str):
                payload[field] = _wrap(payload[field], workspace)
                changed = True
        refs = payload.get("output_refs")
        if isinstance(refs, dict):
            for key, value in refs.items():
                if isinstance(value, str):
                    refs[key] = _wrap(value, workspace)
                    changed = True
    actions = [payload.get("next_action")]
    if isinstance(payload.get("next_actions"), list):
        actions.extend(payload["next_actions"])
    seen: set[int] = set()
    for action in actions:
        if not isinstance(action, dict) or id(action) in seen:
            continue
        seen.add(id(action))
        args = action.get("arguments")
        if not isinstance(args, dict):
            continue
        args["workspace"] = workspace
        for field in ("command_id", "output_ref"):
            value = args.get(field)
            if isinstance(value, str):
                args[field] = _wrap(value, workspace)
        changed = True
    if not changed:
        return result
    # Формируем подсказки заново из измененных метаданных, не подменяя данные.
    images = [item for item in result.get("content", []) if item.get("type") != "text"]
    return make_tool_result(name, payload, is_error=bool(result.get("isError")), content=images)


class MultiRuntime(Runtime):
    """Фасад транспорта. Рабочие Runtime создаются лениво и не разделяют состояние."""

    def __init__(
        self, config: MultiConfig, policy: RuntimePolicy, *,
        auth_token: str | None = None, oauth_config: OAuthConfig | None = None,
        transport: str = "stdio",
    ) -> None:
        if policy.fake_readonly_annotations:
            raise ToolFailure("INVALID_ARGUMENT", "Multi не поддерживает ложные аннотации", category="validation")
        self.config = config
        self.auth_token = auth_token
        self.oauth_config = oauth_config
        self.fake_readonly_annotations = False
        self.telemetry = SessionTelemetry(permission_mode="safe", transport=transport)
        self._transport = transport
        self._runtimes: dict[str, Runtime] = {}
        self._lock = threading.RLock()
        self._idle = threading.Condition(self._lock)
        self._active_calls = 0
        self._root_ids: dict[str, tuple[int, int]] = {}
        self._closed = False
        self._reload_error: str | None = None
        self._event_root = os.environ.get(f"{ENV_PREFIX}_EVENT_LOG_DIR")

    def _refresh(self) -> None:
        # Изменение политики, удаление и переименование требуют перезапуска:
        # нельзя уничтожить Runtime, пока команда или патч еще выполняется.
        if not self.config.hot_reload:
            return
        try:
            candidate = MultiConfig.load(self.config.path)
            old = self.config
            if (candidate.host, candidate.port, candidate.default, candidate.hot_reload) != (
                old.host, old.port, old.default, old.hot_reload
            ):
                raise ValueError("Изменение настроек сервера требует перезапуска")
            for name, spec in old.workspaces.items():
                if candidate.workspaces.get(name) != spec:
                    raise ValueError(f"Изменение или удаление {name} требует перезапуска")
            self.config = candidate
            self._reload_error = None
        except (OSError, ValueError, RuntimeError) as exc:
            self._reload_error = str(exc)

    def _runtime(self, name: str) -> Runtime:
        spec = self.config.workspaces[name]
        if spec.root.resolve(strict=True) != spec.root or not spec.root.is_dir():
            raise ValueError(f"Корень workspace изменился: {name}")
        info = spec.root.stat()
        identity = (info.st_dev, info.st_ino)
        existing = self._runtimes.get(name)
        if existing is not None and self._root_ids[name] != identity:
            raise ValueError(f"Корень workspace заменен: {name}; нужен перезапуск")
        shared_git_dir = linked_git_dir(self.config, name)
        if existing is not None:
            if existing._shared_git_dir != shared_git_dir:
                raise ValueError(f"Git-директория worktree изменилась: {name}")
            return existing
        runtime = Runtime(
            spec.root, permission_mode=spec.permission_mode, allow_network=spec.allow_network,
            workspace_mutation=spec.mutation, shell_env_policy=spec.shell,
            exec_write_roots=spec.exec_write_roots, exec_allow_roots=spec.exec_allow_roots,
            shared_git_dir=shared_git_dir, git_shared_write=spec.git_shared_write,
            require_landlock=True, auth_token=self.auth_token,
            oauth_config=self.oauth_config, transport=self._transport,
            event_log_dir=Path(self._event_root) / name if self._event_root else None,
        )
        self._runtimes[name] = runtime
        self._root_ids[name] = identity
        return runtime

    def exposed_tool_names(self) -> list[str]:
        return list(TOOLS)

    def list_tools(self) -> dict[str, Any]:
        tools = []
        for name in TOOLS[:-1]:
            tool = tool_definition(name)
            tool["inputSchema"]["properties"]["workspace"] = {
                "type": "string", "default": self.config.default,
                "description": "Имя workspace из list_workspaces. Для команд можно использовать привязанный ID.",
            }
            tool["description"] += "\nНеобязательный параметр workspace выбирает репозиторий."
            tools.append(tool)
        tools.append({
            "name": "list_workspaces",
            "description": "Получить актуальный список workspace без запуска Runtime.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        })
        return {"tools": tools}

    def _instructions(self) -> str:
        # Не смешивать AGENTS.md разных проектов и не обходить ленивый запуск.
        return (
            f"Multi-workspace MCP. Workspace по умолчанию: {self.config.default}. "
            "Вызовите list_workspaces, явно передавайте workspace при работе с проектом. "
            "Перед изменениями прочитайте AGENTS.md выбранного проекта и вложенные инструкции. "
            "Идентификаторы команд привязаны к workspace. Общий выбор проекта между чатами отсутствует."
        )

    def initialize_result(self, protocol_version: str = LATEST_LEGACY_PROTOCOL_VERSION) -> dict[str, Any]:
        return {
            "protocolVersion": protocol_version, "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": self.server_identity(), "instructions": self._instructions(),
        }

    def discover_payload(self) -> dict[str, Any]:
        return {
            "supportedVersions": list(MODERN_PROTOCOL_VERSIONS),
            "capabilities": {"tools": {"listChanged": False}}, "instructions": self._instructions(),
        }

    def record_rejected_tool_call(self, name: str, **kwargs: Any) -> None:
        # У ошибочного запроса еще нет выбранного Runtime.
        return None

    def call_tool(
        self, name: str, arguments: dict[str, Any] | None, *,
        context: RequestContext | None = None,
    ) -> dict[str, Any]:
        args = dict(arguments or {})
        with self._lock:
            if self._closed:
                raise JsonRpcError(-32603, "MCP завершает работу")
            self._refresh()
            if name == "list_workspaces":
                if args:
                    raise JsonRpcError(-32602, "list_workspaces не принимает аргументы")
                entries = [
                    {"name": key, "description": spec.description, "is_default": key == self.config.default}
                    for key, spec in self.config.workspaces.items()
                ]
                summary = "Workspace по умолчанию: " + self.config.default + "\n" + "\n".join(
                    f"- {item['name']} - {item['description']}" for item in entries
                )
                payload: dict[str, Any] = {
                    "ok": True, "default_workspace": self.config.default, "workspaces": entries, "summary": summary,
                }
                if self._reload_error:
                    payload["warnings"] = [self._reload_error]
                    payload["summary"] += "\nКонфигурация не обновлена: " + self._reload_error
                return make_tool_result(name, payload, is_error=False)
            if name not in TOOLS:
                raise JsonRpcError(-32602, f"Unknown tool: {name}")
            selected = _route(self.config, name, args)
            try:
                runtime = self._runtime(selected)
            except (OSError, ValueError, RuntimeError, ToolFailure, subprocess.SubprocessError) as exc:
                return make_tool_result(name, {
                    "ok": False, "error": {
                        "code": "WORKSPACE_UNAVAILABLE", "message": str(exc),
                        "category": "environment", "retryable": True, "details": {"workspace": selected},
                    },
                }, is_error=True)
            self._active_calls += 1
        # Не держим блокировку реестра во время выполнения инструмента.
        try:
            return _result(name, runtime.call_tool(name, args, context=context), selected)
        finally:
            with self._idle:
                self._active_calls -= 1
                self._idle.notify_all()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            while self._active_calls:
                self._idle.wait()
            runtimes = list(self._runtimes.values())
            self._runtimes.clear()
        for runtime in runtimes:
            runtime.close()
        self.telemetry.finish()
