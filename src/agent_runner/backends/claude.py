from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pyte

from ..registry import register_backend
from .base import AgentBackend


def _render_terminal_output(raw: str) -> str:
    """`claude logs` prints a raw terminal recording (cursor moves, ANSI
    color, full-screen redraws) meant for a live terminal, not for reading
    as text. Replay it through a virtual terminal and return the resulting
    screen as plain lines, which is what a person actually sees when they
    run `claude attach`/`claude logs` themselves.

    This reflects the final screen state, same as the CLI itself is scoped
    to ("recent output"), not a full linear transcript of everything that
    scrolled past. The recording doesn't declare its own terminal size, so
    the virtual screen below is a guess sized to match observed sessions;
    decorative chrome (borders, footer hints) can still misalign, but the
    actual conversation content (prompt, response, status) renders cleanly.
    """
    screen = pyte.Screen(200, 60)
    stream = pyte.Stream(screen)
    stream.feed(raw)
    lines = [line.rstrip() for line in screen.display]
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


@register_backend("claude")
class ClaudeBackend(AgentBackend):
    """Wraps the `claude` CLI's native background-session support
    (`claude --bg`, `claude agents --json`, `claude logs`, `claude stop`).
    """

    cli = "claude"

    def is_available(self) -> bool:
        return shutil.which(self.cli) is not None

    def _env(self, account: str | None) -> dict[str, str] | None:
        """Mirrors this machine's shell aliases (`claude-home` / `claude-work`),
        which just set CLAUDE_CONFIG_DIR before running `claude` to pick which
        account/config profile the CLI uses. `account="home"` here is
        equivalent to running the `claude-home` alias instead of bare `claude`.
        """
        if not account:
            return None
        env = os.environ.copy()
        env["CLAUDE_CONFIG_DIR"] = str(Path.home() / f".claude-{account}")
        return env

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
        cmd = [self.cli, "--bg", prompt]
        if session_name:
            cmd += ["--name", session_name]
        if model:
            cmd += ["--model", model]
        if effort:
            cmd += ["--effort", effort]
        if add_dirs:
            cmd += ["--add-dir", *add_dirs]
        if permission_mode:
            cmd += ["--permission-mode", permission_mode]
        if worktree:
            cmd += ["--worktree", worktree] if isinstance(worktree, str) else ["--worktree"]
        if settings:
            cmd += ["--settings", json.dumps(settings)]
        try:
            result = subprocess.run(
                cmd, cwd=cwd, env=self._env(account), capture_output=True, text=True,
                timeout=60, check=True,
            )
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"claude --bg failed: {(e.stderr or e.stdout).strip()}") from e
        # First line looks like "backgrounded · <id> · <name>".
        first_line = next(
            (line.strip() for line in result.stdout.splitlines() if line.strip()), ""
        )
        parts = [p.strip() for p in first_line.split("·")]
        if len(parts) < 2 or not parts[1]:
            raise RuntimeError(f"claude --bg produced unexpected output: {result.stdout!r}")
        return parts[1]

    def _find_session(self, task_id: str, account: str | None) -> dict[str, Any] | None:
        result = subprocess.run(
            [self.cli, "agents", "--json", "--all"],
            env=self._env(account),
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        for session in json.loads(result.stdout or "[]"):
            if session.get("id") == task_id or session.get("sessionId") == task_id:
                return session
        return None

    def status(self, task_id: str, account: str | None = None) -> dict[str, Any]:
        session = self._find_session(task_id, account)
        if session is None:
            return {"task_id": task_id, "state": "unknown"}
        return session

    def logs(self, task_id: str, account: str | None = None) -> str:
        result = subprocess.run(
            [self.cli, "logs", task_id],
            env=self._env(account),
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        return _render_terminal_output(result.stdout)

    def stop(self, task_id: str, account: str | None = None) -> None:
        subprocess.run(
            [self.cli, "stop", task_id],
            env=self._env(account),
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )

    def send_message(
        self, task_id: str, message: str, account: str | None = None
    ) -> dict[str, Any]:
        session = self._find_session(task_id, account)
        if session is None:
            raise ValueError(f"No claude session found for task id '{task_id}'")
        full_session_id = session.get("sessionId", task_id)

        # A backgrounded claude session stays resident (process alive) even
        # once it's finished and idle. --resume on a still-resident session
        # forks a copy under a new id instead of continuing in place
        # ("session <id> is already running"), so stop it first — this is
        # a no-op (confirmed by testing) if it had already exited on its
        # own. If it's actively mid-turn, this interrupts that turn, since
        # there's no way to queue input into a live run without a TTY.
        subprocess.run(
            [self.cli, "stop", task_id], env=self._env(account),
            capture_output=True, text=True, timeout=30,
        )

        cmd = [self.cli, "--bg", "--resume", full_session_id, message]
        try:
            result = subprocess.run(
                cmd, env=self._env(account), capture_output=True, text=True,
                timeout=60, check=True,
            )
        except subprocess.CalledProcessError as e:
            raise RuntimeError(
                f"claude --bg --resume failed: {(e.stderr or e.stdout).strip()}"
            ) from e

        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        backgrounded_line = next((l for l in lines if l.startswith("backgrounded")), "")
        parts = [p.strip() for p in backgrounded_line.split("·")]
        if len(parts) < 2 or not parts[1]:
            raise RuntimeError(f"claude --bg --resume produced unexpected output: {result.stdout!r}")
        new_task_id = parts[1]

        # "note: started a copy of that conversation as <id>..." means it
        # could NOT continue in place (stop above didn't take effect in
        # time, or something else is holding the session open) and the
        # caller must switch to polling new_task_id instead.
        started_copy = any("started a copy" in l for l in lines)
        return {"task_id": new_task_id, "continued_in_place": not started_copy}

    def list_tasks(
        self, include_completed: bool = False, account: str | None = None
    ) -> list[dict[str, Any]]:
        cmd = [self.cli, "agents", "--json"]
        if include_completed:
            cmd.append("--all")
        result = subprocess.run(
            cmd, env=self._env(account), capture_output=True, text=True,
            timeout=30, check=True,
        )
        sessions = json.loads(result.stdout or "[]")
        return [s for s in sessions if s.get("kind") == "background"]
