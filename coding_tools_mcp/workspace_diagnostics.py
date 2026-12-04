"""Диагностика локального оператора без вывода аргументов команд и секретов."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


BUILD_TOOLS = {"cargo", "rustc", "dotnet", "msbuild", "go", "gcc", "g++",
               "clang", "clang++", "cc1", "cc1plus", "ninja", "make", "cmake", "node"}
CACHE_VARIABLES = ("CARGO_HOME", "CARGO_TARGET_DIR", "RUSTUP_HOME", "NUGET_PACKAGES",
                   "NUGET_SCRATCH", "GOMODCACHE", "GOCACHE")


def _process_stat(path: Path) -> dict[str, Any]:
    # comm может содержать пробелы и скобки; числовые поля начинаются после последней скобки.
    raw = path.read_text(encoding="utf-8", errors="replace")
    left, right = raw.index("("), raw.rindex(")")
    fields = raw[right + 2:].split()
    return {
        "pid": int(raw[:left].strip()),
        "comm": raw[left + 1:right],
        "group": int(fields[2]),
        "cpu_ticks": int(fields[11]) + int(fields[12]),
        "rss_pages": max(0, int(fields[21])),
    }


def _memory(proc: Path) -> dict[str, int]:
    wanted = {"MemTotal": "ram_total_bytes", "MemAvailable": "ram_available_bytes",
              "SwapTotal": "swap_total_bytes", "SwapFree": "swap_free_bytes"}
    result = {}
    for line in (proc / "meminfo").read_text(encoding="ascii").splitlines():
        key, _, value = line.partition(":")
        if key in wanted:
            result[wanted[key]] = int(value.split()[0]) * 1024
    return result


def resource_snapshot(commands: list[dict[str, Any]], paths: list[str], *,
                      proc: Path = Path("/proc")) -> dict[str, Any]:
    warnings = []
    result: dict[str, Any] = {"cpu_count": os.cpu_count(), "memory": {}, "disks": [], "commands": []}
    try:
        result["load_average"] = list(os.getloadavg())
    except (AttributeError, OSError):
        pass
    try:
        result["memory"] = _memory(proc)
    except (OSError, ValueError, IndexError):
        warnings.append("Не удалось прочитать procfs meminfo")
    groups = {item["pid"]: [] for item in commands}
    if sys.platform == "linux":
        try:
            result["server_rss_bytes"] = _process_stat(proc / str(os.getpid()) / "stat")["rss_pages"] * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, IndexError):
            warnings.append("Не удалось измерить RSS сервера")
        if groups:
            try:
                for path in proc.iterdir():
                    if not path.name.isdecimal():
                        continue
                    try:
                        stat = _process_stat(path / "stat")
                    except (OSError, ValueError, IndexError):
                        continue
                    if stat["group"] in groups:
                        groups[stat["group"]].append(stat)
            except OSError:
                warnings.append("Не удалось перечислить процессы")
    else:
        warnings.append("Измерение процессов поддерживается только на Linux")
    for item in commands:
        members = groups[item["pid"]]
        # Не раскрывать имена произвольных процессов, argv или окружение.
        tools = sorted({entry["comm"].lower() for entry in members if entry["comm"].lower() in BUILD_TOOLS})
        row = dict(item)
        if members:
            row.update(processes=len(members),
                       rss_bytes=sum(entry["rss_pages"] for entry in members) * os.sysconf("SC_PAGE_SIZE"),
                       cpu_seconds=round(sum(entry["cpu_ticks"] for entry in members) / os.sysconf("SC_CLK_TCK"), 2),
                       build_tools=tools)
        else:
            row["measurement"] = "unavailable"
        result["commands"].append(row)
    seen = set()
    for value in paths:
        try:
            path = Path(value)
            device = path.stat().st_dev
            if device in seen:
                continue
            usage = shutil.disk_usage(path)
            seen.add(device)
            result["disks"].append({"path": value, "total_bytes": usage.total, "free_bytes": usage.free})
        except OSError:
            continue
    if warnings:
        result["warnings"] = warnings
    return result


def doctor_workspace(spec: Any, *, config: Any, name: str) -> dict[str, Any]:
    from .multi_workspace import linked_git_dir, shared_cargo_target
    from .server import landlock_status_payload

    checks: list[dict[str, Any]] = []

    def check(label: str, ok: bool, detail: str = "", *, optional: bool = False) -> None:
        checks.append({"check": label, "status": "ok" if ok else ("warning" if optional else "error"),
                       **({"detail": detail} if detail else {})})

    status = landlock_status_payload()
    check("landlock", bool(status.get("available") and (status.get("abi_version") or 0) >= 3),
          f"ABI {status.get('abi_version')}")
    check("workspace", spec.root.is_dir() and os.access(spec.root, os.R_OK | os.X_OK), str(spec.root))
    for kind, roots, flags in (
        ("read_root", spec.exec_allow_roots, os.R_OK | os.X_OK),
        ("write_root", spec.exec_write_roots, os.R_OK | os.W_OK | os.X_OK),
    ):
        for root in roots:
            check(kind, Path(root).is_dir() and os.access(root, flags), root)
    if spec.worktree_pool:
        check("worktree_pool", spec.worktree_pool.is_dir() and os.access(spec.worktree_pool, os.W_OK | os.X_OK),
              str(spec.worktree_pool))
    if spec.worktree_target_policy == "shared":
        target = shared_cargo_target(spec)
        check("shared_target", target.is_dir() and os.access(target, os.W_OK | os.X_OK), str(target))
    if spec.worktree_parent:
        try:
            linked_git_dir(config, name)
            check("git_link", True)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            check("git_link", False, "Не подтверждена связь с родительским Git")
    env = spec.shell.set
    path = env.get("PATH", os.environ.get("PATH", os.defpath))
    tools = ["git"]
    if (spec.root / "Cargo.toml").is_file() or "CARGO_HOME" in env:
        tools += ["cargo", "rustc"]
    if "NUGET_PACKAGES" in env or any(spec.root.glob("*.sln*")) or any(spec.root.glob("*.csproj")):
        tools.append("dotnet")
    if "GOMODCACHE" in env or (spec.root / "go.mod").is_file():
        tools.append("go")
    if (spec.root / "package.json").is_file():
        tools.append("node")
    for tool in tools:
        check("tool:" + tool, bool(shutil.which(tool, path=path)), optional=True)
    check("tool:git-lfs", bool(shutil.which("git-lfs", path=path)), optional=True)
    for key in CACHE_VARIABLES:
        if key in env:
            # Не выводить значения произвольных переменных окружения.
            value = Path(env[key])
            check("cache:" + key, value.is_absolute() and value.is_dir(),
                  optional=True)
    return {"workspace": name, "checks": checks, "scope": "host_static",
            "ok": not any(item["status"] == "error" for item in checks)}
