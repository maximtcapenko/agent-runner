from __future__ import annotations

import json

import pytest

from agent_runner.backends.claude import (
    ClaudeBackend,
    _find_transcript_path,
    _format_transcript,
    _read_transcript_entries,
    _render_terminal_output,
    _summarize_transcript,
)


def _write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records))


def test_read_transcript_entries_plain_text_turn(tmp_path):
    path = tmp_path / "session.jsonl"
    _write_jsonl(path, [
        {"type": "user", "isSidechain": False, "message": {"role": "user", "content": "hello"}},
        {"type": "assistant", "isSidechain": False, "message": {"role": "assistant", "content": [
            {"type": "text", "text": "hi there"},
        ]}},
    ])
    entries = _read_transcript_entries(path)
    assert entries == [
        {"role": "user", "text": "hello"},
        {"role": "assistant", "text": "hi there"},
    ]


def test_read_transcript_entries_tool_use_and_result(tmp_path):
    path = tmp_path / "session.jsonl"
    _write_jsonl(path, [
        {"type": "assistant", "isSidechain": False, "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "x", "name": "Bash", "input": {"command": "ls"}},
        ]}},
        {"type": "user", "isSidechain": False, "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "x", "content": "file1\nfile2", "is_error": False},
        ]}},
        {"type": "assistant", "isSidechain": False, "message": {"role": "assistant", "content": [
            {"type": "text", "text": "done"},
        ]}},
    ])
    entries = _read_transcript_entries(path)
    assert entries == [
        {"role": "assistant", "tool_use": "Bash", "input": {"command": "ls"}},
        {"role": "tool_result", "text": "file1\nfile2", "is_error": False},
        {"role": "assistant", "text": "done"},
    ]


def test_read_transcript_entries_tool_result_content_list(tmp_path):
    """A tool_result's content can itself be a list of {type: text} blocks
    (e.g. multi-part results) rather than a plain string."""
    path = tmp_path / "session.jsonl"
    _write_jsonl(path, [
        {"type": "user", "isSidechain": False, "message": {"role": "user", "content": [
            {"type": "tool_result", "content": [{"type": "text", "text": "part1"}, {"type": "text", "text": "part2"}]},
        ]}},
    ])
    entries = _read_transcript_entries(path)
    assert entries == [{"role": "tool_result", "text": "part1\npart2", "is_error": False}]


def test_read_transcript_entries_skips_sidechain(tmp_path):
    path = tmp_path / "session.jsonl"
    _write_jsonl(path, [
        {"type": "assistant", "isSidechain": True, "message": {"role": "assistant", "content": [
            {"type": "text", "text": "subagent chatter"},
        ]}},
        {"type": "assistant", "isSidechain": False, "message": {"role": "assistant", "content": [
            {"type": "text", "text": "main thread"},
        ]}},
    ])
    entries = _read_transcript_entries(path)
    assert entries == [{"role": "assistant", "text": "main thread"}]


def test_read_transcript_entries_skips_unrelated_record_types(tmp_path):
    path = tmp_path / "session.jsonl"
    _write_jsonl(path, [
        {"type": "mode", "mode": "auto", "sessionId": "s1"},
        {"type": "system", "subtype": "turn_duration"},
        {"type": "user", "isSidechain": False, "message": {"role": "user", "content": "hi"}},
    ])
    entries = _read_transcript_entries(path)
    assert entries == [{"role": "user", "text": "hi"}]


def test_read_transcript_entries_skips_malformed_lines(tmp_path):
    path = tmp_path / "session.jsonl"
    path.write_text(
        '{"type": "user", "isSidechain": false, "message": {"role": "user", "content": "ok"}}\n'
        "not json at all\n"
        "\n"
    )
    entries = _read_transcript_entries(path)
    assert entries == [{"role": "user", "text": "ok"}]


def test_summarize_transcript_duration_and_tokens(tmp_path):
    path = tmp_path / "session.jsonl"
    _write_jsonl(path, [
        {
            "type": "assistant", "isSidechain": False, "timestamp": "2026-01-01T00:00:00.000Z",
            "effort": "medium", "requestedModel": "claude-sonnet-5",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "hi"}], "model": "claude-sonnet-5",
                        "usage": {"input_tokens": 10, "output_tokens": 20,
                                  "cache_creation_input_tokens": 5, "cache_read_input_tokens": 1}},
        },
        {
            "type": "assistant", "isSidechain": False, "timestamp": "2026-01-01T00:01:30.000Z",
            "effort": "high", "requestedModel": "claude-opus-5-5",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}], "model": "claude-opus-5-5",
                        "usage": {"input_tokens": 2, "output_tokens": 3,
                                  "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}},
        },
    ])
    summary = _summarize_transcript(path)
    assert summary["duration_seconds"] == 90.0
    assert summary["tokens"] == {
        "input": 12, "output": 23, "cache_creation": 5, "cache_read": 1, "total": 41,
    }
    assert summary["subagents"] == {"count": 0, "launched": []}
    # Last assistant record wins, reflecting where the session ended up.
    assert summary["model"] == "claude-opus-5-5"
    assert summary["effort"] == "high"


