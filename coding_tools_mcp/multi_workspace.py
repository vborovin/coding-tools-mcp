"""Нативная маршрутизация независимых Runtime без дополнительных MCP-серверов."""

from __future__ import annotations

import ipaddress
import os
import re
import subprocess
import threading
import time
import tomllib
from dataclasses import dataclass, field, replace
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
from .workspace_resources import ResourceCoordinator
from .external_mcp import EXTERNAL_TOOLS, ExternalRegistry, external_tool_definitions, parse_external

NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
COMMAND_TOOLS = frozenset({"exec_command", "write_stdin", "kill_command", "read_output"})
# Даем клиенту получить финальный результат асинхронной команды до смены Runtime.
RELOAD_OUTPUT_GRACE_SECONDS = 30
EXTRA_FIELDS = {
    "exec_allow_roots": "exec_allow_roots_extra",
    "exec_write_roots": "exec_write_roots_extra",
    "shell_env_include_only": "shell_env_include_only_extra",
    "shell_env_exclude": "shell_env_exclude_extra",
    "shell_env_set": "shell_env_set_extra",
}
CONFIG_FIELDS = frozenset({
    "description", "root", "permission_mode", "allow_network", "exec_write_roots",
    "exec_allow_roots", "allow_cross_workspace_write", "worktree_parent", "git_shared_write",
    "worktree_pool", "managed_worktree_git_write", "managed_worktree",
    "worktree_target_policy", "workspace_mutation", "write_paths", "shell_env_inherit", "shell_env_include_only",
    "shell_env_exclude", "shell_env_set", "resource_rules", "group",
}) | frozenset(EXTRA_FIELDS.values())
GROUP_FIELDS = CONFIG_FIELDS - {
    "root", "description", "group", "worktree_parent", "git_shared_write",
    "worktree_pool", "managed_worktree_git_write", "managed_worktree", "worktree_target_policy",
}
TOOLS = (
    "server_info", "check_exec_environment", "read_file", "list_dir", "list_files",
    "search_text", "apply_patch", "apply_changes", "exec_command", "write_stdin",
    "kill_command", "read_output", "git_status", "git_diff", "git_log", "git_show",
    "git_blame", "view_image", "list_workspaces", "workspace_context", "worktree_create", "worktree_remove",
)


