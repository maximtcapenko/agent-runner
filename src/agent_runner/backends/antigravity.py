from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import uuid
from pathlib import Path
from typing import Any

from ..registry import register_backend
from .base import AgentBackend

STATE_DIR = Path.home() / ".agent-runner" / "antigravity"

# Fallback for when ~/.local/bin isn't on the launching process's PATH (e.g.
# when this server is started from an MCP client with a trimmed environment).
_FALLBACK_CLI_PATH = Path.home() / ".local" / "bin" / "agy"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, just not ours to signal
    return True


def _finished_state(exit_code: int | None, result: dict[str, Any] | None) -> str:
    """Derive a trustworthy state from agy's own result, not just its exit
    code: agy exits 0 and reports result.status "SUCCESS" even when a tool
    call was auto-denied in headless mode (no response actually produced),
    which would otherwise read as a plain success."""
    if result and result.get("denied_actions"):
        return "blocked"
    if result and result.get("status"):
        return "done" if result["status"] == "SUCCESS" else "failed"
    if exit_code is not None:
        return "done" if exit_code == 0 else "failed"
    return "unknown"


def _parse_ndjson_events(log_path: Path) -> dict[str, Any]:
    """Pull the bits we care about out of an `--output-format stream-json`
    log: the model actually used (from the "init" event) and the final
    outcome (from the "result" event), if either has shown up yet."""
    model: str | None = None
    result: dict[str, Any] | None = None
    try:
        text = log_path.read_text(errors="replace")
    except FileNotFoundError:
        return {"model": model, "result": result}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("event") == "init":
            model = event.get("init", {}).get("model")
        elif event.get("event") == "result":
            result = event.get("result")
    return {"model": model, "result": result}


