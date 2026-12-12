from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from .backends.base import AgentBackend

_BACKEND_CLASSES: dict[str, type[AgentBackend]] = {}


def register_backend(name: str):
    """Class decorator: makes a backend known to the server under `name`."""

    def decorator(cls: type[AgentBackend]) -> type[AgentBackend]:
        cls.name = name
        _BACKEND_CLASSES[name] = cls
        return cls

    return decorator


def available_backends() -> dict[str, AgentBackend]:
    return {name: cls() for name, cls in _BACKEND_CLASSES.items()}


def get_backend(name: str) -> AgentBackend:
    try:
        cls = _BACKEND_CLASSES[name]
    except KeyError:
        raise ValueError(
            f"Unknown agent backend '{name}'. Known: {sorted(_BACKEND_CLASSES)}"
        ) from None
    return cls()


# --- persisted task_id -> backend mapping, so the server can resume after a
# restart without re-asking the caller which backend owns a given task id. ---

STATE_DIR = Path.home() / ".agent-runner"
STATE_FILE = STATE_DIR / "tasks.json"
_lock = threading.Lock()


def _load() -> dict[str, dict[str, Any]]:
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def _save(data: dict[str, dict[str, Any]]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(data, indent=2))


def record_task(
    task_id: str,
    agent: str,
    cwd: str | None,
    name: str | None,
    model: str | None = None,
    effort: str | None = None,
    add_dirs: list[str] | None = None,
    permission_mode: str | None = None,
    worktree: bool | str | None = None,
    settings: dict[str, Any] | None = None,
    account: str | None = None,
) -> None:
    with _lock:
        data = _load()
        data[task_id] = {
            "agent": agent,
            "cwd": cwd,
            "name": name,
            "model": model,
            "effort": effort,
            "add_dirs": add_dirs,
            "settings": settings,
            "permission_mode": permission_mode,
            "worktree": worktree,
            "account": account,
        }
        _save(data)


def lookup_agent(task_id: str) -> str | None:
    with _lock:
        return _load().get(task_id, {}).get("agent")


def lookup_task(task_id: str) -> dict[str, Any] | None:
    with _lock:
        return _load().get(task_id)


def all_tasks() -> dict[str, dict[str, Any]]:
    with _lock:
        return _load()


def drop_task(task_id: str) -> None:
    with _lock:
        data = _load()
        data.pop(task_id, None)
        _save(data)
