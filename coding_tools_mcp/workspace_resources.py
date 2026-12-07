"""Координация именованных ресурсов команд в одном MultiRuntime."""

from __future__ import annotations

import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .processes import CommandRun


def _process_group_alive(command: CommandRun) -> bool:
    if command.process.poll() is None:
        return True
    if sys.platform != "linux" or not hasattr(os, "killpg"):
        return False
    group = command.process.pid
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    # Оболочка могла завершиться раньше компилятора. Зомби не занимают
    # вычислительный ресурс, а PID группы сам по себе еще может существовать.
    found = False
    try:
        for path in Path("/proc").iterdir():
            if not path.name.isdecimal():
                continue
            try:
                raw = (path / "stat").read_text(encoding="utf-8", errors="replace")
                fields = raw[raw.rindex(")") + 2:].split()
                if int(fields[2]) != group or int(fields[3]) != group:
                    continue
                found = True
                if fields[0] not in {"Z", "X", "x"}:
                    return True
            except (OSError, ValueError, IndexError):
                continue
    except OSError:
        return True
    if found:
        return False
    # Если группа исчезла за время обхода, освобождаем ресурс. Если ее
    # процессы не удалось увидеть, не считаем недоступность доказательством выхода.
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


@dataclass
class ResourceLease:
    workspace: str
    names: tuple[str, ...]
    started_at: float
    command: CommandRun | None = None
    in_call: bool = True


class ResourceCoordinator:
    """Все операции вызываются под блокировкой реестра MultiRuntime."""

    def __init__(self) -> None:
        self.leases: list[ResourceLease] = []

    def reap(self) -> None:
        self.leases = [
            lease for lease in self.leases
            if lease.in_call or (lease.command is not None and _process_group_alive(lease.command))
        ]

    def busy(self, workspace: str) -> bool:
        self.reap()
        return any(lease.workspace == workspace for lease in self.leases)

    def matching(self, rules: dict[str, tuple[str, ...]], command: str) -> tuple[str, ...]:
        return tuple(sorted(name for name, patterns in rules.items()
                            if any(re.search(pattern, command) for pattern in patterns)))

    def acquire(self, workspace: str, names: tuple[str, ...],
                limits: dict[str, int]) -> tuple[ResourceLease | None, list[dict[str, Any]]]:
        if not names:
            return None, []
        status = self.status(limits)
        blocked = [item for item in status if item["name"] in names and item["used"] >= item["limit"]]
        if blocked:
            return None, blocked
        lease = ResourceLease(workspace, names, time.monotonic())
        self.leases.append(lease)
        return lease, []

    def status(self, limits: dict[str, int]) -> list[dict[str, Any]]:
        self.reap()
        result = []
        for name, limit in sorted(limits.items()):
            owners = []
            for lease in self.leases:
                if name not in lease.names:
                    continue
                owner: dict[str, Any] = {
                    "workspace": lease.workspace,
                    "elapsed_seconds": round(max(0, time.monotonic() - lease.started_at), 1),
                }
                if lease.command is None:
                    owner["state"] = "starting"
                else:
                    owner["state"] = ("running" if lease.command.process.poll() is None
                                      else "finishing" if lease.in_call else "children_running")
                    owner["command_id"] = f"mws~{lease.workspace}~{lease.command.command_id}"
                    owner["pid"] = lease.command.process.pid
                owners.append(owner)
            result.append({"name": name, "limit": limit, "used": len(owners), "owners": owners})
        return result
