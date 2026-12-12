from __future__ import annotations

from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from . import registry
from .backends import claude  # noqa: F401  (import registers this backend)

# antigravity support is temporarily disabled (not removed — the backend
# code in backends/antigravity.py is untouched). Uncomment to re-enable:
# from .backends import antigravity  # noqa: F401

mcp = FastMCP("agent-runner")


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
                '"opus", "sonnet", "haiku", "fable", or a full model name; for '
                '"antigravity": a model id from `agy models`, e.g. "gemini-3.6-flash-low"). '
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
                '"manual", "dontAsk", or "auto". For "antigravity" (its --mode flag): '
                '"accept-edits", "auto", or "plan".'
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
                "backend's own --settings flag (both claude and agy support it) — doesn't "
                "touch the backend's persistent global settings. Lets you approve only a "
                "specific action a task needs rather than granting broad access. Confirmed "
                'working: for "antigravity", {"permissions": {"allow": ["command(ls)"]}} '
                'approved an ls call while still denying an unrelated one ("whoami") in the '
                'same run. For "claude" (tool names, not commands — e.g. "Write", "Edit", '
                '"Bash"), {"permissions": {"allow": ["Write"]}} unblocked a file write that '
                'permission_mode="manual" otherwise denied outright ("I don\'t have '
                'permission to write that file"). For "antigravity", command(<name>) '
                "alone can be not enough: a command that can't run fully sandboxed "
                "retries with an escalation gated by a *second*, independent permission "
                'type, "unsandboxed" — allow both, e.g. {"permissions": {"allow": '
                '["command(rg)", "unsandboxed(rg)"]}} (confirmed: command(rg) alone still '
                'got denied with denied_actions: [{"action": "unsandboxed", ...}]). Prefer '
                'this settings param over permission_mode="bypassPermissions" / '
                '"--dangerously-skip-permissions", which approves everything rather than '
                "just what's needed."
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
) -> dict[str, Any]:
    """Start a background task on an agent backend and return immediately;
    the agent keeps running after this call returns.

    Poll progress with task_status, read its output with task_logs, and
    stop it early with stop_task — all keyed by the task_id this returns.

    Returns {"task_id": <id>, "agent": <name>}.
    """
    backend = registry.get_backend(agent)
    if not backend.is_available():
        raise ValueError(f"Agent backend '{agent}' is not available on this machine")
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
    return {"task_id": task_id, "agent": agent}


@mcp.tool()
def task_status(
    task_id: Annotated[str, Field(description="Task id returned by start_task.")],
) -> dict[str, Any]:
    """Get a previously started task's current state (backend-specific
    fields, but always includes whether it's still running and, once it
    finishes, how it ended). Does not block — call again later to poll.
    """
    task = registry.lookup_task(task_id)
    if task is None:
        raise ValueError(f"Unknown task id '{task_id}'")
    return registry.get_backend(task["agent"]).status(task_id, account=task.get("account"))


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
) -> dict[str, Any]:
    """Send a follow-up message to a task, continuing its conversation with
    the context it already has (what it already knows/did) — for relaying
    feedback, answering a question it raised, or asking for a revision,
    rather than starting an unrelated new task from scratch.

    If the task was actively running, sending a message interrupts its
    current turn first (there's no way to queue input into a live run
    headlessly) — only call this when that's acceptable.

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
        task_id, message, account=prior.get("account")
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
