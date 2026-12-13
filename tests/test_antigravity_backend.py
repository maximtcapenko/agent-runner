from __future__ import annotations

import json
import subprocess
from unittest import mock

import pytest

from agent_runner.backends.antigravity import (
    AntigravityBackend,
    _finished_state,
    _parse_ndjson_events,
)


@pytest.mark.parametrize(
    "exit_code, result, expected",
    [
        (None, None, "unknown"),
        (0, None, "done"),
        (1, None, "failed"),
        (0, {"status": "SUCCESS"}, "done"),
        (0, {"status": "ERROR"}, "failed"),
        (0, {"status": "SUCCESS", "denied_actions": [{"action": "unsandboxed"}]}, "blocked"),
    ],
)
def test_finished_state(exit_code, result, expected):
    assert _finished_state(exit_code, result) == expected


def test_finished_state_denied_actions_wins_over_success_exit_code():
    # Regression guard: agy can exit 0 and report SUCCESS even when a tool
    # call was auto-denied headlessly (no response actually produced) —
    # denied_actions must still flag this as "blocked", not "done".
    assert _finished_state(0, {"status": "SUCCESS", "denied_actions": ["x"]}) == "blocked"


def test_parse_ndjson_events_extracts_model_and_result(tmp_path):
    log = tmp_path / "output.log"
    log.write_text(
        json.dumps({"event": "init", "init": {"model": "gemini-3.6-flash-low"}}) + "\n"
        + json.dumps({"event": "other"}) + "\n"
        + json.dumps({"event": "result", "result": {"status": "SUCCESS"}}) + "\n"
    )
    parsed = _parse_ndjson_events(log)
    assert parsed == {"model": "gemini-3.6-flash-low", "result": {"status": "SUCCESS"}}


def test_parse_ndjson_events_missing_file_returns_nones(tmp_path):
    assert _parse_ndjson_events(tmp_path / "does-not-exist.log") == {"model": None, "result": None}


def test_parse_ndjson_events_skips_malformed_lines(tmp_path):
    log = tmp_path / "output.log"
    log.write_text("not json\n" + json.dumps({"event": "init", "init": {"model": "m1"}}) + "\n")
    assert _parse_ndjson_events(log)["model"] == "m1"


def test_list_models_parses_tab_separated_output_and_skips_progress_line():
    backend = AntigravityBackend()
    fake_result = subprocess.CompletedProcess(
        args=["agy", "models"],
        returncode=0,
        stdout=(
            "Fetching available models...\n"
            "gemini-4-carbon-medium\tGemini 4 Carbon (Medium)\n"
            "gemini-4-neon-high\tGemini 4 Neon (High)\n"
        ),
    )
    with mock.patch.object(backend, "_resolve_cli", return_value="/usr/bin/agy"), \
         mock.patch("agent_runner.backends.antigravity.subprocess.run", return_value=fake_result) as run:
        result = backend.list_models()
    run.assert_called_once()
    assert result == {
        "source": "live",
        "models": [
            {"id": "gemini-4-carbon-medium", "name": "Gemini 4 Carbon (Medium)"},
            {"id": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
        ],
    }


def test_list_models_rejects_account():
    backend = AntigravityBackend()
    with pytest.raises(NotImplementedError):
        backend.list_models(account="work")


def test_list_models_raises_if_cli_not_found():
    backend = AntigravityBackend()
    with mock.patch.object(backend, "_resolve_cli", return_value=None):
        with pytest.raises(RuntimeError, match="agy CLI not found"):
            backend.list_models()
