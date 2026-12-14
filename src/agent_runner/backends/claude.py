from __future__ import annotations

import json
import os
import pty
import select
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pyte

from ..registry import register_backend
from .base import AgentBackend


def _find_transcript_path(session_id: str, account: str | None) -> Path | None:
    """Locate the structured JSONL transcript Claude Code itself writes for
    this session, under <config_dir>/projects/<cwd-encoded>/<session_id>.jsonl.
    Globbed by session_id (a UUID, unique enough on its own) rather than
    reproducing Claude's own cwd -> directory-name encoding scheme, which
    isn't documented and would be one more thing to keep in sync with it.
    """
    config_dir = Path.home() / f".claude-{account}" if account else Path.home() / ".claude"
    matches = list(config_dir.glob(f"projects/*/{session_id}.jsonl"))
    return matches[0] if matches else None


def _read_transcript_entries(path: Path) -> list[dict[str, Any]]:
    """Parse a session's JSONL transcript into the main conversation's
    turns: assistant text, tool calls, and their results, in order.
    Skips isSidechain entries (subagent-internal chatter from the Task
    tool, not the main thread) and every other record type the file
    carries (mode changes, permission state, telemetry, etc).
    """
    entries: list[dict[str, Any]] = []
    for line in path.read_text(errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if record.get("type") not in ("user", "assistant") or record.get("isSidechain"):
            continue
        role = record.get("message", {}).get("role")
        content = record.get("message", {}).get("content")
        if isinstance(content, str):
            entries.append({"role": role, "text": content})
            continue
        for item in content or []:
            kind = item.get("type")
            if kind == "text":
                entries.append({"role": role, "text": item.get("text", "")})
            elif kind == "tool_use":
                entries.append(
                    {"role": role, "tool_use": item.get("name"), "input": item.get("input")}
                )
            elif kind == "tool_result":
                result_content = item.get("content")
                if isinstance(result_content, list):
                    result_content = "\n".join(
                        c.get("text", "") for c in result_content if isinstance(c, dict)
                    )
                entries.append(
                    {"role": "tool_result", "text": result_content, "is_error": item.get("is_error", False)}
                )
    return entries


def _summarize_transcript(path: Path) -> dict[str, Any]:
    """Tally what the per-entry parse above skips: wall-clock duration
    (first to last record timestamp), total token usage (summed across
    every assistant message's "usage" block, main thread and subagents
    alike, since both spend real tokens), and how many subagents the Task
    tool launched (and with what, when given).
    """
    first_ts: datetime | None = None
    last_ts: datetime | None = None
    tokens = {"input": 0, "output": 0, "cache_creation": 0, "cache_read": 0}
    subagents: list[dict[str, Any]] = []
    model: str | None = None
    effort: str | None = None
    for line in path.read_text(errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        ts_raw = record.get("timestamp")
        if ts_raw:
            try:
                ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            except ValueError:
                ts = None
            if ts is not None:
                if first_ts is None or ts < first_ts:
                    first_ts = ts
                if last_ts is None or ts > last_ts:
                    last_ts = ts
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        usage = message.get("usage")
        if isinstance(usage, dict):
            tokens["input"] += usage.get("input_tokens", 0) or 0
            tokens["output"] += usage.get("output_tokens", 0) or 0
            tokens["cache_creation"] += usage.get("cache_creation_input_tokens", 0) or 0
            tokens["cache_read"] += usage.get("cache_read_input_tokens", 0) or 0
        if record.get("isSidechain"):
            continue
        # Last main-thread assistant record wins, same "most recent" logic
        # as the result text above — a mid-session model/effort switch
        # should report where the session ended up, not where it started.
        if record.get("type") == "assistant":
            model = record.get("requestedModel") or message.get("model") or model
            effort = record.get("effort") or effort
        content = message.get("content")
        for item in content or []:
            if isinstance(item, dict) and item.get("type") == "tool_use" and item.get("name") == "Task":
                task_input = item.get("input") or {}
                subagents.append(
                    {
                        "subagent_type": task_input.get("subagent_type"),
                        "description": task_input.get("description"),
                        "model": task_input.get("model"),
                        "effort": task_input.get("effort"),
                    }
                )
    tokens["total"] = sum(tokens.values())
    return {
        "duration_seconds": (
            (last_ts - first_ts).total_seconds() if first_ts and last_ts else None
        ),
        "model": model,
        "effort": effort,
        "tokens": tokens,
        "subagents": {"count": len(subagents), "launched": subagents},
    }


def _format_transcript(entries: list[dict[str, Any]]) -> str:
    lines = []
    for entry in entries:
        if "tool_use" in entry:
            lines.append(f"[assistant] -> {entry['tool_use']}({json.dumps(entry.get('input') or {})})")
        elif entry.get("role") == "tool_result":
            marker = "tool error" if entry.get("is_error") else "tool result"
            lines.append(f"  [{marker}] {entry.get('text', '')}")
        else:
            lines.append(f"[{entry.get('role')}] {entry.get('text', '')}")
    return "\n".join(lines)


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


class _AttachFailed(RuntimeError):
    """The pty-driven `claude attach` dance didn't reach a confirmed state
    (prompt never appeared, or neither "Queued" nor an emptied input box
    showed up after submitting) — caller should fall back to stop+resume."""


class _LivePty:
    """Feeds everything `claude attach` writes to a pty fd into a single,
    continuously-updated virtual terminal (same approach as
    `_render_terminal_output`, but live). The screen/stream must stay the
    same object across waits, not get recreated per call — `claude attach`
    repaints the screen with relative cursor moves and partial redraws
    computed against whatever frame came before, so resetting to a blank
    screen mid-stream would mis-render anything that isn't a full redraw.
    """

    def __init__(self, fd: int) -> None:
        self._fd = fd
        self._screen = pyte.Screen(200, 60)
        self._stream = pyte.Stream(self._screen)

    def rendered(self) -> str:
        lines = [line.rstrip() for line in self._screen.display]
        while lines and not lines[-1]:
            lines.pop()
        return "\n".join(lines)

    def wait_until(self, is_ready: Any, timeout: float, poll_interval: float = 0.2) -> str:
        """Block until `is_ready(rendered_text)` is True, returning the
        rendered text. Raises `_AttachFailed` on timeout or if the pty
        closes first (e.g. the task id doesn't exist, or the session
        already exited).
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ready, _, _ = select.select([self._fd], [], [], poll_interval)
            if ready:
                try:
                    chunk = os.read(self._fd, 65536)
                except OSError:
                    raise _AttachFailed("attach session's pty closed unexpectedly")
                if not chunk:
                    raise _AttachFailed("attach session's pty closed unexpectedly")
                self._stream.feed(chunk.decode("utf-8", errors="replace"))
            text = self.rendered()
            if is_ready(text):
                return text
        raise _AttachFailed(f"timed out after {timeout}s waiting for expected screen state")


def _has_empty_prompt(text: str) -> bool:
    """True once the attach TUI's input box is rendered and empty — the
    "❯" line on its own, with nothing typed into it. True both when idle
    (ready for a fresh prompt) and mid-turn (ready, but a message typed in
    gets queued rather than submitted straight away) — confirmed by
    testing, both initially and right after a submission completes.
    """
    return any(line.strip() == "❯" for line in text.splitlines())


@register_backend("claude")
class ClaudeBackend(AgentBackend):
    """Wraps the `claude` CLI's native background-session support
    (`claude --bg`, `claude agents --json`, `claude logs`, `claude stop`).
    """

    cli = "claude"

    # `claude` has no subcommand that lists models (checked --help; a
    # literal `claude models` is just passed through as a prompt, which
    # answers from the model's own recall rather than a real API — not
    # trustworthy as a programmatic source). These are the documented
    # aliases from `claude --help`'s --model flag description: a static
    # fallback, not verified live against any particular account, and
    # not guaranteed to stay current as new models ship.
    KNOWN_MODEL_ALIASES = [
        {"id": "opus", "name": "Opus (alias for the latest Opus model)"},
        {"id": "sonnet", "name": "Sonnet (alias for the latest Sonnet model)"},
        {"id": "haiku", "name": "Haiku (alias for the latest Haiku model)"},
        {"id": "fable", "name": "Fable (alias for the latest Fable model)"},
    ]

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
        status = dict(session)
        transcript_path = _find_transcript_path(session.get("sessionId", task_id), account)
        if transcript_path is not None:
            entries = _read_transcript_entries(transcript_path)
            last_text = next(
                (e["text"] for e in reversed(entries) if e.get("role") == "assistant" and "text" in e),
                None,
            )
            if last_text is not None:
                status["result"] = last_text
            status.update(_summarize_transcript(transcript_path))
        return status

    def logs(self, task_id: str, account: str | None = None) -> str:
        session = self._find_session(task_id, account)
        session_id = session.get("sessionId", task_id) if session else task_id
        transcript_path = _find_transcript_path(session_id, account)
        if transcript_path is not None:
            entries = _read_transcript_entries(transcript_path)
            if entries:
                return _format_transcript(entries)
        # Fallback for when no structured transcript was found (e.g. an
        # older Claude Code version, or the session file was removed):
        # the raw terminal recording, replayed to its final screen state.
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
        self, task_id: str, message: str, account: str | None = None,
        timeout: float = 300,
    ) -> dict[str, Any]:
        if self._find_session(task_id, account) is None:
            raise ValueError(f"No claude session found for task id '{task_id}'")
        try:
            self._send_via_attach(task_id, message, account=account, timeout=timeout)
            return {"task_id": task_id, "continued_in_place": True}
        except _AttachFailed:
            # Driving `claude attach` through a pty is scripting a TUI built
            # for humans — fall back to the cruder but more predictable
            # stop+resume path rather than leaving the message unsent.
            return self._send_via_resume(task_id, message, account=account, timeout=timeout)

    def _send_via_attach(
        self, task_id: str, message: str, account: str | None = None, timeout: float = 300,
    ) -> None:
        """Drive `claude attach <task_id>` through a pty, as a human would:
        type the message into its input box and press enter. Confirmed by
        testing: this works whether the session is idle (submits and
        answers immediately, in-process) or actively mid-turn (the TUI
        queues it — "Queued · ctrl+x ctrl+s to send now" — and it's
        delivered to the same turn once that turn finishes, no fork, no
        new task id). `ctrl+z` cleanly detaches afterwards; the CLI's own
        --help text for `attach` confirms "the session keeps running either
        way", also confirmed by testing (the attach process itself exits,
        the background session is untouched).

        This is scripting a UI meant for a human at a real terminal, not a
        documented programmatic interface — treat failures as expected
        and let the caller fall back, not as a bug to chase.
        """
        pid, fd = pty.fork()
        if pid == 0:
            env = self._env(account)
            if env is not None:
                os.environ.clear()
                os.environ.update(env)
            os.execvp(self.cli, [self.cli, "attach", task_id])
            os._exit(127)  # pragma: no cover - only reached if execvp fails

        try:
            live = _LivePty(fd)
            # The input box is an empty "❯" line once the TUI has finished
            # rendering — true whether the session is idle or mid-turn.
            live.wait_until(_has_empty_prompt, timeout=20)

            os.write(fd, message.encode())
            # Confirm the keystrokes actually landed (the box now echoes
            # part of the message) before trusting any later "empty again"
            # reading — otherwise that check could pass on the stale,
            # pre-keystroke render above without having read any new bytes.
            needle = message[:20]
            live.wait_until(lambda text: needle in text, timeout=10)

            os.write(fd, b"\r")
            # Either it's queued behind an active turn, or it was idle and
            # the input box has already emptied back out again (submitted,
            # whether or not the answer has streamed back yet).
            live.wait_until(
                lambda text: "Queued" in text or _has_empty_prompt(text),
                timeout=min(timeout, 20),
            )
        finally:
            try:
                os.write(fd, b"\x1a")  # ctrl+z: detach, session keeps running
            except OSError:
                pass
            for _ in range(15):
                try:
                    done_pid, _ = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    break
                if done_pid == pid:
                    break
                time.sleep(0.2)
            try:
                os.close(fd)
            except OSError:
                pass

    def _send_via_resume(
        self, task_id: str, message: str, account: str | None = None, timeout: float = 300,
    ) -> dict[str, Any]:
        """Fallback for when `_send_via_attach` can't confirm the message
        landed: wait for the session to go idle, then stop+resume it.

        "status" is "busy" only while actively mid-turn (confirmed by
        testing: "idle" the moment a turn ends, even though the process
        stays resident). Waiting it out, rather than interrupting
        immediately, keeps this fallback from cutting off live work the
        same way the plain stop+resume used to.
        """
        deadline = time.monotonic() + timeout
        session = self._find_session(task_id, account)
        while session is not None and session.get("status") == "busy":
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"task '{task_id}' still busy after {timeout}s; message not "
                    "sent. Retry send_message (optionally with a larger "
                    "timeout), or stop_task first to interrupt it."
                )
            time.sleep(5)
            session = self._find_session(task_id, account)
        if session is None:
            raise ValueError(f"No claude session found for task id '{task_id}'")
        full_session_id = session.get("sessionId", task_id)

        # A backgrounded claude session stays resident (process alive) even
        # once it's finished and idle. --resume on a still-resident session
        # forks a copy under a new id instead of continuing in place
        # ("session <id> is already running"), so stop it first — this is
        # a no-op (confirmed by testing) if it had already exited on its
        # own. By this point the wait above has made sure it's idle, so
        # this no longer interrupts an active turn.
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

    def list_models(self, account: str | None = None) -> dict[str, Any]:
        return {"source": "static", "models": list(self.KNOWN_MODEL_ALIASES)}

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
