from __future__ import annotations

import abc
from typing import Any


class AgentBackend(abc.ABC):
    """Interface a pluggable coding-agent backend must implement.

    A backend wraps a CLI (or other local interface) that can start a task in
    the background, report on it, stream its output, and stop it. The server
    talks only to this interface, so a new agent plugs in without touching
    the server or registry.
    """

    name: str

    @abc.abstractmethod
    def is_available(self) -> bool:
        """Whether this backend's CLI is installed and usable on this machine."""

    @abc.abstractmethod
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
        """Start a background task and return its task id.

        account selects which backend-specific identity/config profile runs
        the task (e.g. for "claude", a named CLAUDE_CONFIG_DIR). A backend
        with no notion of accounts ignores it.

        model/effort/add_dirs/permission_mode/worktree/settings are
        backend-specific; a backend that can't honor one it was given a
        non-None/non-empty value for should raise rather than silently
        ignore it.

        permission_mode matters more than it looks: a backend's *default*
        headless behavior for actions that would normally need approval is
        not guaranteed to be "deny" (some backends, e.g. Claude's own "auto"
        default, may approve and perform them automatically with nobody to
        ask). Don't assume a safe default — pick permission_mode explicitly
        for anything that writes or runs commands.

        worktree requests isolation (e.g. a dedicated git worktree) so a
        write/run task doesn't touch the caller's live working directory
        directly; status() should then report where the isolated copy
        lives so its diff can be reviewed before merging.

        settings is a one-off settings.json-shaped object passed to the
        backend's own --settings flag (claude supports this),
        most commonly to add a narrowly-scoped permissions.allow rule for a
        specific read-only command a task needs — without touching the
        backend's persistent global settings, and without resorting to
        permission_mode="bypassPermissions"/--dangerously-skip-permissions,
        which would approve everything rather than just what's needed.
        """

    @abc.abstractmethod
    def status(self, task_id: str, account: str | None = None) -> dict[str, Any]:
        """Return the task's current state as a backend-specific dict."""

    @abc.abstractmethod
    def logs(self, task_id: str, account: str | None = None) -> str:
        """Return the task's recent output."""

    @abc.abstractmethod
    def stop(self, task_id: str, account: str | None = None) -> None:
        """Stop a running task."""

    def list_tasks(
        self, include_completed: bool = False, account: str | None = None
    ) -> list[dict[str, Any]]:
        """List tasks this backend knows about directly, bypassing our registry."""
        raise NotImplementedError(f"{self.name} backend does not support list_tasks")

    def list_models(self, account: str | None = None) -> dict[str, Any]:
        """List model ids this backend/account can run.

        Returns {"source": "live" | "static", "models": [{"id": ...,
        "name": ...}, ...]}. "live" means queried from the backend itself
        for this account right now (e.g. a CLI subcommand) — trust it.
        "static" means a hardcoded list of known aliases, not verified
        against this account or kept in sync with the backend's actual
        current offering — a fallback for when there's no live source,
        clearly labeled as such rather than silently passed off as live.

        Raise NotImplementedError if the backend has neither.
        """
        raise NotImplementedError(f"{self.name} backend does not support list_models")

    def send_message(
        self, task_id: str, message: str, account: str | None = None,
        timeout: float = 300,
    ) -> dict[str, Any]:
        """Send a follow-up message to continue a task's conversation,
        preserving its context (what it already knows/did), rather than
        starting an unrelated new one.

        If the task is still mid-turn, this waits (polling status) for it to
        go idle before sending, up to timeout seconds, rather than
        interrupting it — raise TimeoutError if it's still busy once timeout
        elapses, rather than interrupting it anyway as a silent fallback.

        Returns {"task_id": <id to keep polling>, "continued_in_place": bool}.
        continued_in_place is False when the backend could only continue by
        starting a fresh task that carries the prior context forward (e.g.
        because the original was still active and couldn't be interrupted
        cleanly) — the caller must then switch to polling the new task_id,
        and the original task_id becomes stale.

        Raise NotImplementedError if a backend has no way to continue a
        conversation (do not fake this by silently starting an unrelated
        new task under the old id).
        """
        raise NotImplementedError(f"{self.name} backend does not support send_message")
