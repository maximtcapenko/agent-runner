from __future__ import annotations

import asyncio
import threading

import pytest

from agent_runner import registry, server


class FakeBackend:
    def __init__(self, status_result=None, running_tasks=None, start_task_id="new-task"):
        self._status_result = status_result or {}
        self._running_tasks = running_tasks
        self._start_task_id = start_task_id

    def is_available(self):
        return True

    def status(self, task_id, account=None):
        return dict(self._status_result)

    def list_tasks(self, include_completed=False, account=None):
        if self._running_tasks is None:
            raise NotImplementedError
        return self._running_tasks

    def start(self, prompt, **kwargs):
        return self._start_task_id


def test_task_status_fills_in_missing_fields_from_registry(monkeypatch):
    registry.record_task(
        "t1", "claude", "/cwd", "name", model="opus", effort="high", account="work",
    )
    backend = FakeBackend(status_result={"state": "running"})
    monkeypatch.setattr(registry, "get_backend", lambda name: backend)

    status = server.task_status("t1")
    assert status["state"] == "running"
    assert status["agent"] == "claude"
    assert status["model"] == "opus"
    assert status["effort"] == "high"
    assert status["account"] == "work"


def test_task_status_backend_values_win_over_registry(monkeypatch):
    registry.record_task("t1", "fake", None, None, model="recorded-model")
    backend = FakeBackend(status_result={"state": "running", "model": "actual-model-from-init-event"})
    monkeypatch.setattr(registry, "get_backend", lambda name: backend)

    status = server.task_status("t1")
    assert status["model"] == "actual-model-from-init-event"


def test_task_status_unknown_task_raises():
    with pytest.raises(ValueError, match="Unknown task id"):
        server.task_status("does-not-exist")


def test_agent_capacity_reports_room(monkeypatch):
    backend = FakeBackend(running_tasks=[{"id": "a"}, {"id": "b"}])
    monkeypatch.setattr(registry, "get_backend", lambda name: backend)
    monkeypatch.setattr(server, "MAX_CONCURRENT_AGENTS", 5)

    result = server.agent_capacity("claude")
    assert result == {"running": 2, "max": 5, "available": 3}


def test_agent_capacity_none_when_backend_cannot_list_tasks(monkeypatch):
    backend = FakeBackend(running_tasks=None)
    monkeypatch.setattr(registry, "get_backend", lambda name: backend)

    result = server.agent_capacity("claude")
    assert result["running"] is None
    assert result["available"] is None


def test_agent_capacity_unavailable_backend_raises(monkeypatch):
    class Unavailable(FakeBackend):
        def is_available(self):
            return False

    monkeypatch.setattr(registry, "get_backend", lambda name: Unavailable())
    with pytest.raises(ValueError, match="not available"):
        server.agent_capacity("claude")


def test_start_task_rejected_when_at_capacity(monkeypatch):
    backend = FakeBackend(running_tasks=[{"id": "a"}, {"id": "b"}])
    monkeypatch.setattr(registry, "get_backend", lambda name: backend)
    monkeypatch.setattr(server, "MAX_CONCURRENT_AGENTS", 2)

    with pytest.raises(ValueError, match="At capacity"):
        server.start_task("claude", "do something")


def test_start_task_allowed_under_capacity_and_records_it(monkeypatch):
    backend = FakeBackend(running_tasks=[{"id": "a"}], start_task_id="new-task-id")
    monkeypatch.setattr(registry, "get_backend", lambda name: backend)
    monkeypatch.setattr(server, "MAX_CONCURRENT_AGENTS", 5)

    result = server.start_task("claude", "do something", model="opus")
    assert result == {"task_id": "new-task-id", "agent": "claude"}
    assert registry.lookup_task("new-task-id")["model"] == "opus"


def test_start_task_unavailable_backend_raises(monkeypatch):
    class Unavailable(FakeBackend):
        def is_available(self):
            return False

    monkeypatch.setattr(registry, "get_backend", lambda name: Unavailable())
    with pytest.raises(ValueError, match="not available"):
        server.start_task("claude", "do something")


def test_list_models_delegates_to_backend(monkeypatch):
    class ModelsBackend(FakeBackend):
        def list_models(self, account=None):
            return {"source": "live", "models": [{"id": "m1", "name": "Model 1"}]}

    monkeypatch.setattr(registry, "get_backend", lambda name: ModelsBackend())
    result = server.list_models("claude")
    assert result == {"source": "live", "models": [{"id": "m1", "name": "Model 1"}]}


def test_list_tasks_returns_everything_recorded(monkeypatch):
    registry.record_task("t1", "claude", "/cwd1", "name1")
    registry.record_task("t2", "fake", "/cwd2", "name2")
    tasks = {t["task_id"]: t for t in server.list_tasks()}
    assert set(tasks) == {"t1", "t2"}
    assert tasks["t1"]["agent"] == "claude"


def test_task_still_running_matches_on_any_id_field():
    backend = FakeBackend(running_tasks=[{"id": "a"}, {"sessionId": "b"}, {"task_id": "c"}])
    assert server._task_still_running(backend, "a", None)
    assert server._task_still_running(backend, "b", None)
    assert server._task_still_running(backend, "c", None)
    assert not server._task_still_running(backend, "d", None)


def test_task_still_running_propagates_not_implemented():
    backend = FakeBackend(running_tasks=None)
    with pytest.raises(NotImplementedError):
        server._task_still_running(backend, "a", None)


class FakeSession:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_log_message(self, level, logger, data):
        self.sent.append({"level": level, "logger": logger, "data": data})


def test_watch_and_notify_sends_notification_once_task_finishes(monkeypatch):
    calls = {"n": 0}

    class ShortLivedBackend(FakeBackend):
        def list_tasks(self, include_completed=False, account=None):
            # "running" on the first poll, gone by the second.
            calls["n"] += 1
            return [{"id": "t1"}] if calls["n"] == 1 else []

    backend = ShortLivedBackend(status_result={"state": "completed"})
    monkeypatch.setattr(registry, "get_backend", lambda name: backend)

    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()
    try:
        session = FakeSession()
        server._watch_and_notify("t1", "claude", None, session, loop, poll_interval=0)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=5)
        loop.close()

    assert session.sent == [
        {
            "level": "info",
            "logger": "agent-runner",
            "data": {
                "event": "task_finished",
                "task_id": "t1",
                "agent": "claude",
                "status": {"state": "completed"},
            },
        }
    ]


def test_watch_and_notify_quietly_gives_up_when_backend_cannot_list_tasks(monkeypatch):
    backend = FakeBackend(running_tasks=None)
    monkeypatch.setattr(registry, "get_backend", lambda name: backend)

    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()
    try:
        session = FakeSession()
        server._watch_and_notify("t1", "claude", None, session, loop, poll_interval=0)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=5)
        loop.close()

    assert session.sent == []