def test_summarize_transcript_counts_subagents(tmp_path):
    path = tmp_path / "session.jsonl"
    _write_jsonl(path, [
        {
            "type": "assistant", "isSidechain": False, "timestamp": "2026-01-01T00:00:00.000Z",
            "message": {"role": "assistant", "content": [
                {"type": "tool_use", "name": "Task", "input": {
                    "subagent_type": "Explore", "description": "find callers",
                    "model": "haiku", "effort": "low",
                }},
            ]},
        },
        {
            "type": "assistant", "isSidechain": True, "timestamp": "2026-01-01T00:00:05.000Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "subagent chatter"}]},
        },
    ])
    summary = _summarize_transcript(path)
    assert summary["subagents"] == {
        "count": 1,
        "launched": [{
            "subagent_type": "Explore", "description": "find callers",
            "model": "haiku", "effort": "low",
        }],
    }


def test_summarize_transcript_no_timestamps_yields_none_duration(tmp_path):
    path = tmp_path / "session.jsonl"
    _write_jsonl(path, [
        {"type": "assistant", "isSidechain": False, "message": {"role": "assistant", "content": "hi"}},
    ])
    summary = _summarize_transcript(path)
    assert summary["duration_seconds"] is None


def test_format_transcript_renders_readable_text():
    entries = [
        {"role": "user", "text": "list files"},
        {"role": "assistant", "tool_use": "Bash", "input": {"command": "ls"}},
        {"role": "tool_result", "text": "a.py\nb.py", "is_error": False},
        {"role": "assistant", "text": "found two files"},
    ]
    rendered = _format_transcript(entries)
    assert rendered == (
        "[user] list files\n"
        '[assistant] -> Bash({"command": "ls"})\n'
        "  [tool result] a.py\nb.py\n"
        "[assistant] found two files"
    )


def test_format_transcript_marks_tool_errors():
    entries = [{"role": "tool_result", "text": "boom", "is_error": True}]
    assert _format_transcript(entries) == "  [tool error] boom"


def test_find_transcript_path_default_account(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    session_id = "abc-123"
    transcript = tmp_path / ".claude" / "projects" / "-some-project" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("")
    found = _find_transcript_path(session_id, account=None)
    assert found == transcript


def test_find_transcript_path_uses_account_config_dir(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    session_id = "abc-123"
    transcript = tmp_path / ".claude-work" / "projects" / "-some-project" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("")
    assert _find_transcript_path(session_id, account="work") == transcript
    # Not found under the default (accountless) config dir.
    assert _find_transcript_path(session_id, account=None) is None


def test_find_transcript_path_missing_returns_none(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    assert _find_transcript_path("nope", account=None) is None


def test_render_terminal_output_strips_trailing_blank_lines():
    rendered = _render_terminal_output("hello\r\nworld\r\n")
    lines = rendered.split("\n")
    assert lines[0].strip() == "hello"
    assert lines[1].strip() == "world"
    assert rendered == rendered.rstrip("\n")


def test_status_prefers_transcript_result_as_last_assistant_text(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    backend = ClaudeBackend()
    session = {"id": "t1", "sessionId": "sess-1", "state": "done"}
    monkeypatch.setattr(backend, "_find_session", lambda task_id, account: session)

    transcript = tmp_path / ".claude" / "projects" / "-proj" / "sess-1.jsonl"
    _write_jsonl(transcript, [
        {"type": "user", "isSidechain": False, "message": {"role": "user", "content": "do X"}},
        {"type": "assistant", "isSidechain": False, "message": {"role": "assistant", "content": [
            {"type": "text", "text": "first thought"},
        ]}},
        {"type": "assistant", "isSidechain": False, "message": {"role": "assistant", "content": [
            {"type": "text", "text": "final answer"},
        ]}},
    ])

    status = backend.status("t1")
    assert status["result"] == "final answer"
    assert status["state"] == "done"
    assert status["subagents"] == {"count": 0, "launched": []}
    assert status["tokens"] == {"input": 0, "output": 0, "cache_creation": 0, "cache_read": 0, "total": 0}


def test_status_unknown_session_reports_unknown_state():
    backend = ClaudeBackend()
    import unittest.mock as mock

    with mock.patch.object(backend, "_find_session", return_value=None):
        assert backend.status("missing") == {"task_id": "missing", "state": "unknown"}


def test_logs_uses_transcript_when_available(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    backend = ClaudeBackend()
    session = {"id": "t1", "sessionId": "sess-1"}
    monkeypatch.setattr(backend, "_find_session", lambda task_id, account: session)

    transcript = tmp_path / ".claude" / "projects" / "-proj" / "sess-1.jsonl"
    _write_jsonl(transcript, [
        {"type": "user", "isSidechain": False, "message": {"role": "user", "content": "hi"}},
        {"type": "assistant", "isSidechain": False, "message": {"role": "assistant", "content": [
            {"type": "text", "text": "hello back"},
        ]}},
    ])

    logs = backend.logs("t1")
    assert logs == "[user] hi\n[assistant] hello back"


def test_list_models_is_a_static_fallback():
    backend = ClaudeBackend()
    result = backend.list_models()
    assert result["source"] == "static"
    ids = {m["id"] for m in result["models"]}
    assert ids == {"opus", "sonnet", "haiku", "fable"}
