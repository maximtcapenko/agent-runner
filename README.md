# agent-runner

An MCP server that starts and monitors background coding-agent sessions
(Claude Code today; pluggable for others) so one agent can delegate a task
to another and check back on it later, using the agent's own native
background-session support rather than a custom process manager.

## Tools

- `list_agents()` — supported backends and whether each is usable here.
- `start_task(agent, prompt, cwd=None, name=None, model=None, effort=None, add_dirs=None, permission_mode=None, worktree=None, settings=None, notify=True)`
  — start a background task, returns `{task_id, agent}`.
- `task_status(task_id)` — current state.
- `task_logs(task_id)` — recent output.
- `stop_task(task_id)` — stop it; the backend's own session is kept where it
  supports resuming.
- `send_message(task_id, message, timeout=300)` — continue a task's
  conversation with a follow-up message (relay feedback, answer a question
  it raised, ask for a revision), preserving what it already knows/did,
  rather than starting an unrelated new task. Delivered the same way a
  person typing into the session would be: queued and delivered to the
  same turn if it's mid-turn (no interrupt), answered immediately if idle.
  Only falls back to waiting-then-interrupting (raising `TimeoutError`
  after `timeout` if still busy) when that path fails outright. Returns
  `{task_id, continued_in_place}`; if `continued_in_place` is false, the
  original `task_id` is now stale — poll the new one instead. Not every
  backend supports this (raises if not).
- `list_tasks()` — tasks started through this server, across all backends.
- `agent_capacity(agent, account=None)` — how many more agents can be
  started right now before `start_task` would reject one for being at
  capacity. Returns `{running, max, available}`. Poll this to watch for
  room instead of finding out by getting rejected.

### Concurrency cap

`start_task` rejects outright once `MAX_CONCURRENT_AGENTS` (env
`AGENT_RUNNER_MAX_CONCURRENT`, default `5`) agents are already running on
the same backend+account — there is no queue, it just errors immediately
with a message pointing at `agent_capacity`/`stop_task`. The count comes
from the backend's own live session list (e.g. `claude agents --json`,
scoped to that account's profile), not from this server's own records, so
it can't drift out of sync with a task that died without this server being
told. Each account/profile has its own independent cap, since each is a
genuinely separate concurrency pool (e.g. a separate Claude account's own
rate limits).

A backend that doesn't implement `list_tasks` can't be measured this way —
the cap is skipped for it (not enforced) rather than blocking every
`start_task` call outright.

### Completion notifications (`notify`)

By default (`notify=True`), `start_task` spawns a background watcher that
polls the backend's own live task list — the same `list_tasks` source the
concurrency cap uses — until the new task drops off it, then pushes a
single MCP log notification (`notifications/message`, `level="info"`,
`logger="agent-runner"`) instead of leaving the caller to keep polling
`task_status` to find out it finished. The notification's `data` is
`{"event": "task_finished", "task_id", "agent", "status"}`, where `status`
is the same shape `task_status` returns.

This is a push *nudge*, not a replacement for `task_status`/`task_logs` —
still call those for the actual result. It needs the calling MCP client to
surface logging notifications (some clients only log them internally
rather than acting on them), and it's silently skipped for any backend
that doesn't implement `list_tasks` (same limitation as the concurrency
cap above). Pass `notify=False` to opt out and rely on polling only.

### Folder trust and `add_dirs`

`claude --add-dir <path>` only works if `<path>` already has Claude Code's
workspace-trust dialog accepted (recorded per-folder in `~/.claude.json`'s
`projects` map as `hasTrustDialogAccepted`). That flag is only ever set by an
interactive session where a person accepts the prompt — `-p`/`--bg` always
skip the dialog but never record acceptance, so a never-before-opened folder
stays untrusted no matter how many background tasks touch it.

For `add_dirs` to work for a given path, before using it here:

1. Run `claude` (interactively, no `-p`/`--bg`) inside that folder once and
   accept the trust prompt, or
2. Trust an ancestor folder/repo root the same way — trust extends to
   everything below it.

Passing an untrusted path in `add_dirs` fails fast with the CLI's own error
rather than silently proceeding without that access.

### Permissions and `worktree` for write tasks

A backend's *unspecified* default permission behavior is not guaranteed to
be safe. Confirmed by testing: a `claude` background task given no
`permission_mode` ran in its ambient **"auto" mode** and executed a shell
command and a file write with zero confirmation — there was nobody to ask,
so it just proceeded.

So: don't rely on an implicit default for a task that writes or runs
commands. Pass `permission_mode` explicitly —

- `"plan"` for a read-only preview of what a task *would* do, with no
  edits actually made (confirmed: the same write that succeeded unprompted
  under the default mode did not happen under `"plan"`).
- `"acceptEdits"` once you've decided edits are fine.

Also pass `worktree=True` (or a name string) for any task that writes or
runs commands, when `cwd` is a git repo. Confirmed by testing: the task's
actual files land under `<repo>/.claude/worktrees/<name>/` on their own
branch, `task_status`'s `cwd` field reports that path (not the original
repo root), and the live repo is untouched — `git status`/`git diff` there
shows nothing until you review the worktree's own diff and merge
deliberately. `claude rm <task_id>` refuses to discard a worktree with
uncommitted changes, so an unreviewed write can't be silently lost either.
`--worktree` needs `cwd` to already be a git repo — it fails with a clear
error otherwise.

