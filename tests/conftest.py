from __future__ import annotations

import pytest

from agent_runner import registry


@pytest.fixture(autouse=True)
def isolated_registry_state(tmp_path, monkeypatch):
    """Every test gets its own tasks.json instead of touching the real
    ~/.agent-runner/tasks.json on whatever machine runs the suite."""
    monkeypatch.setattr(registry, "STATE_DIR", tmp_path)
    monkeypatch.setattr(registry, "STATE_FILE", tmp_path / "tasks.json")
