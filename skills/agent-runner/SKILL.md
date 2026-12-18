---
name: agent-runner
description: Delegate work to Claude through the agent-runner MCP server,
  monitor progress, continue its session, and review results.
---

# Agent runner

Use this workflow when the user requests Claude delegation through
agent-runner. Discover the current MCP tool schemas and check Claude
availability before starting (`list_agents`). If an expected tool or
parameter (e.g. `permission_mode`, `worktree`, `send_message`) seems to be
missing from the schema, do not assume why or work around it: it could be
a stale cached MCP connection on the client side, or it could be an actual
change to the runner's capabilities or safety controls. Tell the user
before proceeding; a stale cache is fixed by a full client/app restart.

Only `claude` is supported through this server right now; other backends
may be listed as unavailable.

## Start

- Give Claude a self-contained objective, relevant context, constraints,
  and expected validation. It does not automatically see the parent
  conversation.
- For `claude`, pass `account` (e.g. `"home"`, `"work"`) to run the task
  under a named config profile instead of the default one — this mirrors
  the `claude-home` / `claude-work` shell aliases, which just set
  `CLAUDE_CONFIG_DIR`. Omit it to use the default profile. Once set, every
  later call for that task (`task_status`/`task_logs`/`stop_task`/
  `send_message`) automatically reuses the same account — a task's
  session only exists under the profile it started in.
- Set an explicit permission mode and use narrowly scoped task settings
  where appropriate. Claude's default mode may approve actions without
  prompting. Plan mode can execute read-only commands; it does not
  guarantee that no commands run.
- For code changes, use an isolated worktree and check its actual path.
  A worktree isolates checkout changes, not shell commands or network
  access. Respect workspace and sandbox permissions when creating or
  using one.
- Track every task in session notes: record the runner task ID, full
  Claude session ID when available, objective, model, permission mode,
  and worktree path. Link to the parent session or its existing bookmark
  when available. Never guess a session ID; report if it is unavailable.

## Monitor and communicate

- Poll `task_status` and inspect `task_logs`; report meaningful progress,
  results, and blocks. Rendered logs show the current screen state, not
  full scrollback — older output that has scrolled past may be gone, and
  decorative chrome (borders, footer hints) can misalign; actual
  conversation content still renders in the correct order.
- `start_task` defaults to `notify=True`: once the task finishes, it pushes
  an MCP log notification (`task_finished`, with `task_id`/`agent`/
  `status`) rather than relying only on polling. Treat it as a best-effort
  nudge, not a guarantee — whether it actually reaches you depends on the
  client, and it's silently skipped for a backend without `list_tasks`
  support. Keep polling `task_status` as the source of truth; don't assume
  a task is still running just because no notification has arrived yet.
- Use `send_message` to relay feedback, answer questions, or request
  revisions in the same session. It's delivered to the task's live
  conversation the same way typing into its session would be — queued and
  applied once the current turn finishes if it's still running, answered
  right away if idle — without interrupting active work. If the tool
  returns a new task ID (`continued_in_place: false`), that path failed
  and it fell back to a cruder interrupt-and-resume; switch to the new id
  for all subsequent operations — the original id is now stale.
- If an action is denied, report the action and reason; do not circumvent
  the denial. Follow the applicable approval process.
- Update session notes with status, relevant findings, validation, and
  outcome. Record the new ID if it changes.

## Review

Inspect the worktree status and diff, review the changes, and run
appropriate validation before applying them. Report results and
limitations. Remove temporary worktrees only when their changes are
reviewed and no longer needed; preserve user-owned or unreviewed changes.
