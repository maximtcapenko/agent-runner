from __future__ import annotations

from agent_runner import registry


def test_record_and_lookup_task_roundtrip():
    registry.record_task(
        "t1", "claude", "/some/cwd", "my-task",
        model="opus", effort="high", account="work",
    )
    task = registry.lookup_task("t1")
    assert task == {
        "agent": "claude",
        "cwd": "/some/cwd",
        "name": "my-task",
        "model": "opus",
        "effort": "high",
        "add_dirs": None,
        "settings": None,
        "permission_mode": None,
        "worktree": None,
        "account": "work",
    }


def test_lookup_task_unknown_returns_none():
    assert registry.lookup_task("does-not-exist") is None


def test_lookup_agent_unknown_returns_none():
    assert registry.lookup_agent("does-not-exist") is None


def test_lookup_agent_returns_just_the_agent_name():
    registry.record_task("t1", "other-backend", None, None)
    assert registry.lookup_agent("t1") == "other-backend"


def test_all_tasks_includes_every_recorded_task():
    registry.record_task("t1", "claude", None, None)
    registry.record_task("t2", "other-backend", None, None)
    tasks = registry.all_tasks()
    assert set(tasks) == {"t1", "t2"}


def test_drop_task_removes_it_and_leaves_others():
    registry.record_task("t1", "claude", None, None)
    registry.record_task("t2", "claude", None, None)
    registry.drop_task("t1")
    assert registry.lookup_task("t1") is None
    assert registry.lookup_task("t2") is not None


def test_drop_task_unknown_is_a_noop():
    registry.drop_task("does-not-exist")  # must not raise


def test_state_persists_across_separate_loads():
    registry.record_task("t1", "claude", "/cwd", "name")
    # A fresh read (simulating a later call, possibly after a server
    # restart) must see what an earlier call wrote.
    assert registry.all_tasks()["t1"]["cwd"] == "/cwd"


def test_register_backend_and_get_backend_roundtrip():
    from agent_runner.backends.base import AgentBackend

    @registry.register_backend("fake-for-test")
    class FakeBackend(AgentBackend):
        def is_available(self):
            return True

        def start(self, prompt, **kwargs):
            return "task-id"

        def status(self, task_id, account=None):
            return {}

        def logs(self, task_id, account=None):
            return ""

        def stop(self, task_id, account=None):
            pass

    backend = registry.get_backend("fake-for-test")
    assert backend.name == "fake-for-test"
    assert "fake-for-test" in registry.available_backends()


def test_get_backend_unknown_raises_value_error():
    import pytest

    with pytest.raises(ValueError, match="Unknown agent backend"):
        registry.get_backend("does-not-exist")
