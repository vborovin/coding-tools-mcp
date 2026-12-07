"""Сверка регистрации workspace с Git без изменения рабочих деревьев."""

from __future__ import annotations

import contextlib
import json
import os
import stat
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from .multi_workspace import MultiConfig, NAME, _git_path, linked_git_dir


def _git_worktrees(root: Path) -> dict[Path, dict[str, Any]]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
    result = subprocess.run(
        ["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
         "worktree", "list", "--porcelain", "-z"],
        env=env, capture_output=True, timeout=30, check=True,
    )
    records: dict[Path, dict[str, Any]] = {}
    current: dict[str, Any] | None = None
    for token in result.stdout.split(b"\0"):
        if not token:
            current = None
            continue
        key, _, value = token.partition(b" ")
        if key == b"worktree":
            path = Path(os.fsdecode(value))
            if not path.is_absolute() or path in records:
                raise ValueError("Некорректный список Git worktree")
            current = {}
            records[path] = current
        elif current is not None:
            if key in {b"HEAD", b"branch"}:
                current[key.decode("ascii")] = os.fsdecode(value)
            elif key in {b"locked", b"prunable", b"detached", b"bare"}:
                current[key.decode("ascii")] = True
    if not records:
        raise ValueError("Git не вернул список worktree")
    return records


def _inspect_link(config: MultiConfig, parent: str, name: str, root: Path) -> bool:
    # Проверка без публикации временной регистрации и без checkout.
    from dataclasses import replace

    spec = config.workspaces[parent]
    child = replace(spec, root=root, worktree_parent=parent)
    temporary = replace(config, workspaces={**config.workspaces, name: child})
    try:
        return linked_git_dir(temporary, name) == spec.root / ".git"
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return False


def _path_kind(path: Path) -> str:
    # Не путать отсутствие каталога с ошибкой доступа или битой ссылкой.
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "invalid"
    return "directory" if stat.S_ISDIR(mode) else "invalid"


def scan(config: MultiConfig, parent_name: str | None = None) -> list[dict[str, Any]]:
    parents = {name: spec for name, spec in config.workspaces.items() if spec.worktree_parent is None}
    if parent_name is not None:
        if parent_name not in parents:
            raise ValueError("Нужен основной зарегистрированный workspace")
        parents = {parent_name: parents[parent_name]}
    rows: list[dict[str, Any]] = []
    for parent, spec in parents.items():
        children = {name: child for name, child in config.workspaces.items() if child.worktree_parent == parent}
        if not children and spec.worktree_pool is None:
            continue
        try:
            if (spec.root.resolve(strict=True) != spec.root
                or _git_path(spec.root, "--git-common-dir") != spec.root / ".git"
                or _git_path(spec.root, "--show-toplevel") != spec.root
                or (spec.root / ".git").is_symlink()):
                raise ValueError("Основной Git-репозиторий не подтвержден")
            records = _git_worktrees(spec.root)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            rows.append({"parent": parent, "state": "parent_unavailable", "path": str(spec.root)})
            continue
        registered = {child.root: name for name, child in children.items()}
        for root, name in sorted(registered.items()):
            record = records.get(root)
            kind = _path_kind(root)
            if kind == "invalid":
                state = "invalid_link"
            elif kind == "missing":
                state = "stale_git_metadata" if record is not None else "missing_worktree"
            elif record is None or not _inspect_link(config, parent, name, root):
                state = "invalid_link"
            else:
                state = "registered"
            rows.append({"parent": parent, "name": name, "path": str(root), "state": state,
                         "registered": True, **(record or {})})
        pool = spec.worktree_pool
        if pool is None:
            continue
        if _path_kind(pool) != "directory" or pool.resolve() != pool:
            rows.append({"parent": parent, "path": str(pool), "state": "pool_unavailable"})
            continue
        # Учитываем и каталоги без Git-метаданных, и записи Git без каталога.
        try:
            candidates = set(pool.iterdir()) | {root for root in records if root.parent == pool}
        except OSError:
            rows.append({"parent": parent, "path": str(pool), "state": "pool_unavailable"})
            continue
        for root in sorted(candidates - registered.keys()):
            name = root.name
            record = records.get(root)
            kind = _path_kind(root)
            if name in config.workspaces or not NAME.fullmatch(name):
                state = "name_conflict"
            elif kind == "invalid" and (root.is_symlink() or record is not None):
                state = "invalid_link"
            elif kind == "missing":
                state = "stale_git_metadata"
            elif record is None:
                state = "unmanaged_path"
            elif kind != "directory" or not _inspect_link(config, parent, name, root):
                state = "invalid_link"
            else:
                state = "orphan_worktree"
            rows.append({"parent": parent, "name": name, "path": str(root), "state": state,
                         "registered": False, **(record or {}),
                         **({"checkout_verified": False} if state == "orphan_worktree" else {})})
    return rows