@register_backend("antigravity")
class AntigravityBackend(AgentBackend):
    """Wraps Antigravity's `agy` CLI.

    Unlike `claude`, `agy` has no native background-session manager — `agy
    -p` runs a single prompt synchronously and exits. So this backend starts
    it as a detached subprocess itself, logging its output to a file under
    STATE_DIR and tracking liveness by pid. Live `subprocess.Popen` handles
    are kept in-process for exact exit codes; across a server restart,
    status falls back to a pid-liveness check (still correct for "is it
    still running", but can't tell success from failure for anything that
    finished while the server was down).
    """

    # In-process only: not picklable/shareable across a server restart.
    _processes: dict[str, subprocess.Popen] = {}

    # `agy` never reports which model it used unless `--model` was passed
    # explicitly: its stream's "init" event omits the "model" key entirely
    # when the flag is omitted, and no `agy` subcommand exposes the silent
    # default either. So this backend always passes --model explicitly,
    # falling back to this constant, to keep task_status.model populated
    # and runs reproducible rather than depending on agy's own unlisted
    # default (which could also change between agy versions).
    DEFAULT_MODEL = "gemini-3.6-flash-low"

    def _resolve_cli(self) -> str | None:
        found = shutil.which("agy")
        if found:
            return found
        if _FALLBACK_CLI_PATH.exists():
            return str(_FALLBACK_CLI_PATH)
        return None

    def is_available(self) -> bool:
        return self._resolve_cli() is not None

    def start(
        self,
        prompt: str,
        cwd: str | None = None,
        session_name: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        add_dirs: list[str] | None = None,
        permission_mode: str | None = None,
        worktree: bool | str | None = None,
        settings: dict[str, Any] | None = None,
        account: str | None = None,
    ) -> str:
        if account:
            raise NotImplementedError("agy backend has no notion of accounts/config profiles")
        if worktree:
            raise NotImplementedError("agy has no --worktree equivalent; agy CLI has no isolated-checkout option")

        cli = self._resolve_cli()
        if cli is None:
            raise RuntimeError("agy CLI not found (checked PATH and ~/.local/bin/agy)")

        cmd = [cli, "-p", prompt, "--output-format", "stream-json", "--model", model or self.DEFAULT_MODEL]
        if effort:
            cmd += ["--effort", effort]
        for extra_dir in add_dirs or []:
            cmd += ["--add-dir", extra_dir]
        if permission_mode:
            # agy's analogous flag is --mode, with its own value set
            # (accept-edits, auto, plan) distinct from claude's
            # --permission-mode values (acceptEdits, auto, bypassPermissions,
            # manual, dontAsk, plan) — pass the caller's value through as-is.
            cmd += ["--mode", permission_mode]
        if settings:
            # e.g. {"permissions": {"allow": ["command(rg)"]}} to approve a
            # specific read-only command without --dangerously-skip-permissions.
            cmd += ["--settings", json.dumps(settings)]

        task_id = uuid.uuid4().hex[:8]
        task_dir = STATE_DIR / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        log_path = task_dir / "output.log"

        with open(log_path, "wb") as log_file:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        self._processes[task_id] = proc
        (task_dir / "meta.json").write_text(
            json.dumps(
                {
                    "pid": proc.pid,
                    "cmd": cmd,
                    "cwd": cwd,
                    "name": session_name,
                    "log": str(log_path),
                }
            )
        )
        return task_id

    def _task_dir(self, task_id: str) -> Path:
        task_dir = STATE_DIR / task_id
        if not task_dir.exists():
            raise ValueError(f"Unknown antigravity task id '{task_id}'")
        return task_dir

    def _meta(self, task_id: str) -> dict[str, Any]:
        return json.loads((self._task_dir(task_id) / "meta.json").read_text())

    def status(self, task_id: str, account: str | None = None) -> dict[str, Any]:
        meta = self._meta(task_id)
        events = _parse_ndjson_events(Path(meta["log"]))
        model = events["model"]
        result = events["result"]

        proc = self._processes.get(task_id)
        if proc is not None:
            exit_code = proc.poll()
            if exit_code is None:
                return {"task_id": task_id, "state": "running", "pid": meta["pid"], "model": model}
            return {
                "task_id": task_id,
                "state": _finished_state(exit_code, result),
                "exit_code": exit_code,
                "model": model,
                "result": result,
            }
        # No in-process handle (e.g. server restarted since this started):
        # best-effort liveness check only.
        alive = _pid_alive(meta["pid"])
        return {
            "task_id": task_id,
            "state": "running" if alive else _finished_state(None, result),
            "pid": meta["pid"],
            "model": model,
            "result": result,
            "note": "server restarted since this task started; exact outcome unavailable" if not alive else None,
        }

    def logs(self, task_id: str, account: str | None = None) -> str:
        meta = self._meta(task_id)
        return Path(meta["log"]).read_text(errors="replace")

    def stop(self, task_id: str, account: str | None = None) -> None:
        meta = self._meta(task_id)
        proc = self._processes.get(task_id)
        if proc is not None and proc.poll() is None:
            proc.terminate()
            return
        if _pid_alive(meta["pid"]):
            os.kill(meta["pid"], signal.SIGTERM)

    def list_models(self, account: str | None = None) -> dict[str, Any]:
        if account:
            raise NotImplementedError("agy backend has no notion of accounts/config profiles")
        cli = self._resolve_cli()
        if cli is None:
            raise RuntimeError("agy CLI not found (checked PATH and ~/.local/bin/agy)")
        result = subprocess.run(
            [cli, "models"], capture_output=True, text=True, timeout=30, check=True,
        )
        models = []
        for line in result.stdout.splitlines():
            line = line.strip()
            if not line or "\t" not in line:
                continue  # skips the "Fetching available models..." progress line
            model_id, name = line.split("\t", 1)
            models.append({"id": model_id.strip(), "name": name.strip()})
        return {"source": "live", "models": models}

    def list_tasks(
        self, include_completed: bool = False, account: str | None = None
    ) -> list[dict[str, Any]]:
        if not STATE_DIR.exists():
            return []
        tasks = []
        for task_dir in STATE_DIR.iterdir():
            if not task_dir.is_dir():
                continue
            task_id = task_dir.name
            status = self.status(task_id)
            if include_completed or status["state"] == "running":
                tasks.append(status)
        return tasks
