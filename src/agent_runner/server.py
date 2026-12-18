from __future__ import annotations

import asyncio
import os
import threading
import time
from typing import Annotated, Any

from mcp.server.fastmcp import Context, FastMCP
from pydantic import Field

from . import registry
from .backends import claude  # noqa: F401  (import registers this backend)

mcp = FastMCP("agent-runner")

# How many agents may run concurrently per backend+account. Checked against
# each backend's own live session list (not our registry), so it can't drift
# out of sync with a task that died without telling this server.
MAX_CONCURRENT_AGENTS = int(os.environ.get("AGENT_RUNNER_MAX_CONCURRENT", "5"))

# Serializes check-then-start in start_task per (agent, account) — the
# count comes from an external, out-of-process source (the backend's own
# live session list), so two concurrent calls could otherwise both observe
# room under the cap and both proceed, overshooting it. Scoped per pool so
# unrelated backends/accounts aren't serialized against each other.
_start_locks_guard = threading.Lock()
_start_locks: dict[tuple[str, str | None], threading.Lock] = {}


def _start_lock_for(agent: str, account: str | None) -> threading.Lock:
    key = (agent, account)
    with _start_locks_guard:
        if key not in _start_locks:
            _start_locks[key] = threading.Lock()
        return _start_locks[key]


def _running_count(backend: Any, account: str | None) -> int | None:
    """None means this backend has no way to report live sessions
    (list_tasks unimplemented) — callers should skip the cap, not block on
    something they can't actually measure."""
    try:
        return len(backend.list_tasks(include_completed=False, account=account))
    except NotImplementedError:
        return None


def _task_still_running(backend: Any, task_id: str, account: str | None) -> bool:
    """Whether task_id still shows up in the backend's own live session
    list. Raises NotImplementedError if the backend can't report that
    (same as _running_count) — callers should treat that as "can't watch
    this task", not as "it's done"."""
    for session in backend.list_tasks(include_completed=False, account=account):
        if task_id in (session.get("id"), session.get("sessionId"), session.get("task_id")):
            return True
    return False


async def _send_task_finished_notification(
    session: Any, task_id: str, agent: str, final_status: dict[str, Any]
) -> None:
    await session.send_log_message(
        level="info",
        logger="agent-runner",
        data={"event": "task_finished", "task_id": task_id, "agent": agent, "status": final_status},
    )


def _watch_and_notify(
    task_id: str,
    agent: str,
    account: str | None,
    session: Any,
    loop: asyncio.AbstractEventLoop,
    poll_interval: float = 5.0,
) -> None:
    """Background watcher spawned by start_task when notify=True: polls the
    backend's live task list until task_id drops off it (finished or
    stopped), then pushes one MCP log notification instead of leaving the
    caller to keep polling task_status for that. Best-effort throughout —
    a backend that can't list live tasks, a status lookup that errors, or
    the client connection going away all just end the watcher quietly
    rather than raising anywhere that could surface as a tool error.
    """
    backend = registry.get_backend(agent)
    try:
        while _task_still_running(backend, task_id, account):
            time.sleep(poll_interval)
    except Exception:
        return
    try:
        final_status = backend.status(task_id, account=account)
    except Exception as exc:
        final_status = {"error": str(exc)}
    try:
        future = asyncio.run_coroutine_threadsafe(
            _send_task_finished_notification(session, task_id, agent, final_status), loop
        )
        future.result(timeout=10)
    except Exception:
        pass


@mcp.tool()
def list_agents() -> list[dict[str, Any]]:
    """List the agent backends this server knows how to run, and whether each
    is actually usable on this machine right now (its CLI is installed).

    Call this before start_task if you don't already know which agent names
    are valid — passing an unavailable or unknown one is rejected.

    Returns a list of {"agent": <name>, "available": <bool>}.
    """
    return [
        {"agent": name, "available": backend.is_available()}
        for name, backend in sorted(registry.available_backends().items())
    ]


