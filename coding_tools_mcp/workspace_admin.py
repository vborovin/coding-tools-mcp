"""Локальное администрирование. Не публикуется как MCP-инструмент."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any, Iterator

from .multi_workspace import MultiConfig, NAME, linked_git_dir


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
        MultiConfig.load(temporary)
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


def _edit(path: Path, args: argparse.Namespace) -> None:
    with config_lock(path, "edit"):
        config = MultiConfig.load(path)
        with path.open("rb") as stream:
            document = tomllib.load(stream)
        entries = document["workspaces"]
        if args.action == "add":
            _new_name(args.name, entries)
            root = Path(args.root).expanduser().resolve(strict=True)
            if not root.is_dir():
                raise ValueError("Workspace должен быть директорией")
            entries[args.name] = {"root": str(root), "description": args.description}
            if args.permission_mode:
                entries[args.name]["permission_mode"] = args.permission_mode
            with _staged(path, document) as staged:
                os.replace(staged, path)
        elif args.action == "remove":
            # Удаление регистрации не удаляет файлы и разрешено только offline.
            with config_lock(path, "serve", blocking=False):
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
            inherited = {key: value for key, value in entries[args.parent].items()
                         if key not in {"root", "description", "worktree_parent", "git_shared_write"}}
            entries[args.name] = {
                **inherited, "root": str(root), "description": args.description or f"Worktree {args.branch}",
                "worktree_parent": args.parent, "git_shared_write": args.git_shared_write,
            }
            with _staged(path, document) as staged:
                _git(parent.root, "worktree", "add", "-b", args.branch, "--", str(root), commit)
                try:
                    linked_git_dir(MultiConfig.load(staged), args.name)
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
    sub.add_parser("list")
    sub.add_parser("validate")
    add = sub.add_parser("add")
    add.add_argument("name")
    add.add_argument("root")
    add.add_argument("--description", default="")
    add.add_argument("--permission-mode", choices=("safe", "trusted"))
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
            for name, spec in config.workspaces.items():
                suffix = " (default)" if name == config.default else ""
                print(f"{name}{suffix}\t{spec.root}\t{spec.description}")
        elif args.action == "validate":
            for name, spec in config.workspaces.items():
                if not spec.root.is_dir():
                    raise ValueError(f"Недоступен workspace: {name}")
                linked_git_dir(config, name)
            print("Конфигурация валидна")
        else:
            _edit(path, args)
            print("Конфигурация обновлена")
        return 0
    except subprocess.CalledProcessError as exc:
        print(f"ERROR: git завершился с кодом {exc.returncode}: {exc.stderr}", file=sys.stderr)
        return 2
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