Note a `claude` nuance found while testing `"plan"`: it blocks *writes*
(confirmed above) but still runs simple *read-only* commands directly
rather than only describing a plan for them — e.g. `cat` on a file it was
asked to read happened immediately under `"plan"`, with Claude noting "this
was a simple read-only ... not a planning task". So `"plan"` is a safety
net against edits, not a guarantee that literally nothing executes.

### Scoping a specific permission with `settings`

Rather than widen `permission_mode` to something that approves everything
(`"bypassPermissions"` / `--dangerously-skip-permissions`), pass `settings`
to approve only the one action a task actually needs — a one-off
`settings.json`-shaped object forwarded to the backend's own `--settings`
flag (`claude` supports it), without touching its persistent global
settings.

Confirmed by testing: `{"permissions": {"allow": ["Write"]}}` unblocked a
file write that `permission_mode="manual"` otherwise flatly denied ("I
don't have permission to write that file") with no rule present. Claude's
rule values are tool names (`"Write"`, `"Edit"`, `"Bash"`, ...).

## Backends

- `claude` — wraps the `claude` CLI's native background sessions
  (`claude --bg`, `claude agents --json`, `claude logs`, `claude stop`).

  `claude logs` prints a raw terminal recording (cursor moves, truecolor
  ANSI, full-screen redraws) meant for a live terminal, not for reading as
  text — literal escape codes otherwise leak into `task_logs`. This backend
  replays it through a `pyte` virtual terminal (`_render_terminal_output`)
  and returns the resulting screen as plain text instead. The recording
  doesn't declare its own terminal size, so the virtual screen is sized to
  match observed sessions (200x60); decorative chrome (borders, footer
  hints) can still misalign at that guessed size, but the actual
  conversation content (prompt, response, status) renders cleanly.

  `send_message` drives `claude attach <task_id>` through a pty, the same
  way a person at a real terminal would: it types the message into the
  input box and presses enter. Confirmed by testing: this works whether
  the session is idle (submits and answers immediately, in the same
  attach) or actively mid-turn — the TUI itself queues a message typed in
  while busy ("Queued · ctrl+x ctrl+s to send now") and delivers it to the
  same turn once that turn finishes, no interrupt, no fork, no new task
  id. `ctrl+z` cleanly detaches afterwards (confirmed: the attach process
  exits on its own, the background session is untouched).

  This is scripting a UI built for a human, not a documented programmatic
  interface, so it can fail to reach a recognizable screen state (e.g. an
  unexpected prompt, a permission dialog, a terminal-size mismatch). When
  it does, `send_message` falls back to the older, cruder path: wait
  (polling `status`) for the session to go idle, then `claude stop
  <id>` + `claude --bg --resume <full-session-id> <message>`. Two things
  confirmed by testing, both required for that fallback to continue in
  place rather than fork a copy under a new id: (1) `--resume` needs the
  *full* session UUID (`claude agents --json`'s `sessionId`), not the
  short id `--bg` prints and this backend uses as `task_id` — the short id
  makes it start a copy instead of resuming. (2) a backgrounded session
  stays resident (its process keeps running) even once finished/idle, and
  `--resume` on a still-resident session also forks a copy ("session <id>
  is already running") — so `stop <id>` is called first (a no-op if it had
  already exited). The wait-for-idle step is what keeps this fallback from
  interrupting active work the way a bare stop+resume would.

### Adding a backend

Add a module under `src/agent_runner/backends/`, subclass
`AgentBackend` (see `backends/base.py`), decorate the class with
`@register_backend("name")`, and import the module from `server.py`. No
other code needs to change.

## Running

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
python -m agent_runner.server   # speaks MCP over stdio
```

### Wiring into Claude Code

Add to an MCP config (e.g. `claude mcp add`, or a `.mcp.json`):

```json
{
  "mcpServers": {
    "agent-runner": {
      "command": "/absolute/path/to/agent-runner/.venv/bin/python",
      "args": ["-m", "agent_runner.server"]
    }
  }
}
```

### Installing the companion skill

Packaged as an installable [Agent Skill](https://agentskills.io)
(`skills/agent-runner/SKILL.md`), so an agent calls it on its own when
delegating work here — covers picking a permission mode deliberately,
using a worktree for code changes, polling, continuing a conversation
with `send_message`, and reviewing results before applying them — instead
of you having to spell all that out by hand each time.

Once this repo is pushed somewhere `npx skills`/`gh skill` can reach it,
install with either:

```bash
npx skills add maximtcapenko/agent-runner
# or
gh skill install maximtcapenko/agent-runner
```

Until it's published there, symlink it in locally:

```bash
# project-scoped (this repo only)
mkdir -p .claude/skills
ln -s ../../skills/agent-runner .claude/skills/agent-runner

# or user-scoped (every project)
ln -s /absolute/path/to/agent-runner/skills/agent-runner \
  ~/.claude/skills/agent-runner
```

## State

Task-id → backend mappings persist in `~/.agent-runner/tasks.json` so the
server can resume looking up a task's backend after a restart.