@mcp.tool()
def start_task(
    agent: Annotated[
        str,
        Field(description='Backend to run the task on, e.g. "claude". See list_agents for the full set and availability.'),
    ],
    prompt: Annotated[
        str,
        Field(
            description=(
                "The complete task for the agent: instructions plus any context it needs "
                "(relevant file paths, prior decisions, constraints). The agent only sees "
                "this text and its working directory — it has no access to this "
                "conversation, so do not write it as a short pointer back here."
            )
        ),
    ],
    cwd: Annotated[
        str | None,
        Field(description="Working directory the agent runs in, e.g. a project path or git worktree. Defaults to this server's own working directory."),
    ] = None,
    name: Annotated[
        str | None,
        Field(description="Optional human-readable label for the session, shown by the backend's own session list/logs tools."),
    ] = None,
    model: Annotated[
        str | None,
        Field(
            description=(
                'Model for the session, backend-specific (for "claude": an alias like '
                '"opus", "sonnet", "haiku", "fable", or a full model name). '
                "Omit to use the backend's own default — do not guess a value only to "
                "leave it unset."
            )
        ),
    ] = None,
    effort: Annotated[
        str | None,
        Field(
            description=(
                'Reasoning effort, backend-specific (for "claude": "low", "medium", '
                '"high", "xhigh", or "max"). Omit to use the backend\'s own default.'
            )
        ),
    ] = None,
    add_dirs: Annotated[
        list[str] | None,
        Field(
            description=(
                "Extra directories to trust and grant the task access to, beyond cwd "
                '(for "claude": passed as --add-dir). Use this instead of pointing cwd '
                "at a shared ancestor directory when the task only needs read/write "
                "access to a couple of specific extra paths."
            )
        ),
    ] = None,
    permission_mode: Annotated[
        str | None,
        Field(
            description=(
                "Explicit permission mode, backend-specific — don't omit this for a task "
                "that writes files or runs commands: a backend's unspecified default is "
                'not guaranteed to deny what it can\'t ask about (for "claude", the '
                'default "auto" mode approves and performs such actions automatically '
                'with nobody to ask). For "claude": "plan" (read-only, no edits — use '
                'this to preview what a task would do), "acceptEdits", "bypassPermissions", '
                '"manual", "dontAsk", or "auto".'
            )
        ),
    ] = None,
    worktree: Annotated[
        bool | str | None,
        Field(
            description=(
                'For "claude" only (needs cwd to be a git repo): run the task in its own '
                "git worktree instead of cwd directly, so edits/commands can't touch the "
                "live working directory. Pass true for an auto-named worktree, or a string "
                "to name it. task_status's cwd field then reports the worktree's actual "
                "path — review its `git diff` there before merging, and `claude rm "
                "<task_id>` refuses to discard it while it has uncommitted changes."
            )
        ),
    ] = None,
    settings: Annotated[
        dict[str, Any] | None,
        Field(
            description=(
                "A one-off settings.json-shaped object for this task only, passed to the "
                "backend's own --settings flag (claude supports it) — doesn't touch the "
                "backend's persistent global settings. Lets you approve only a specific "
                "action a task needs rather than granting broad access. Confirmed working: "
                'for "claude" (tool names, not commands — e.g. "Write", "Edit", "Bash"), '
                '{"permissions": {"allow": ["Write"]}} unblocked a file write that '
                'permission_mode="manual" otherwise denied outright ("I don\'t have '
                'permission to write that file"). Prefer this settings param over '
                'permission_mode="bypassPermissions" / "--dangerously-skip-permissions", '
                "which approves everything rather than just what's needed."
            )
        ),
    ] = None,
    account: Annotated[
        str | None,
        Field(
            description=(
                'For "claude" only: which account/config profile runs the task, e.g. '
                '"home" or "work" (mirrors this machine\'s `claude-home` / `claude-work` '
                "shell aliases — each sets CLAUDE_CONFIG_DIR to a separate profile). Omit "
                "for the default profile (plain `claude`, no CLAUDE_CONFIG_DIR override). "
                "All later calls (task_status/task_logs/stop_task/send_message) for this "
                "task automatically use the same account, since a task's session only "
                "exists under the profile it was started with."
            )
        ),
    ] = None,
    notify: Annotated[
        bool,
        Field(
            description=(
                "Push an MCP log notification (notifications/message, "
                'level="info", logger="agent-runner") when this task finishes, '
                "instead of leaving it to task_status polling to find out. The "
                'notification\'s data is {"event": "task_finished", "task_id", '
                '"agent", "status"} (status is the same shape task_status '
                "returns). Needs the calling client to actually surface MCP "
                "logging notifications — some clients only log them, so treat "
                "this as a best-effort nudge, not a guaranteed wakeup. Only "
                "works for backends that support list_tasks (e.g. \"claude\"); "
                "silently skipped otherwise."
            )
        ),
    ] = True,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Start a background task on an agent backend and return immediately;
    the agent keeps running after this call returns.

    Poll progress with task_status, read its output with task_logs, and
    stop it early with stop_task — all keyed by the task_id this returns.
    See `notify` for an alternative to polling for completion.

    Returns {"task_id": <id>, "agent": <name>}.
    """
    backend = registry.get_backend(agent)
    if not backend.is_available():
        raise ValueError(f"Agent backend '{agent}' is not available on this machine")
    with _start_lock_for(agent, account):
        running = _running_count(backend, account)
        if running is not None and running >= MAX_CONCURRENT_AGENTS:
            raise ValueError(
                f"At capacity: {running}/{MAX_CONCURRENT_AGENTS} agents already running on "
                f"'{agent}'{f' ({account})' if account else ''}. Call agent_capacity to watch "
                "for room, or stop_task one, then retry."
            )
        task_id = backend.start(
            prompt,
            cwd=cwd,
            session_name=name,
            model=model,
            effort=effort,
            add_dirs=add_dirs,
            permission_mode=permission_mode,
            worktree=worktree,
            settings=settings,
            account=account,
        )
    registry.record_task(
        task_id,
        agent,
        cwd,
        name,
        model=model,
        effort=effort,
        add_dirs=add_dirs,
        permission_mode=permission_mode,
        settings=settings,
        worktree=worktree,
        account=account,
    )
    if notify and ctx is not None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            threading.Thread(
                target=_watch_and_notify,
                args=(task_id, agent, account, ctx.session, loop),
                daemon=True,
            ).start()
    return {"task_id": task_id, "agent": agent}


@mcp.tool()
def task_status(
    task_id: Annotated[str, Field(description="Task id returned by start_task.")],
) -> dict[str, Any]:
    """Get a previously started task's current state: backend-specific
    fields (whether it's still running and, once it finishes, how it
    ended), plus the agent/model/effort/account it was started with, so
    you don't have to dig through logs to confirm what ran. Does not
    block — call again later to poll.

    For "claude", also includes (parsed from its transcript, present once
    found, so zeroed out/absent on a task still too new to have one):
    duration_seconds (wall-clock, first-to-last transcript timestamp),
    tokens (input/output/cache_creation/cache_read/total, summed across
    the whole session including any subagents), model/effort actually
    used by the end of the session (overrides the start_task-requested
    values above if the session changed them mid-run), and subagents
    (count plus each one's subagent_type/description/model/effort, from
    Task tool calls).
    """
    task = registry.lookup_task(task_id)
    if task is None:
        raise ValueError(f"Unknown task id '{task_id}'")
    status = registry.get_backend(task["agent"]).status(task_id, account=task.get("account"))
    # The backend's own status dict wins on overlap (it reflects reality,
    # e.g. claude's model/effort come from the session's own transcript);
    # these just fill in what the backend doesn't report at all, from what
    # start_task recorded it was asked to run with.
    for key in ("agent", "model", "effort", "account"):
        status.setdefault(key, task.get(key))
    return status


@mcp.tool()
def task_logs(
    task_id: Annotated[str, Field(description="Task id returned by start_task.")],
) -> str:
    """Get a previously started task's recent terminal output, to see what
    it has done or said so far, whether it's finished or not.
    """
    task = registry.lookup_task(task_id)
    if task is None:
        raise ValueError(f"Unknown task id '{task_id}'")
    return registry.get_backend(task["agent"]).logs(task_id, account=task.get("account"))


@mcp.tool()
def stop_task(
    task_id: Annotated[str, Field(description="Task id returned by start_task.")],
) -> dict[str, str]:
    """Stop a running task early. Its session/conversation is kept by the
    backend where it supports resuming one (e.g. `claude --resume`) — this
    only halts it, it does not delete history.
    """
    task = registry.lookup_task(task_id)
    if task is None:
        raise ValueError(f"Unknown task id '{task_id}'")
    registry.get_backend(task["agent"]).stop(task_id, account=task.get("account"))
    return {"task_id": task_id, "status": "stopped"}


@mcp.tool()
def send_message(
    task_id: Annotated[str, Field(description="Task id returned by start_task.")],
    message: Annotated[
        str,
        Field(description="The follow-up message to send, continuing this task's conversation."),
    ],
    timeout: Annotated[
        float,
        Field(description=(
            "Only used as a fallback (see below): if that fallback has to "
            "wait for the task to go idle before sending, this is how long "
            "it waits before raising TimeoutError instead of sending."
        )),
    ] = 300,
) -> dict[str, Any]:
    """Send a follow-up message to a task, continuing its conversation with
    the context it already has (what it already knows/did) — for relaying
    feedback, answering a question it raised, or asking for a revision,
    rather than starting an unrelated new task from scratch.

    Delivered the same way a person typing into the task's session would
    be: if the task is still mid-turn, the message is queued and lands in
    the same turn once it finishes — no interrupt, no new task id. If idle,
    it's answered immediately. Only if that path fails outright (an
    unrecognized screen state) does this fall back to waiting for the task
    to go idle, then a cruder stop/resume that can fork a new task id —
    see timeout for that fallback's wait.

    Returns {"task_id": <id to keep polling with>, "continued_in_place":
    bool}. continued_in_place is normally true, meaning the original
    task_id still works. If false, the backend could only continue by
    starting a fresh task that carries the prior context forward — the
    original task_id is now stale; switch to the new one for task_status/
    task_logs/stop_task/send_message going forward.

    Not every backend supports this — it raises if the backend has no way
    to continue a conversation (check list_agents/backend docs).
    """
    agent = registry.lookup_agent(task_id)
    if agent is None:
        raise ValueError(f"Unknown task id '{task_id}'")
    prior = registry.all_tasks().get(task_id, {})
    result = registry.get_backend(agent).send_message(
        task_id, message, account=prior.get("account"), timeout=timeout
    )
    new_task_id = result["task_id"]
    if new_task_id != task_id:
        registry.record_task(
            new_task_id,
            agent,
            prior.get("cwd"),
            prior.get("name"),
            model=prior.get("model"),
            effort=prior.get("effort"),
            add_dirs=prior.get("add_dirs"),
            permission_mode=prior.get("permission_mode"),
            worktree=prior.get("worktree"),
            settings=prior.get("settings"),
            account=prior.get("account"),
        )
    return result


@mcp.tool()
def agent_capacity(
    agent: Annotated[
        str,
        Field(description='Backend to check, e.g. "claude". See list_agents for the full set.'),
    ],
    account: Annotated[
        str | None,
        Field(description="Account/profile to check, if you use more than one (e.g. \"home\"/\"work\"). Omit for the default profile."),
    ] = None,
) -> dict[str, Any]:
    """How many more agents can be started right now on this backend/account
    before start_task would reject one for being at capacity. Poll this to
    watch for room instead of finding out by getting rejected.

    Returns {"running": int | None, "max": int, "available": int | None}.
    running/available are null if this backend can't report live sessions
    (no list_tasks support) — the cap isn't enforced for it either.
    """
    backend = registry.get_backend(agent)
    if not backend.is_available():
        raise ValueError(f"Agent backend '{agent}' is not available on this machine")
    running = _running_count(backend, account)
    return {
        "running": running,
        "max": MAX_CONCURRENT_AGENTS,
        "available": None if running is None else max(0, MAX_CONCURRENT_AGENTS - running),
    }


@mcp.tool()
def list_models(
    agent: Annotated[
        str,
        Field(description='Backend to list models for, e.g. "claude". See list_agents for the full set.'),
    ],
    account: Annotated[
        str | None,
        Field(description="Account/profile to list models for, if the backend has one. Omit for the default profile."),
    ] = None,
) -> dict[str, Any]:
    """List model ids start_task's `model` param accepts for this agent
    backend.

    Returns {"source": "live" | "static", "models": [{"id": ..., "name":
    ...}, ...]}. "live" means queried from the backend itself for this
    account right now — trust it. "static" means a hardcoded list of
    known aliases, not verified against this account or guaranteed
    current — treat it as a starting guess, not a confirmed answer.
    """
    backend = registry.get_backend(agent)
    if not backend.is_available():
        raise ValueError(f"Agent backend '{agent}' is not available on this machine")
    return backend.list_models(account=account)


@mcp.tool()
def list_tasks() -> list[dict[str, Any]]:
    """List every task started through this server (any backend, running or
    finished), with the agent, working directory and name each was started
    with. Use task_status/task_logs on a task_id from here for details.
    """
    return [{"task_id": task_id, **meta} for task_id, meta in registry.all_tasks().items()]


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
