# agent-runner

An MCP server that starts and monitors background coding-agent sessions
(Claude Code today; pluggable for others) so one agent can delegate a task
to another and check back on it later, using the agent's own native
background-session support rather than a custom process manager.

## Tools

- `list_agents()` — supported backends and whether each is usable here.
- `start_task(agent, prompt, cwd=None, name=None, model=None, effort=None, add_dirs=None, permission_mode=None, worktree=None, settings=None)`
  — start a background task, returns `{task_id, agent}`.
- `task_status(task_id)` — current state.
- `task_logs(task_id)` — recent output.
- `stop_task(task_id)` — stop it; the backend's own session is kept where it
  supports resuming.
- `send_message(task_id, message)` — continue a task's conversation with a
  follow-up message (relay feedback, answer a question it raised, ask for a
  revision), preserving what it already knows/did, rather than starting an
  unrelated new task. Returns `{task_id, continued_in_place}`; if
  `continued_in_place` is false, the original `task_id` is now stale — poll
  the new one instead. Not every backend supports this (raises if not).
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
so it just proceeded. (Antigravity's headless default goes the other way —
it auto-*denies* anything needing approval, reported via `denied_actions`,
see above — so "the backend's default" means different things per backend.)

So: don't rely on an implicit default for a task that writes or runs
commands. Pass `permission_mode` explicitly —

- `"plan"` for a read-only preview of what a task *would* do, with no
  edits actually made (confirmed: the same write that succeeded unprompted
  under the default mode did not happen under `"plan"`).
- `"acceptEdits"` (claude) / `"accept-edits"` (antigravity) once you've
  decided edits are fine.

For `claude` specifically, also pass `worktree=True` (or a name string) for
any task that writes or runs commands, when `cwd` is a git repo. Confirmed
by testing: the task's actual files land under
`<repo>/.claude/worktrees/<name>/` on their own branch, `task_status`'s
`cwd` field reports that path (not the original repo root), and the live
repo is untouched — `git status`/`git diff` there shows nothing until you
review the worktree's own diff and merge deliberately.
`claude rm <task_id>` refuses to discard a worktree with uncommitted
changes, so an unreviewed write can't be silently lost either. `--worktree`
needs `cwd` to already be a git repo — it fails with a clear error
otherwise. Antigravity has no equivalent; `worktree` raises for it.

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
flag (both `claude` and `agy` support it), without touching either
backend's persistent global settings.

Both confirmed by testing, from opposite starting points:

- `antigravity`: `{"permissions": {"allow": ["command(ls)"]}}` let an `ls`
  call through (previously auto-denied in headless mode, see
  `denied_actions` above) while a *different*, unlisted command
  (`whoami`) in the same run was still denied — the rule is scoped to
  the exact command named, not a blanket unlock.
- `claude`: `{"permissions": {"allow": ["Write"]}}` unblocked a file write
  that `permission_mode="manual"` otherwise flatly denied ("I don't have
  permission to write that file") with no rule present. Claude's rule
  values are tool names (`"Write"`, `"Edit"`, `"Bash"`, ...), not shell
  command strings like Antigravity's.

For `antigravity`, `command(<name>)` is often not enough by itself. When a
command can't run fully sandboxed, `agy` retries it with `BypassSandbox:
true`, which is gated by a *second, independent* permission type —
`"unsandboxed"` — denied in headless mode exactly like the first, with its
own error naming `unsandboxed(<target>)` as the rule to add. Confirmed:
`{"permissions": {"allow": ["command(rg)"]}}` alone was not enough for an
`rg` search that needed to escape the sandbox — it still came back
`denied_actions: [{"action": "unsandboxed", ...}]`. Allow **both**:

```json
{"permissions": {"allow": ["command(rg)", "unsandboxed(rg)"]}}
```

## Backends

**antigravity is currently disabled** — its code below is unchanged, but
`server.py` doesn't import/register it, so it won't show up in
`list_agents` and `start_task` rejects `agent="antigravity"` with "Unknown
agent backend". Uncomment the import in `server.py` to re-enable it.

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

  `send_message` wraps `claude --bg --resume <full-session-id> <message>`.
  Two things confirmed by testing, both required to continue in place
  rather than fork a copy under a new id: (1) `--resume` needs the *full*
  session UUID (`claude agents --json`'s `sessionId`), not the short id
  `--bg` prints and this backend uses as `task_id` — the short id makes it
  start a copy instead of resuming. (2) a backgrounded session stays
  resident (its process keeps running) even once finished/idle, and
  `--resume` on a still-resident session also forks a copy ("session <id>
  is already running") — so this backend calls `claude stop <id>` first
  (a no-op if it had already exited) before resuming. If the task was
  actively mid-turn, this interrupts it, since there's no way to queue
  input into a live run headlessly.
- `antigravity` — wraps Antigravity's `agy` CLI (not the `Antigravity.app`
  GUI — that's a separate thing and launching it isn't what this backend
  does). Unlike `claude`, `agy -p` runs a single prompt synchronously and
  exits; there's no native background-session manager, so this backend
  starts it as its own detached subprocess, logging output to
  `~/.agent-runner/antigravity/<task_id>/output.log` and tracking it by pid.
  Exact exit-code status is only available within the same server process
  run that started a task; across a server restart, `task_status` falls
  back to a pid-liveness check only.

  Runs with `--output-format stream-json`, so `task_status` can report
  which model actually ran (parsed from the stream's `init` event, visible
  even while the task is still running) and, once it finishes, the full
  result (status, response text, token usage) parsed from the stream's
  `result` event — not just an exit code.

  `agy` never reports which model it used unless `--model` was passed
  explicitly — its `init` event omits the `model` key entirely otherwise,
  and no `agy` subcommand exposes its silent default either. So this
  backend always passes `--model` explicitly, falling back to
  `AntigravityBackend.DEFAULT_MODEL` ("gemini-3.6-flash-low") when the
  caller doesn't name one, rather than depending on agy's own unlisted
  default (which could also change between `agy` versions). Change that
  constant to pick a different default.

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
