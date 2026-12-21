"""Локальное и ограниченное удаленное администрирование workspace."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterator

from .multi_workspace import (
    CONFIG_FIELDS, EXTRA_FIELDS, MultiConfig, NAME, WorkspaceSpec,
    effective_workspace_fields, linked_git_dir, shared_cargo_target, workspace_group,
)


PRESET_FIELDS = CONFIG_FIELDS - {"root", "group", "worktree_parent", "git_shared_write", "managed_worktree"}
PRESET_TOKEN = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _load_presets(path: Path) -> dict[str, dict[str, Any]]:
    with path.open("rb") as stream:
        document = tomllib.load(stream)
    if set(document) != {"presets"} or not isinstance(document["presets"], dict):
        raise ValueError("Файл пресетов должен содержать только таблицу presets")
    presets = document["presets"]
    for name, fields in presets.items():
        if not NAME.fullmatch(name) or not isinstance(fields, dict) or set(fields) - PRESET_FIELDS:
            raise ValueError(f"Некорректный пресет: {name}")
    return presets


def _expand_preset(value: Any, variables: dict[str, str]) -> Any:
    if isinstance(value, str):
        def replace(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in variables:
                raise ValueError(f"Неизвестная переменная пресета: {name}")
            return variables[name]
        return PRESET_TOKEN.sub(replace, value)
    if isinstance(value, list):
        return [_expand_preset(item, variables) for item in value]
    if isinstance(value, dict):
        return {key: _expand_preset(item, variables) for key, item in value.items()}
    return value


def _preset_path(path: Path, args: argparse.Namespace) -> Path:
    return args.presets_file.expanduser() if args.presets_file else path.with_name("presets.toml")


def _prepare_directories(spec: WorkspaceSpec) -> list[Path]:
    # Не создавать каталоги чтения: их отсутствие означает ошибку настройки.
    for entry in spec.exec_allow_roots:
        if not Path(entry).is_dir():
            raise ValueError(f"Недоступен каталог чтения: {entry}")
    required = [Path(item) for item in spec.exec_write_roots]
    if spec.worktree_pool is not None:
        required.append(spec.worktree_pool)
    if spec.worktree_target_policy == "shared":
        required.append(shared_cargo_target(spec))
    missing: list[Path] = []
    for directory in dict.fromkeys(required):
        if directory.is_dir():
            continue
        if directory.exists():
            raise ValueError(f"Вместо каталога существует файл: {directory}")
        missing.append(directory)
    return missing


def _live_diagnostics(config: MultiConfig, kind: str) -> dict[str, Any]:
    host = f"[{config.host}]" if ":" in config.host else config.host
    request = urllib.request.Request(f"http://{host}:{config.port}/diagnostics/{kind}")
    token = os.environ.get("CODING_TOOLS_MCP_AUTH_TOKEN")
    if token:
        request.add_header("Authorization", "Bearer " + token)
    # Только loopback, без системного HTTP proxy и перенаправлений.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=5) as response:
            raw = response.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise ValueError("Ответ диагностики слишком большой")
            data = json.loads(raw)
    except urllib.error.HTTPError as exc:
        raise ValueError(f"Диагностика MCP недоступна: HTTP {exc.code}") from exc
    except (OSError, ValueError) as exc:
        raise ValueError("Не удалось получить диагностику MCP через loopback") from exc
    if not isinstance(data, dict) or data.get("ok") is not True:
        raise ValueError("Некорректный ответ диагностики MCP")
    return data


def _gib(value: Any) -> str:
    return f"{value / 1024**3:.2f} GiB" if isinstance(value, int) else "н/д"


def _diagnostics(config: MultiConfig, args: argparse.Namespace) -> int:
    from .workspace_diagnostics import doctor_workspace

    group = getattr(args, "group", None)
    if group is not None and group not in config.groups:
        raise ValueError(f"Неизвестная группа: {group}")
    if args.action == "doctor":
        names = [args.name] if args.name else list(config.workspaces)
        if any(name not in config.workspaces for name in names):
            raise ValueError("Неизвестный workspace")
        if group is not None:
            names = [name for name in names if config.workspaces[name].group == group]
        try:
            live = _live_diagnostics(config, "status")
            active = {item["name"]: item for item in live["workspaces"]}
        except ValueError:
            live = None
            active = {}
        reports = [doctor_workspace(config.workspaces[name], config=config, name=name) for name in names]
        for report in reports:
            spec = config.workspaces[report["workspace"]]
            if spec.group:
                report["group"] = spec.group
            item = active.get(report["workspace"])
            report["checks"].append({
                "check": "active_policy", "status": "ok" if item and item["policy_current"] else "warning",
                "detail": item["state"] if item else "Живая конфигурация недоступна",
            })
        payload = {"ok": all(report["ok"] for report in reports), "server_online": live is not None,
                   "reports": reports}
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            for report in reports:
                print(report["workspace"] + " (статическая диагностика хоста)")
                for item in report["checks"]:
                    print(f"  {item['status'].upper()} {item['check']} {item.get('detail', '')}".rstrip())
        return 0 if payload["ok"] else 2
    payload = _live_diagnostics(config, args.action)
    if args.action == "status" and group is not None:
        if "groups" not in payload:
            raise ValueError("Активный сервер не поддерживает группы; требуется обновление MCP")
        payload["workspaces"] = [item for item in payload["workspaces"] if item.get("group") == group]
        payload["active_commands"] = sum(item["active_commands"] for item in payload["workspaces"])
        payload["group"] = group
        # Ресурсы имеют глобальные лимиты, поэтому их владельцев не фильтруем.
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    if args.action == "status":
        print(f"MCP online, PID {payload['pid']}, активных команд: {payload['active_commands']}")
        for item in payload["workspaces"]:
            state = item["state"]
            if item.get("pending_action"):
                state += "/" + item["pending_action"]
            policy = "актуальна" if item["policy_current"] else "не подтверждена"
            print(f"{item['name']}\t{state}\tкоманд: {item['active_commands']}\t"
                  f"вызовов: {item['active_calls']}\tполитика: {policy}")
            if item.get("group"):
                print(f"  группа: {item['group']}")
        if payload.get("configuration_pending"):
            print("Конфигурация ожидает применения или содержит ошибку")
    else:
        mem = payload["memory"]
        print(f"CPU: {payload.get('cpu_count')}, load: {payload.get('load_average', 'н/д')}")
        print(f"RAM доступно: {_gib(mem.get('ram_available_bytes'))} / {_gib(mem.get('ram_total_bytes'))}")
        print(f"Swap свободно: {_gib(mem.get('swap_free_bytes'))} / {_gib(mem.get('swap_total_bytes'))}")
        print(f"RSS сервера: {_gib(payload.get('server_rss_bytes'))}")
        for disk in payload["disks"]:
            print(f"Диск {disk['path']}: {_gib(disk['free_bytes'])} / {_gib(disk['total_bytes'])} свободно")
        for item in payload["commands"]:
            print(f"{item['workspace']} PID {item['pid']}: {item['elapsed_seconds']} с, "
                  f"RSS {_gib(item.get('rss_bytes'))}, CPU-сек {item.get('cpu_seconds', 'н/д')}, "
                  f"{', '.join(item.get('build_tools', [])) or '-'}")
        for warning in payload.get("warnings", []):
            print("WARNING: " + warning)
    for resource in payload.get("resources", []):
        owners = ", ".join(
            item["workspace"] + (f" PID {item['pid']}" if "pid" in item else " (starting)")
            for item in resource["owners"]
        )
        print(f"Ресурс {resource['name']}: {resource['used']}/{resource['limit']}"
              + (f" - {owners}" if owners else ""))
    return 0


@contextlib.contextmanager
def config_lock(path: Path, purpose: str, *, blocking: bool = True) -> Iterator[None]:
    # Локальный менеджер рассчитан на Linux. Файл блокировки не удаляется,
    # иначе другой процесс может заблокировать новый inode под тем же именем.
    if os.name != "posix":
        raise ValueError("Multi workspace admin требует POSIX flock")
    import fcntl

    target = path.with_name(path.name + f".{purpose}.lock")
    fd = os.open(target, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise ValueError("Сервер использует конфигурацию; сначала остановите его") from exc
        yield
    finally:
        os.close(fd)


def _quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _scalar(value: Any) -> str:
    if isinstance(value, str):
        return _quote(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if type(value) is int:
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_scalar(item) for item in value) + "]"
    raise ValueError("Неподдерживаемое значение TOML")


def _toml(document: dict[str, Any]) -> str:
    lines: list[str] = []
    def visit(table: dict[str, Any], prefix: tuple[str, ...]) -> None:
        if prefix:
            lines.append("[" + ".".join(_quote(key) for key in prefix) + "]")
        for key, value in table.items():
            if not isinstance(value, dict):
                lines.append(f"{_quote(key)} = {_scalar(value)}")
        lines.append("")
        for key, value in table.items():
            if isinstance(value, dict):
                visit(value, (*prefix, key))
    visit(document, ())
    return "\n".join(lines)


@contextlib.contextmanager
def _staged(path: Path, document: dict[str, Any]) -> Iterator[Path]:
    # Сначала проверить полную будущую конфигурацию, затем заменить атомарно.
    fd, filename = tempfile.mkstemp(prefix=".workspaces-", suffix=".toml", dir=path.parent)
    temporary = Path(filename)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(_toml(document))
            stream.flush()
            os.fsync(stream.fileno())
        MultiConfig.load(temporary, target_path=path)
        yield temporary
    finally:
        temporary.unlink(missing_ok=True)


def _git(root: Path, *args: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    result = subprocess.run(
        ["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", *args],
        env=env, capture_output=True, text=True, timeout=180, check=True,
    )
    return result.stdout


def _new_name(name: str, entries: dict[str, Any]) -> None:
    if not NAME.fullmatch(name) or name in entries:
        raise ValueError(f"Некорректное или уже занятое имя: {name}")


def _delete_entry(name: str, config: MultiConfig, entries: dict[str, Any]) -> None:
    if name not in entries or name == config.default:
        raise ValueError("Нельзя удалить отсутствующий или основной workspace")
    if any(spec.worktree_parent == name for spec in config.workspaces.values()):
        raise ValueError("Сначала удалите связанные workspace worktree")
    del entries[name]


def _worktree_settings(
    parent: WorkspaceSpec, raw: dict[str, Any], root: Path,
) -> dict[str, Any]:
    """Единое наследование политики при создании через CLI и MCP."""
    inherited = {key: value for key, value in raw.items()
                 if key not in {"root", "description", "worktree_parent", "git_shared_write",
                                "worktree_pool", "managed_worktree_git_write", "managed_worktree",
                                "worktree_target_policy", "resource_rules", "group"}}
    env_set = dict(parent.shell.set)
    if parent.worktree_target_policy == "shared":
        target = shared_cargo_target(parent)
        if not target.is_dir():
            raise ValueError(f"Сначала создайте общий CARGO_TARGET_DIR: {target}")
        env_set["CARGO_TARGET_DIR"] = str(target)
        if "shell_env_set_extra" in inherited or (parent.group and "shell_env_set" not in inherited):
            inherited["shell_env_set_extra"] = {
                **inherited.get("shell_env_set_extra", {}), "CARGO_TARGET_DIR": str(target),
            }
        else:
            inherited["shell_env_set"] = env_set
        if "exec_write_roots_extra" in inherited or (parent.group and "exec_write_roots" not in inherited):
            inherited["exec_write_roots_extra"] = list(dict.fromkeys(
                (*inherited.get("exec_write_roots_extra", []), str(target))
            ))
        else:
            inherited["exec_write_roots"] = list(dict.fromkeys((*parent.exec_write_roots, str(target))))
    elif parent.worktree_target_policy == "isolated" and "CARGO_TARGET_DIR" in env_set:
        env_set["CARGO_TARGET_DIR"] = str(root / "target")
        if "shell_env_set_extra" in inherited or (parent.group and "shell_env_set" not in inherited):
            inherited["shell_env_set_extra"] = {
                **inherited.get("shell_env_set_extra", {}), "CARGO_TARGET_DIR": str(root / "target"),
            }
        else:
            inherited["shell_env_set"] = env_set
    return inherited


def _update_fields(fields: dict[str, Any], defaults: dict[str, Any], args: argparse.Namespace,
                   *, prefer_extra: bool = False) -> None:
    effective = effective_workspace_fields(defaults, fields)
    if args.allow_network is not None:
        fields["allow_network"] = args.allow_network
    if args.resource_rule or args.remove_resource_rule:
        rules = {key: list(value) for key, value in fields.get("resource_rules", defaults.get("resource_rules", {})).items()}
        for name in args.remove_resource_rule:
            rules.pop(name, None)
        for assignment in args.resource_rule:
            name, sep, pattern = assignment.partition("=")
            if not sep or not NAME.fullmatch(name) or not pattern:
                raise ValueError("Ожидается --resource-rule NAME=REGEX")
            rules[name] = list(dict.fromkeys((*rules.get(name, []), pattern)))
        fields["resource_rules"] = rules
    for key, additions, removals in (
        ("exec_allow_roots", args.add_read_root, args.remove_read_root),
        ("exec_write_roots", args.add_write_root, args.remove_write_root),
    ):
        if not additions and not removals:
            continue
        current = [str(Path(item).expanduser().resolve()) for item in effective.get(key, [])]
        def canonical(path: str) -> str:
            entry = Path(path).expanduser()
            if not entry.is_absolute():
                raise ValueError(f"Ожидается абсолютный путь: {path}")
            return str(entry.resolve())
        excluded = {canonical(item) for item in removals}
        added = [canonical(item) for item in additions]
        extra = EXTRA_FIELDS[key]
        if prefer_extra and key not in fields:
            if excluded.intersection(canonical(item) for item in defaults.get(key, [])):
                raise ValueError(f"Для удаления наследуемого {key} задайте явное переопределение в TOML")
            fields.setdefault(extra, [])
        inherited = {canonical(item) for item in defaults.get(key, [])} if extra in fields else set()
        if extra in fields and not excluded.intersection(inherited):
            fields[extra] = list(dict.fromkeys(
                [canonical(item) for item in fields[extra] if canonical(item) not in excluded] + added
            ))
        else:
            fields.pop(extra, None)
            fields[key] = list(dict.fromkeys([item for item in current if item not in excluded] + added))
    if args.set_env or args.unset_env:
        extra = "shell_env_set_extra"
        if prefer_extra and "shell_env_set" not in fields:
            if set(args.unset_env).intersection(defaults.get("shell_env_set", {})):
                raise ValueError("Для удаления наследуемой переменной задайте явный shell_env_set в TOML")
            fields.setdefault(extra, {})
        keep_extra = extra in fields and not set(args.unset_env).intersection(defaults.get("shell_env_set", {}))
        env = dict(fields[extra] if keep_extra else effective.get("shell_env_set", {}))
        for key in args.unset_env:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                raise ValueError(f"Некорректное имя переменной: {key}")
            env.pop(key, None)
        for assignment in args.set_env:
            key, sep, value = assignment.partition("=")
            if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                raise ValueError("Ожидается --set-env KEY=VALUE")
            env[key] = value
        if keep_extra:
            fields[extra] = env
        else:
            fields.pop(extra, None)
            fields["shell_env_set"] = env


def _edit(path: Path, args: argparse.Namespace) -> None:
    with config_lock(path, "edit"):
        config = MultiConfig.load(path)
        with path.open("rb") as stream:
            document = tomllib.load(stream)
        entries = document["workspaces"]
        if args.action in {"group-add", "group-update", "group-remove"}:
            groups = document.setdefault("groups", {})
            if args.action == "group-add":
                _new_name(args.name, groups)
                groups[args.name] = {}
            elif args.name not in groups:
                raise ValueError(f"Неизвестная группа: {args.name}")
            if args.action == "group-remove":
                if any(spec.group == args.name for spec in config.workspaces.values()):
                    raise ValueError("Нельзя удалить используемую группу")
                del groups[args.name]
            else:
                policy = groups[args.name]
                if args.permission_mode:
                    policy["permission_mode"] = args.permission_mode
                _update_fields(policy, document.get("defaults", {}), args, prefer_extra=True)
            with _staged(path, document) as staged:
                if args.dry_run:
                    print(_toml({"groups": {args.name: groups[args.name]}}).rstrip()
                          if args.name in groups else f"# Удаление группы {args.name}")
                    return
                os.replace(staged, path)
        elif args.action == "resource-limit":
            document.setdefault("resources", {})[args.name] = {"limit": args.limit}
            with _staged(path, document) as staged:
                if args.dry_run:
                    print(_toml({"resources": {args.name: {"limit": args.limit}}}).rstrip())
                    return
                os.replace(staged, path)
        elif args.action in {"add", "update"}:
            if args.action == "add":
                _new_name(args.name, entries)
                root = Path(args.root).expanduser().resolve(strict=True)
                fields: dict[str, Any] = {}
            else:
                if args.name not in entries:
                    raise ValueError(f"Неизвестный workspace: {args.name}")
                root = config.workspaces[args.name].root
                fields = dict(entries[args.name])
            if not root.is_dir():
                raise ValueError("Workspace должен быть директорией")
            if args.preset:
                presets = _load_presets(_preset_path(path, args))
                if args.preset not in presets:
                    raise ValueError(f"Неизвестный пресет: {args.preset}")
                preset = _expand_preset(presets[args.preset], {
                    "root": str(root), "name": args.name, "home": str(Path.home()),
                })
                effective_workspace_fields(document.get("defaults", {}), preset)
                for key, extra in EXTRA_FIELDS.items():
                    if key in preset:
                        fields.pop(extra, None)
                    if extra in preset:
                        fields.pop(key, None)
                fields.update(preset)
            fields["root"] = str(root)
            if args.description is not None:
                fields["description"] = args.description
            else:
                fields.setdefault("description", "")
            entries[args.name] = fields
            if args.group is not None or args.no_group:
                if fields.get("worktree_parent"):
                    raise ValueError("Worktree наследует группу родителя")
                if args.no_group:
                    fields.pop("group", None)
                else:
                    fields["group"] = args.group
            groups = document.get("groups", {})
            group = workspace_group(entries, groups, args.name)
            defaults = document.get("defaults", {})
            base = effective_workspace_fields(defaults, groups[group]) if group else defaults
            if args.permission_mode:
                entries[args.name]["permission_mode"] = args.permission_mode
            _update_fields(fields, base, args, prefer_extra=group is not None)
            with _staged(path, document) as staged:
                spec = MultiConfig.load(staged, target_path=path).workspaces[args.name]
                missing = _prepare_directories(spec)
                if missing and not args.prepare:
                    raise ValueError("Сначала создайте каталоги или укажите --prepare: "
                                     + ", ".join(map(str, missing)))
                if args.dry_run:
                    print("# Эффективная запись с учетом defaults и группы")
                    effective = effective_workspace_fields(base, fields)
                    print(_toml({"workspaces": {args.name: effective}}).rstrip())
                    for directory in missing:
                        print(f"# Будет создан каталог: {directory}")
                    return
                for directory in missing:
                    directory.mkdir(parents=True, exist_ok=True)
                os.replace(staged, path)
        elif args.action == "remove":
            # Удаляем только регистрацию. Runtime сам проверяет активные операции.
            _delete_entry(args.name, config, entries)
            with _staged(path, document) as staged:
                os.replace(staged, path)
        elif args.action == "worktree-add":
            _new_name(args.name, entries)
            parent = config.workspaces.get(args.parent)
            if parent is None or parent.worktree_parent is not None:
                raise ValueError("Нужен основной зарегистрированный репозиторий")
            root = Path(args.root).expanduser().resolve()
            if root.exists() or not root.parent.is_dir():
                raise ValueError("Путь worktree должен отсутствовать, а его родитель существовать")
            if args.start.startswith("-") or args.branch.startswith("-"):
                raise ValueError("Некорректная ветка или ревизия")
            _git(parent.root, "check-ref-format", "--branch", args.branch)
            commit = _git(parent.root, "rev-parse", "--verify", args.start + "^{commit}").strip()
            inherited = _worktree_settings(parent, entries[args.parent], root)
            entries[args.name] = {
                **inherited, "root": str(root), "description": args.description or f"Worktree {args.branch}",
                "worktree_parent": args.parent, "git_shared_write": args.git_shared_write,
            }
            with _staged(path, document) as staged:
                _git(parent.root, "worktree", "add", "-b", args.branch, "--", str(root), commit)
                try:
                    linked_git_dir(MultiConfig.load(staged, target_path=path), args.name)
                    os.replace(staged, path)
                except BaseException:
                    # Не удаляем пользовательские изменения и не удаляем ветку.
                    try:
                        _git(parent.root, "worktree", "remove", "--", str(root))
                    except (OSError, subprocess.SubprocessError):
                        print(f"Не удалось откатить worktree: {root}", file=sys.stderr)
                    raise
        elif args.action == "worktree-remove":
            with config_lock(path, "serve", blocking=False):
                spec = config.workspaces.get(args.name)
                if spec is None or spec.worktree_parent is None:
                    raise ValueError("Workspace не является зарегистрированным worktree")
                linked_git_dir(config, args.name)
                parent = config.workspaces[spec.worktree_parent]
                _delete_entry(args.name, config, entries)
                with _staged(path, document) as staged:
                    # Без --force: Git сам откажет при незакоммиченных изменениях.
                    _git(parent.root, "worktree", "remove", "--", str(spec.root))
                    os.replace(staged, path)
        else:
            raise ValueError("Неизвестная операция")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="coding-tools-mcp workspace")
    default = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "coding-tools-mcp/workspaces.toml"
    parser.add_argument("--config", type=Path, default=default)
    sub = parser.add_subparsers(dest="action", required=True)
    listing = sub.add_parser("list")
    listing.add_argument("--group")
    sub.add_parser("groups")
    group_add = sub.add_parser("group-add")
    group_update = sub.add_parser("group-update")
    group_remove = sub.add_parser("group-remove")
    for action in (group_add, group_update, group_remove):
        action.add_argument("name")
    group_remove.add_argument("--dry-run", action="store_true")
    sub.add_parser("validate")
    resource_limit = sub.add_parser("resource-limit")
    resource_limit.add_argument("name")
    resource_limit.add_argument("limit", type=int)
    resource_limit.add_argument("--dry-run", action="store_true")
    reconcile_parser = sub.add_parser("reconcile")
    reconcile_parser.add_argument("parent", nargs="?")
    reconcile_parser.add_argument("--json", action="store_true")
    recovery = reconcile_parser.add_mutually_exclusive_group()
    recovery.add_argument("--adopt", metavar="NAME")
    recovery.add_argument("--forget", metavar="NAME")
    for action_name in ("status", "doctor", "resources"):
        diagnostic = sub.add_parser(action_name)
        diagnostic.add_argument("--json", action="store_true")
        if action_name in ("status", "doctor"):
            diagnostic.add_argument("--group")
        if action_name == "doctor":
            diagnostic.add_argument("name", nargs="?")
    presets = sub.add_parser("presets")
    presets.add_argument("--presets-file", type=Path)
    add = sub.add_parser("add")
    update = sub.add_parser("update")
    add.add_argument("name")
    add.add_argument("root", nargs="?", default=".")
    update.add_argument("name")
    for action in (add, update):
        membership = action.add_mutually_exclusive_group()
        membership.add_argument("--group")
        membership.add_argument("--no-group", action="store_true")
        action.add_argument("--description")
        action.add_argument("--preset")
        action.add_argument("--presets-file", type=Path)
        action.add_argument("--prepare", action="store_true", help="Создать недостающие каталоги записи, worktree и общего target")
    for action in (add, update, group_add, group_update):
        action.add_argument("--permission-mode", choices=("safe", "trusted"))
        action.add_argument("--allow-network", action=argparse.BooleanOptionalAction, default=None)
        action.add_argument("--add-read-root", action="append", default=[])
        action.add_argument("--remove-read-root", action="append", default=[])
        action.add_argument("--add-write-root", action="append", default=[])
        action.add_argument("--remove-write-root", action="append", default=[])
        action.add_argument("--set-env", action="append", default=[])
        action.add_argument("--unset-env", action="append", default=[])
        action.add_argument("--resource-rule", action="append", default=[])
        action.add_argument("--remove-resource-rule", action="append", default=[])
        action.add_argument("--dry-run", action="store_true", help="Проверить и показать запись без изменения конфигурации")
    remove = sub.add_parser("remove")
    remove.add_argument("name")
    worktree = sub.add_parser("worktree-add")
    worktree.add_argument("parent")
    worktree.add_argument("name")
    worktree.add_argument("root")
    worktree.add_argument("--branch", required=True)
    worktree.add_argument("--start", default="HEAD")
    worktree.add_argument("--description", default="")
    worktree.add_argument("--git-shared-write", action="store_true")
    wt_remove = sub.add_parser("worktree-remove")
    wt_remove.add_argument("name")
    args = parser.parse_args(argv)
    try:
        path = args.config.expanduser().resolve(strict=True)
        config = MultiConfig.load(path)
        if args.action == "list":
            if args.group is not None and args.group not in config.groups:
                raise ValueError(f"Неизвестная группа: {args.group}")
            for name, spec in config.workspaces.items():
                if args.group is not None and spec.group != args.group:
                    continue
                suffix = " (default)" if name == config.default else ""
                print(f"{name}{suffix}\t{spec.root}\t{spec.description}"
                      + (f"\tgroup={spec.group}" if spec.group else ""))
        elif args.action == "groups":
            for group in config.groups:
                members = [name for name, spec in config.workspaces.items() if spec.group == group]
                print(f"{group}\t{len(members)}\t" + ", ".join(members))
        elif args.action == "reconcile":
            from .workspace_reconcile import reconcile

            return reconcile(path, args)
        elif args.action in {"status", "doctor", "resources"}:
            return _diagnostics(config, args)
        elif args.action == "presets":
            for name in sorted(_load_presets(_preset_path(path, args))):
                print(name)
        elif args.action == "validate":
            for name, spec in config.workspaces.items():
                if not spec.root.is_dir():
                    raise ValueError(f"Недоступен workspace: {name}")
                linked_git_dir(config, name)
            print("Конфигурация валидна")
        else:
            _edit(path, args)
            if not getattr(args, "dry_run", False):
                print("Конфигурация обновлена")
        return 0
    except subprocess.CalledProcessError as exc:
        print(f"ERROR: git завершился с кодом {exc.returncode}: {exc.stderr}", file=sys.stderr)
        return 2
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

def _managed_git(root: Path, common: Path, child: Path, scratch: Path, *args: str,
                 remove: bool = False, allow_missing: bool = False, lfs: bool = False) -> str:
    """Фиксированные Git-операции под Landlock, без глобального Git config."""
    import shlex
    import shutil
    from .server import (
        LANDLOCK_ACCESS_FS_REMOVE_DIR, add_landlock_path, guard_allow_roots,
        landlock_abi_version, landlock_exec_argv, open_landlock_ruleset,
    )

    if landlock_abi_version() < 3:
        raise ValueError("Для managed worktree нужен Landlock ABI >= 3")
    git = shutil.which("git", path=os.defpath + ":/usr/local/bin")
    if git is None:
        raise ValueError("Git не найден")
    env = {
        "PATH": os.defpath + ":/usr/local/bin", "HOME": str(scratch), "TMPDIR": str(scratch),
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C",
        "GIT_LFS_SKIP_SMUDGE": "1", "GIT_NO_LAZY_FETCH": "1",
    }
    fd = open_landlock_ruleset(
        root, guard_allow_roots(()), write_roots=[common, child, scratch], workspace_writable=False,
    )
    try:
        if remove:
            # Право удалить корневой каталог, без записи файлов в соседних worktree.
            add_landlock_path(fd, child.parent, LANDLOCK_ACCESS_FS_REMOVE_DIR)
        argv = [git, "-C", str(root), "-c", "core.hooksPath=/dev/null",
                "-c", "core.fsmonitor=false", "-c", "submodule.recurse=false",
                "-c", "protocol.allow=never", "-c", "maintenance.auto=false", "-c", "gc.auto=0"]
        if lfs:
            # Фиксированные команды вместо произвольных значений из Git config.
            argv += ["-c", "filter.lfs.clean=git-lfs clean -- %f",
                     "-c", "filter.lfs.smudge=git-lfs smudge --skip -- %f",
                     "-c", "filter.lfs.process=git-lfs filter-process --skip",
                     "-c", "filter.lfs.required=true",
                     "-c", f"lfs.storage={common / 'lfs'}",
                     "-c", "lfs.fetchinclude=", "-c", "lfs.fetchexclude="]
        argv += args
        result = subprocess.run(
            landlock_exec_argv(fd, shlex.join(argv)), cwd=root, env=env, pass_fds=(fd,),
            capture_output=True, text=True, timeout=180,
        )
        if result.returncode != 0 and not (allow_missing and result.returncode == 1):
            raise ValueError(f"Git: {result.stderr.strip()[:2000] or result.returncode}")
        return result.stdout
    finally:
        os.close(fd)


_LFS_FILTER_VALUES = {
    "filter.lfs.clean": {"git-lfs clean -- %f"},
    "filter.lfs.smudge": {"git-lfs smudge -- %f", "git-lfs smudge --skip -- %f"},
    "filter.lfs.process": {"git-lfs filter-process", "git-lfs filter-process --skip"},
    "filter.lfs.required": {"true", "false"},
}


def _managed_filter_policy(root: Path, common: Path, child: Path, scratch: Path) -> bool:
    """Разрешаем только стандартную конфигурацию LFS, без расширений."""
    config = _managed_git(root, common, child, scratch, "config", "--null",
                          "--get-regexp", r"^(filter\.|lfs\.extension\.|lfs\.storage$)",
                          allow_missing=True)
    enabled = False
    for entry in config.split("\0"):
        if not entry:
            continue
        key, sep, value = entry.partition("\n")
        if not sep:
            raise ValueError("Некорректная запись Git config")
        if key == "lfs.storage":
            # Относительный путь Git LFS интерпретирует относительно .git.
            storage = Path(value)
            if not storage.is_absolute():
                storage = common / storage
            if storage.resolve() != (common / "lfs").resolve():
                raise ValueError("Managed worktree поддерживает только общее .git/lfs")
            continue
        if key not in _LFS_FILTER_VALUES or value not in _LFS_FILTER_VALUES[key]:
            raise ValueError(f"Managed worktree не поддерживает нестандартный Git filter или LFS extension: {key}")
        enabled = True
    if enabled:
        import shutil

        if shutil.which("git-lfs", path=os.defpath + ":/usr/local/bin") is None:
            raise ValueError("Для managed worktree с LFS требуется git-lfs")
        if (common / "lfs").resolve() != common / "lfs":
            raise ValueError("Символьная ссылка на внешнее хранилище Git LFS не поддерживается")
    return enabled


def remote_worktree(snapshot: MultiConfig, action: str, args: dict[str, str]) -> dict[str, Any]:
    """Администрирование только заранее разрешенных рабочих деревьев."""
    from .multi_workspace import _git_path
    from .server import runtime_parent_root

    path = snapshot.path
    with config_lock(path, "edit"):
        config = MultiConfig.load(path)
        if config != snapshot:
            raise ValueError("Конфигурация изменилась; повторите операцию")
        with path.open("rb") as stream:
            document = tomllib.load(stream)
        entries = document["workspaces"]
        create = action == "worktree_create"
        name = args["name"] if create else args["workspace"]
        parent_name = args["workspace"] if create else config.workspaces[name].worktree_parent
        if parent_name is None:
            raise ValueError("Нет родительского workspace")
        parent = config.workspaces[parent_name]
        pool = parent.worktree_pool
        if pool is None or pool.resolve(strict=True) != pool or not pool.is_dir():
            raise ValueError("Каталог managed worktree не настроен или изменился")
        child = pool / name
        common = parent.root / ".git"
        if (parent.root.resolve(strict=True) != parent.root
            or _git_path(parent.root, "--git-common-dir") != common
            or _git_path(parent.root, "--show-toplevel") != parent.root
            or common.is_symlink() or not common.is_dir()):
            raise ValueError("Нужен обычный основной Git-репозиторий")
        runtime_root = runtime_parent_root()
        runtime_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="worktree-admin-", dir=runtime_root) as tmp:
            scratch = Path(tmp)
            if create:
                _new_name(name, entries)
                branch = args["branch"]
                start = args.get("start", "HEAD")
                if branch.startswith("-") or start.startswith("-") or not start:
                    raise ValueError("Некорректная ветка или ревизия")
                if child.exists() or child.is_symlink():
                    raise ValueError("Каталог worktree уже существует")
                inherited = _worktree_settings(parent, entries[parent_name], child)
                entries[name] = {
                    **inherited, "root": str(child),
                    "description": args.get("description") or f"Worktree {branch}",
                    "worktree_parent": parent_name, "managed_worktree": True,
                    "git_shared_write": parent.managed_worktree_git_write,
                }
                with _staged(path, document) as staged:
                    child.mkdir(mode=0o700)
                    added = False
                    filters_checked = False
                    lfs_enabled = False
                    missing_lfs = 0
                    try:
                        def git(*argv: str, allow_missing: bool = False) -> str:
                            return _managed_git(parent.root, common, child, scratch, *argv,
                                                allow_missing=allow_missing)

                        lfs_enabled = _managed_filter_policy(parent.root, common, child, scratch)
                        git("check-ref-format", "--branch", branch)
                        commit = git("rev-parse", "--verify", "--end-of-options", start + "^{commit}").strip()
                        # До checkout проверяем effective config именно нового worktree.
                        git("worktree", "add", "--no-checkout", "-b", branch, "--", str(child), commit)
                        added = True
                        linked_git_dir(MultiConfig.load(staged, target_path=path), name)
                        lfs_enabled = _managed_filter_policy(child, common, child, scratch) or lfs_enabled
                        filters_checked = True
                        _managed_git(child, common, child, scratch, "reset", "--hard", "HEAD", lfs=lfs_enabled)
                        if lfs_enabled:
                            # checkout восстанавливает только локальные объекты, не выполняет fetch.
                            _managed_git(child, common, child, scratch, "lfs", "checkout", lfs=True)
                            files = _managed_git(child, common, child, scratch, "lfs", "ls-files", "--long", lfs=True)
                            missing_lfs = sum(bool(re.match(r"^[0-9a-f]{64} - ", line)) for line in files.splitlines())
                        os.replace(staged, path)
                    except BaseException:
                        # Ветку не удаляем. При ошибке оставляем данные, которые нельзя безопасно убрать.
                        try:
                            if added and filters_checked:
                                _managed_git(parent.root, common, child, scratch,
                                             "worktree", "remove", "--", str(child), remove=True, lfs=lfs_enabled)
                            elif not added:
                                child.rmdir()
                        except (OSError, ValueError, subprocess.SubprocessError):
                            pass
                        raise
                payload: dict[str, Any] = {"ok": True, "workspace": name, "root": str(child), "branch": branch,
                           "summary": f"Создан и зарегистрирован workspace {name} ({branch})"}
                if lfs_enabled:
                    payload["lfs_missing"] = missing_lfs
                    if missing_lfs:
                        warning = f"Нет локальных LFS-объектов для {missing_lfs} файлов; оставлены указатели"
                        payload["warnings"] = [warning]
                        payload["summary"] += "\n" + warning
                return payload
            spec = config.workspaces[name]
            if not spec.managed_worktree or spec.root != child or linked_git_dir(config, name) != common:
                raise ValueError("Нельзя удалить незарегистрированное или чужое рабочее дерево")
            _delete_entry(name, config, entries)
            with _staged(path, document) as staged:
                lfs_enabled = _managed_filter_policy(child, common, child, scratch)
                parent_lfs = _managed_filter_policy(parent.root, common, child, scratch)
                # Git проверяет изменения и не удаляет ветку. --force не используется.
                _managed_git(parent.root, common, child, scratch,
                             "worktree", "remove", "--", str(child), remove=True, lfs=lfs_enabled or parent_lfs)
                os.replace(staged, path)
            return {"ok": True, "workspace": name, "root": str(child),
                    "summary": f"Удален managed worktree {name}; ветка сохранена"}