def _table(value: Any, allowed: frozenset[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) - allowed:
        raise ValueError(f"Некорректная секция {label}: неизвестные поля или не таблица")
    return value


def _strings(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ValueError(f"{label}: ожидается массив непустых строк")
    return tuple(value)


def effective_workspace_fields(defaults: dict[str, Any], local: dict[str, Any]) -> dict[str, Any]:
    """Обычные поля заменяют defaults, extra явно дополняют их."""
    fields = {**defaults, **local}
    for key, extra in EXTRA_FIELDS.items():
        if extra not in local:
            continue
        if key in local:
            raise ValueError(f"Нельзя одновременно задавать {key} и {extra}")
        addition = fields.pop(extra)
        if key == "shell_env_set":
            base = defaults.get(key, {})
            if not all(isinstance(item, dict) and all(isinstance(v, str) for v in item.values())
                       for item in (base, addition)):
                raise ValueError(f"Некорректная таблица {extra}")
            fields[key] = {**base, **addition}
        else:
            base = _strings(defaults.get(key, []), key)
            more = _strings(addition, extra)
            fields[key] = list(dict.fromkeys((*base, *more)))
    return fields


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
    worktree_pool: Path | None
    managed_worktree_git_write: bool
    managed_worktree: bool
    worktree_target_policy: str
    mutation: WorkspaceMutationPolicy
    shell: ShellEnvPolicy
    resource_rules: dict[str, tuple[str, ...]] = field(default_factory=dict)
    group: str | None = None


def shared_cargo_target(spec: WorkspaceSpec) -> Path:
    """Общий target задается оператором, а не аргументами MCP."""
    value = spec.shell.set.get("CARGO_TARGET_DIR")
    if not value or not Path(value).is_absolute():
        raise ValueError("Политика shared требует абсолютный CARGO_TARGET_DIR в shell_env_set")
    target = _absolute(value)
    if target == spec.root or spec.root.is_relative_to(target) or ".git" in target.parts:
        raise ValueError("Общий CARGO_TARGET_DIR не может быть корнем проекта или каталогом Git")
    if spec.mutation.structured_only:
        raise ValueError("Политика shared не поддерживает structured-only")
    if not target.is_relative_to(spec.root) and not any(
        target.is_relative_to(Path(root)) for root in spec.exec_write_roots
    ):
        raise ValueError("Внешний общий CARGO_TARGET_DIR должен быть разрешен родительским exec_write_roots")
    return target


def _parse_workspace(name: str, fields: dict[str, Any], resources: dict[str, int], *,
                     dedup_roots: frozenset[str] = frozenset(), group: str | None = None) -> WorkspaceSpec:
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
    rules = _table(fields.get("resource_rules", {}), frozenset(resources), f"{name}.resource_rules")
    parsed_rules = {}
    for resource, patterns in rules.items():
        values = _strings(patterns, f"{name}.resource_rules.{resource}")
        if not values or len(values) > 32 or any(len(pattern) > 512 for pattern in values):
            raise ValueError(f"Некорректные правила ресурса: {name}/{resource}")
        try:
            for pattern in values:
                re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"Некорректное выражение ресурса: {name}/{resource}") from exc
        parsed_rules[resource] = values
    roots = tuple(str(_absolute(item)) for item in _strings(
        fields.get("exec_write_roots", []), "exec_write_roots"
    ))
    read_roots = tuple(str(_absolute(item)) for item in _strings(
        fields.get("exec_allow_roots", []), "exec_allow_roots"
    ))
    if "exec_write_roots_extra" in dedup_roots:
        roots = tuple(dict.fromkeys(roots))
    if "exec_allow_roots_extra" in dedup_roots:
        read_roots = tuple(dict.fromkeys(read_roots))
    cross = fields.get("allow_cross_workspace_write", False)
    parent = fields.get("worktree_parent")
    shared = fields.get("git_shared_write", False)
    pool = _absolute(fields["worktree_pool"]) if "worktree_pool" in fields else None
    managed_write = fields.get("managed_worktree_git_write", False)
    managed = fields.get("managed_worktree", False)
    target_policy = fields.get("worktree_target_policy", "isolated")
    if target_policy not in ("shared", "isolated", "inherit"):
        raise ValueError(f"Некорректный worktree_target_policy: {name}")
    if (type(managed_write) is not bool or type(managed) is not bool
        or (pool is not None and parent is not None)
        or (managed_write and (pool is None or mutation == "structured-only"))
        or (managed and parent is None)):
        raise ValueError(f"Некорректная политика managed worktree: {name}")
    if (type(cross) is not bool or type(shared) is not bool
        or (parent is not None and (not isinstance(parent, str) or not NAME.fullmatch(parent)))
        or (shared and (parent is None or mutation == "structured-only"))):
        raise ValueError(f"Некорректная политика worktree: {name}")
    return WorkspaceSpec(
        root, description, mode, network, roots, read_roots, cross, parent, shared,
        pool, managed_write, managed, target_policy,
        WorkspaceMutationPolicy(mutation, _strings(fields.get("write_paths", []), "write_paths")),
        ShellEnvPolicy(
            inherit,
            _strings(fields.get("shell_env_include_only", []), "shell_env_include_only"),
            _strings(fields.get("shell_env_exclude", []), "shell_env_exclude"),
            dict(env_set),
        ),
        parsed_rules, group,
    )


def workspace_group(entries: dict[str, Any], groups: dict[str, Any], name: str) -> str | None:
    local = _table(entries[name], CONFIG_FIELDS, name)
    parent = local.get("worktree_parent")
    if parent is not None:
        if not isinstance(parent, str) or parent not in entries or parent == name:
            raise ValueError(f"Некорректный родитель workspace: {name}")
        if "group" in local:
            raise ValueError(f"Worktree {name} наследует группу родителя")
        local = _table(entries[parent], CONFIG_FIELDS, parent)
        if local.get("worktree_parent") is not None:
            raise ValueError(f"Worktree {name}: нужен основной зарегистрированный репозиторий")
    group = local.get("group")
    if group is not None and (not isinstance(group, str) or group not in groups):
        raise ValueError(f"Неизвестная группа workspace: {name}")
    return group


@dataclass(frozen=True)
class MultiConfig:
    path: Path
    host: str
    port: int
    default: str
    hot_reload: bool
    workspaces: dict[str, WorkspaceSpec]
    resources: dict[str, int] = field(default_factory=dict)
    groups: tuple[str, ...] = ()
    mcp_servers: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, filename: Path, *, target_path: Path | None = None) -> MultiConfig:
        source = filename.resolve(strict=True)
        path = target_path.resolve() if target_path is not None else source
        with source.open("rb") as stream:
            doc = tomllib.load(stream)
        _table(doc, frozenset({"server", "defaults", "workspaces", "resources", "groups", "mcp_servers"}), "TOML")
        mcp_servers = parse_external(doc.get("mcp_servers", {}))
        resource_config = doc.get("resources", {})
        if not isinstance(resource_config, dict):
            raise ValueError("Некорректная таблица resources")
        resources = {}
        for name, value in resource_config.items():
            if not NAME.fullmatch(name):
                raise ValueError(f"Некорректное имя ресурса: {name}")
            limit = _table(value, frozenset({"limit"}), name).get("limit")
            if type(limit) is not int or not 1 <= limit <= 1024:
                raise ValueError(f"Некорректный лимит ресурса: {name}")
            resources[name] = limit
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
            "root", "description", "group", "worktree_parent", "git_shared_write",
            "worktree_pool", "managed_worktree_git_write", "managed_worktree",
        } - frozenset(EXTRA_FIELDS.values()), "defaults")
        groups = doc.get("groups", {})
        if not isinstance(groups, dict):
            raise ValueError("Некорректная таблица groups")
        for group, policy in groups.items():
            if not NAME.fullmatch(group):
                raise ValueError(f"Некорректное имя группы: {group}")
            base = effective_workspace_fields(defaults, _table(policy, GROUP_FIELDS, group))
            # Проверяем типы и синтаксис даже у пока неиспользуемой группы.
            _parse_workspace(group, {**base, "root": str(path)}, resources)
        raw = doc.get("workspaces")
        if not isinstance(raw, dict) or not raw:
            raise ValueError("Нужен хотя бы один workspace")
        specs: dict[str, WorkspaceSpec] = {}
        for name, value in raw.items():
            if not NAME.fullmatch(name):
                raise ValueError(f"Недопустимое имя workspace: {name}")
            local = _table(value, CONFIG_FIELDS, name)
            group = workspace_group(raw, groups, name)
            base = effective_workspace_fields(defaults, groups[group]) if group else defaults
            fields = effective_workspace_fields(base, local)
            specs[name] = _parse_workspace(
                name, fields, resources, group=group,
                dedup_roots=frozenset(local) | (frozenset(groups[group]) if group else frozenset()),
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
            if spec.worktree_parent is None and spec.worktree_target_policy == "shared":
                cargo_target = shared_cargo_target(spec)
                if any(_overlap(cargo_target, item) for item in private_dirs) or any(
                    item.is_relative_to(cargo_target) for item in protected
                ):
                    raise ValueError(f"Общий target {name} пересекает служебные данные MCP")
                for other, entry in specs.items():
                    if other != name and _overlap(cargo_target, entry.root):
                        raise ValueError(f"Общий target {name} пересекает workspace {other}")
                    if entry.worktree_pool is not None and _overlap(cargo_target, entry.worktree_pool):
                        raise ValueError(f"Общий target {name} пересекает каталог worktree {other}")
            if spec.worktree_pool is not None:
                pool = spec.worktree_pool
                if any(_overlap(pool, item) for item in private_dirs) or any(
                    item.is_relative_to(pool) for item in protected
                ):
                    raise ValueError(f"Каталог worktree {name} пересекает служебные данные MCP")
                for other, target in specs.items():
                    if target.worktree_pool is not None and other != name and _overlap(pool, target.worktree_pool):
                        raise ValueError("Каталоги managed worktree пересекаются")
                    if _overlap(pool, target.root) and not (
                        target.managed_worktree and target.worktree_parent == name
                        and target.root == pool / other
                    ):
                        raise ValueError(f"Каталог worktree {name} пересекает workspace {other}")
                    if any(_overlap(pool, Path(item)) for item in target.exec_write_roots):
                        raise ValueError(f"Каталог worktree {name} пересекает внешний каталог записи {other}")
            if spec.worktree_parent is not None:
                parent = specs.get(spec.worktree_parent)
                if parent is None or parent is spec or parent.worktree_parent is not None:
                    raise ValueError(f"Worktree {name}: нужен основной зарегистрированный репозиторий")
                if spec.managed_worktree and (
                    parent.worktree_pool is None or spec.root != parent.worktree_pool / name
                    or spec.git_shared_write != parent.managed_worktree_git_write
                ):
                    raise ValueError(f"Некорректный managed worktree: {name}")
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
                    # Разрешаем только точно заданный общий target родительского
                    # проекта, не расширяя allow_cross_workspace_write для потомка.
                    shared_target = (
                        spec.worktree_parent == other
                        and target.worktree_target_policy == "shared"
                        and external_path == shared_cargo_target(target)
                        and spec.shell.set.get("CARGO_TARGET_DIR") == str(external_path)
                    )
                    if (name == other or not (spec.allow_cross_workspace_write or shared_target)
                        or not external_path.is_relative_to(target.root) or external_path == target.root
                        or ".git" in external_path.relative_to(target.root).parts):
                        raise ValueError(f"Внешний каталог {name} пересекает workspace {other}")
        # Правила семейства действуют и на уже зарегистрированные worktree.
        for name, spec in list(specs.items()):
            if spec.worktree_parent:
                inherited = dict(specs[spec.worktree_parent].resource_rules)
                for resource, patterns in spec.resource_rules.items():
                    inherited[resource] = tuple(dict.fromkeys((*inherited.get(resource, ()), *patterns)))
                specs[name] = replace(spec, resource_rules=inherited)
        return cls(path, host, port, default, hot, specs, resources, tuple(sorted(groups)), mcp_servers)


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
        self._workspace_calls: dict[str, int] = {}
        self._admin_busy: set[str] = set()
        self._pending_removals: set[str] = set()
        self._pending_updates: set[str] = set()
        self._root_ids: dict[str, tuple[int, int]] = {}
        self._closed = False
        self._reload_error: str | None = None
        self._event_root = os.environ.get(f"{ENV_PREFIX}_EVENT_LOG_DIR")
        self._resources = ResourceCoordinator()
        self._resource_local = threading.local()
        self._external = ExternalRegistry(config.mcp_servers)

    def _bind_resource_command(self, command: Any) -> None:
        # Вызывается в том же потоке, который запускает команду, после регистрации процесса.
        lease = getattr(self._resource_local, "lease", None)
        if lease is not None:
            with self._lock:
                lease.command = command

    def _refresh(self, *, retain_for: str | None = None) -> None:
        # Публикуем целиком проверенный снимок: смешивание старых и новых
        # политик разных workspace может нарушить ограничения пересечения путей.
        if not self.config.hot_reload or self._admin_busy:
            return
        self._pending_removals.clear()
        self._pending_updates.clear()
        try:
            candidate = MultiConfig.load(self.config.path)
            old = self.config
            if (candidate.host, candidate.port, candidate.default, candidate.hot_reload) != (
                old.host, old.port, old.default, old.hot_reload
            ):
                raise ValueError("Изменение настроек сервера требует перезапуска")
            removed = old.workspaces.keys() - candidate.workspaces.keys()
            updated = set()
            for name in old.workspaces.keys() & candidate.workspaces.keys():
                previous = old.workspaces[name]
                following = candidate.workspaces[name]
                if (previous.root, previous.worktree_parent, previous.managed_worktree) != (
                    following.root, following.worktree_parent, following.managed_worktree
                ):
                    raise ValueError(f"Изменение идентичности workspace {name} требует перезапуска")
                if following != previous:
                    updated.add(name)
            busy = [
                name for name in sorted(removed | updated)
                if name == retain_for or self._workspace_busy(name) or self._awaiting_terminal_output(name)
            ]
            if busy:
                self._pending_removals.update(removed)
                self._pending_updates.update(updated)
                raise ValueError("Обновление отложено, workspace занят или ожидает выдачи результата: " + ", ".join(busy))
            for name in removed | updated:
                runtime = self._runtimes.pop(name, None)
                if name in removed:
                    self._root_ids.pop(name, None)
                if runtime is not None:
                    runtime.close()
            self.config = candidate
            self._external.update(candidate.mcp_servers)
            self._reload_error = None
        except (OSError, ValueError, RuntimeError) as exc:
            self._reload_error = str(exc)

    def _workspace_busy(self, name: str) -> bool:
        if self._workspace_calls.get(name, 0) or self._resources.busy(name):
            return True
        runtime = self._runtimes.get(name)
        if runtime is None:
            return False
        with runtime.commands_lock:
            return bool(runtime.starting_commands or any(
                command.process.poll() is None for command in runtime.commands.values()
            ))

    def _awaiting_terminal_output(self, name: str) -> bool:
        runtime = self._runtimes.get(name)
        if runtime is None:
            return False
        now = time.time()
        with runtime.commands_lock:
            commands = list(runtime.commands.values()) + list(runtime.output_commands.values())
        for command in commands:
            command.refresh_status()
            if (command.observed_at is None and command.completed_at is not None
                and now - command.completed_at < RELOAD_OUTPUT_GRACE_SECONDS):
                return True
        return False

    def _runtime(self, name: str) -> Runtime:
        spec = self.config.workspaces[name]
        if spec.root.resolve(strict=True) != spec.root or not spec.root.is_dir():
            raise ValueError(f"Корень workspace изменился: {name}")
        info = spec.root.stat()
        identity = (info.st_dev, info.st_ino)
        existing = self._runtimes.get(name)
        if name in self._root_ids and self._root_ids[name] != identity:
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
            on_command_started=self._bind_resource_command,
        )
        self._runtimes[name] = runtime
        self._root_ids[name] = identity
        return runtime

    def health_payload(self) -> dict[str, Any]:
        with self._lock:
            self._refresh()
            payload: dict[str, Any] = {"status": "ok", "workspaces": list(self.config.workspaces)}
            if self._reload_error:
                payload["warnings"] = [self._reload_error]
            return payload

    def diagnostics_payload(self, kind: str) -> dict[str, Any]:
        from .workspace_diagnostics import resource_snapshot
        from .server import landlock_status_payload

        with self._lock:
            self._refresh()
            try:
                desired = MultiConfig.load(self.config.path)
            except (OSError, ValueError, RuntimeError):
                desired = None
            commands = []
            entries = []
            paths = []
            resource_status = self._resources.status(self.config.resources)
            resource_owners = {owner["workspace"] for item in resource_status for owner in item["owners"]}
            for name, spec in self.config.workspaces.items():
                runtime = self._runtimes.get(name)
                running = []
                starting = 0
                if runtime is not None:
                    with runtime.commands_lock:
                        starting = runtime.starting_commands
                        running = [
                            {"workspace": name, "command_id": _wrap(command.command_id, name),
                             "pid": command.process.pid, "elapsed_seconds": round(max(0, time.time() - command.started_at), 1)}
                            for command in runtime.commands.values() if command.process.poll() is None
                        ]
                calls = self._workspace_calls.get(name, 0)
                pending = ("remove" if name in self._pending_removals else
                           "update" if name in self._pending_updates else None)
                state = ("draining" if pending else "admin" if name in self._admin_busy else
                         "busy" if calls or running or starting or name in resource_owners
                         else "ready" if runtime else "idle")
                entries.append({"name": name, "state": state, "active_calls": calls,
                                "active_commands": len(running), "starting_commands": starting,
                                "policy_current": desired is not None and desired.workspaces.get(name) == spec,
                                **({"group": spec.group} if spec.group else {}),
                                **({"pending_action": pending} if pending else {})})
                commands.extend(running)
                paths.extend([str(spec.root), *spec.exec_write_roots])
                if spec.worktree_pool:
                    paths.append(str(spec.worktree_pool))
            payload = {"ok": True, "pid": os.getpid(), "landlock": landlock_status_payload(),
                       "workspaces": entries, "active_commands": len(commands),
                       "resources": resource_status, "groups": list(self.config.groups)}
            if self._reload_error or desired != self.config:
                # Текст ошибки может включать значения TOML; не отдавать его в диагностике.
                payload["configuration_pending"] = True
        if kind == "resources":
            payload.update(resource_snapshot(commands, paths))
        return payload

    def exposed_tool_names(self) -> list[str]:
        return list(TOOLS)

    def list_tools(self) -> dict[str, Any]:
        tools = []
        for name in TOOLS[:-4]:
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
        tools.append({
            "name": "workspace_context",
            "description": "Получить актуальные инструкции AGENTS.md и CLAUDE.md выбранного workspace.",
            "inputSchema": {"type": "object", "properties": {
                "workspace": {"type": "string", "default": self.config.default},
            }, "additionalProperties": False},
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        })
        tools.extend([
            {
                "name": "worktree_create",
                "description": "Создать и зарегистрировать worktree в разрешенном оператором каталоге родительского workspace.",
                "inputSchema": {"type": "object", "properties": {
                    "workspace": {"type": "string", "description": "Родительский workspace"},
                    "name": {"type": "string", "pattern": NAME.pattern},
                    "branch": {"type": "string", "minLength": 1},
                    "start": {"type": "string", "default": "HEAD"},
                    "description": {"type": "string", "default": ""},
                }, "required": ["workspace", "name", "branch"], "additionalProperties": False},
                "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
            },
            {
                "name": "worktree_remove",
                "description": "Удалить чистый, незанятый managed worktree и его регистрацию. Ветка сохраняется.",
                "inputSchema": {"type": "object", "properties": {
                    "workspace": {"type": "string", "description": "Имя managed worktree"},
                }, "required": ["workspace"], "additionalProperties": False},
                "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
            },
        ])
        tools.extend(external_tool_definitions())
        return {"tools": tools}

    def _instructions(self) -> str:
        # Не смешивать AGENTS.md разных проектов и не обходить ленивый запуск.
        return (
            f"Multi-workspace MCP. Workspace по умолчанию: {self.config.default}. "
            "Вызовите list_workspaces, явно передавайте workspace при работе с проектом. "
            "Перед изменениями вызовите workspace_context или прочитайте AGENTS.md и вложенные инструкции. "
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
        if name in EXTERNAL_TOOLS:
            with self._lock:
                if self._closed:
                    raise JsonRpcError(-32603, "MCP завершает работу")
                self._refresh()
                self._active_calls += 1
            try:
                return self._external.execute(name, args)
            finally:
                with self._idle:
                    self._active_calls -= 1
                    self._idle.notify_all()
        if name in {"worktree_create", "worktree_remove"}:
            return self._worktree_action(name, args)
        with self._lock:
            if self._closed:
                raise JsonRpcError(-32603, "MCP завершает работу")
            # Последний poll команды должен успеть получить результат до закрытия Runtime.
            retain = None
            if name in {"write_stdin", "kill_command", "read_output"}:
                try:
                    retain = _route(self.config, name, dict(args))
                except JsonRpcError:
                    pass
            self._refresh(retain_for=retain)
            if name == "list_workspaces":
                if args:
                    raise JsonRpcError(-32602, "list_workspaces не принимает аргументы")
                entries = [
                    {"name": key, "description": spec.description, "is_default": key == self.config.default,
                     **({"worktree_parent": spec.worktree_parent, "managed_worktree": spec.managed_worktree}
                        if spec.worktree_parent else {}),
                     **({"worktree_creation_enabled": True} if spec.worktree_pool else {}),
                     **({"group": spec.group} if spec.group else {}),
                     **({"resource_groups": sorted(spec.resource_rules)} if spec.resource_rules else {}),
                     **({"state": "draining", "pending_action": "remove"} if key in self._pending_removals else {}),
                     **({"state": "draining", "pending_action": "update"} if key in self._pending_updates else {})}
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
            if selected in self._admin_busy:
                return self._admin_failure("WORKSPACE_BUSY", "Идет операция с worktree", retryable=True)
            if (selected in self._pending_removals or selected in self._pending_updates) and name not in {
                "write_stdin", "kill_command", "read_output"
            }:
                return self._admin_failure("WORKSPACE_DRAINING", "Workspace ожидает смены конфигурации", retryable=True)
            try:
                runtime = self._runtime(selected)
            except (OSError, ValueError, RuntimeError, ToolFailure, subprocess.SubprocessError) as exc:
                return make_tool_result(name, {
                    "ok": False, "error": {
                        "code": "WORKSPACE_UNAVAILABLE", "message": str(exc),
                        "category": "environment", "retryable": True, "details": {"workspace": selected},
                    },
                }, is_error=True)
            lease = None
            if name == "exec_command" and isinstance(args.get("cmd"), str):
                rules = self.config.workspaces[selected].resource_rules
                groups = self._resources.matching(rules, args["cmd"])
                lease, blocked = self._resources.acquire(selected, groups, self.config.resources)
                if blocked:
                    return make_tool_result(name, {
                        "ok": False, "error": {
                            "code": "RESOURCE_BUSY",
                            "message": "Заняты ресурсы: " + ", ".join(item["name"] for item in blocked),
                            "category": "runtime", "retryable": True,
                            "details": {"resources": blocked},
                        },
                    }, is_error=True)
            self._active_calls += 1
            self._workspace_calls[selected] = self._workspace_calls.get(selected, 0) + 1
        # Не держим блокировку реестра во время выполнения инструмента.
        try:
            self._resource_local.lease = lease
            if name == "workspace_context":
                if args:
                    raise JsonRpcError(-32602, "Неизвестные аргументы workspace_context")
                from .project_context import load_project_context

                project = load_project_context(runtime.workspace.root)
                return make_tool_result(name, {
                    "ok": True, "workspace": selected, "summary": project.server_instructions(),
                    "root_files": [item.path for item in project.root_files],
                    "nested_files": list(project.nested_files), "warnings": list(project.warnings),
                }, is_error=False)
            return _result(name, runtime.call_tool(name, args, context=context), selected)
        finally:
            self._resource_local.lease = None
            with self._idle:
                if lease is not None:
                    lease.in_call = False
                self._resources.reap()
                self._active_calls -= 1
                self._workspace_calls[selected] -= 1
                if not self._workspace_calls[selected]:
                    del self._workspace_calls[selected]
                self._idle.notify_all()

    @staticmethod
    def _admin_failure(code: str, message: str, *, retryable: bool = False) -> dict[str, Any]:
        return make_tool_result("worktree", {
            "ok": False, "error": {"code": code, "message": message,
            "category": "runtime", "retryable": retryable, "details": {}},
        }, is_error=True)

    def _worktree_action(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        from .workspace_admin import remote_worktree

        allowed = {"workspace", "name", "branch", "start", "description"} if name == "worktree_create" else {"workspace"}
        required = {"workspace", "name", "branch"} if name == "worktree_create" else {"workspace"}
        if set(args) - allowed or not required <= args.keys() or not all(isinstance(v, str) for v in args.values()):
            raise JsonRpcError(-32602, "Некорректные аргументы worktree")
        if not all(args[key] for key in required) or any(len(value) > 1024 or "\x00" in value for value in args.values()):
            raise JsonRpcError(-32602, "Некорректные аргументы worktree")
        selected = args["workspace"]
        with self._lock:
            if self._closed:
                raise JsonRpcError(-32603, "MCP завершает работу")
            if self._admin_busy:
                return self._admin_failure("WORKSPACE_BUSY", "Другая операция worktree еще выполняется", retryable=True)
            self._refresh()
            if self._reload_error or not self.config.hot_reload:
                return self._admin_failure("CONFIG_UNAVAILABLE", "Нужна актуальная конфигурация с hot_reload")
            spec = self.config.workspaces.get(selected)
            if spec is None:
                raise JsonRpcError(-32602, "Неизвестный workspace")
            if name == "worktree_create":
                if spec.worktree_pool is None or not NAME.fullmatch(args["name"]):
                    return self._admin_failure("WORKTREE_DENIED", "Создание worktree не разрешено оператором или неверное имя")
                reserved = {selected, args["name"]}
                if args["name"] in self.config.workspaces:
                    return self._admin_failure("WORKSPACE_EXISTS", "Имя workspace уже зарегистрировано")
            else:
                if not spec.managed_worktree or spec.worktree_parent is None or selected == self.config.default:
                    return self._admin_failure("WORKTREE_DENIED", "Удаление разрешено только для managed worktree")
                reserved = {selected, spec.worktree_parent}
            # Изменение общей .git не совмещаем с активными MCP-операциями других worktree.
            parent_name = selected if name == "worktree_create" else spec.worktree_parent
            reserved.update(key for key, entry in self.config.workspaces.items()
                            if entry.worktree_parent == parent_name)
            if any(self._workspace_busy(item) for item in reserved):
                return self._admin_failure("WORKSPACE_BUSY", "Workspace занят вызовом или командой", retryable=True)
            snapshot = self.config
            self._admin_busy.update(reserved)
            self._active_calls += 1
        try:
            payload = remote_worktree(snapshot, name, args)
            return make_tool_result(name, payload, is_error=False)
        except (OSError, ValueError, RuntimeError, ToolFailure, subprocess.SubprocessError) as exc:
            return self._admin_failure("WORKTREE_FAILED", str(exc))
        finally:
            with self._idle:
                self._admin_busy.clear()
                self._active_calls -= 1
                self._refresh()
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
        self._external.close()
        self.telemetry.finish()