def reconcile(path: Path, args: Any) -> int:
    from .workspace_admin import config_lock, _staged, _worktree_settings, _delete_entry

    action = "adopt" if args.adopt else "forget" if args.forget else None
    name = args.adopt or args.forget
    if action and not args.parent:
        raise ValueError("Для восстановления укажите родительский workspace")
    with config_lock(path, "edit"):
        # Восстановление только при остановленном сервере. Отчет доступен всегда.
        lock = config_lock(path, "serve", blocking=False) if action else contextlib.nullcontext()
        with lock:
            config = MultiConfig.load(path)
            rows = scan(config, args.parent)
            if action:
                matching = [row for row in rows if row.get("name") == name and row["parent"] == args.parent]
                expected = "orphan_worktree" if action == "adopt" else "missing_worktree"
                if len(matching) != 1 or matching[0]["state"] != expected:
                    raise ValueError("Восстановление не разрешено для текущего состояния worktree")
                row = matching[0]
                with path.open("rb") as stream:
                    document = tomllib.load(stream)
                entries = document["workspaces"]
                parent = config.workspaces[args.parent]
                if action == "adopt":
                    if (row.get("locked") or row.get("prunable") or row.get("detached")
                        or not row.get("branch", "").startswith("refs/heads/")):
                        raise ValueError("Нужен обычный worktree на ветке без locked/prunable")
                    root = Path(row["path"])
                    entries[name] = {
                        **_worktree_settings(parent, entries[args.parent], root),
                        "root": str(root), "description": f"Recovered worktree {name}",
                        "worktree_parent": args.parent, "managed_worktree": True,
                        "git_shared_write": parent.managed_worktree_git_write,
                    }
                else:
                    _delete_entry(name, config, entries)
                with _staged(path, document) as staged:
                    # Повторная сверка непосредственно перед публикацией.
                    if matching != [item for item in scan(config, args.parent) if item.get("name") == name]:
                        raise ValueError("Состояние Git изменилось; повторите сверку")
                    if action == "adopt":
                        linked_git_dir(MultiConfig.load(staged, target_path=path), name)
                    os.replace(staged, path)
                rows = scan(MultiConfig.load(path), args.parent)
            issues = sum(row["state"] != "registered" for row in rows)
            payload = {"ok": issues == 0, "issues": issues, "worktrees": rows,
                       **({"action": action, "workspace": name} if action else {}),
                       **({"warnings": ["Регистрация восстановлена без проверки полноты checkout и LFS."]}
                          if action == "adopt" else {})}
    if args.json:
        print(json.dumps(payload, ensure_ascii=True, indent=2))
    else:
        for row in rows:
            # repr исключает управляющие символы из имен файлов и путей.
            print(f"{row['parent']}\t{row['state']}\t{row.get('name', '-')!r}\t{row['path']!r}")
        for warning in payload.get("warnings", []):
            print("WARNING: " + warning)
        print(f"Расхождений: {issues}")
    return 0 if issues == 0 else 2
