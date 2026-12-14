from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.jobs import automation


@pytest.fixture
def tick_mocks(monkeypatch):
    create_history = Mock(return_value=501)
    added_job_calls = []

    def record_added_jobs(run_id, job_ids, **kwargs):
        added_job_calls.append((run_id, list(job_ids), kwargs))

    add_jobs = Mock(side_effect=record_added_jobs)
    finish_enqueue = Mock()
    update_run = Mock()
    get_run = Mock(return_value={"counts": {"jobs_total": 0}, "enqueue_complete": False})

    from app.runs import coordination, history

    @contextmanager
    def noop_launch_guard():
        yield

    monkeypatch.setattr(coordination, "launch_guard", noop_launch_guard)
    monkeypatch.setattr(coordination, "active_operation", lambda: None)
    monkeypatch.setattr(history, "create_run", create_history)
    monkeypatch.setattr(history, "add_jobs", add_jobs)
    monkeypatch.setattr(history, "finish_enqueue", finish_enqueue)
    monkeypatch.setattr(history, "update_run", update_run)
    monkeypatch.setattr(history, "get_run", get_run)

    monkeypatch.setattr(automation, "get_settings", lambda: {
        "enabled": True, "interval_minutes": 60, "auto_dino": False,
        "auto_qwen": False, "last_tick": None,
    })
    monkeypatch.setattr(automation, "is_due", lambda _settings: True)
    return SimpleNamespace(
        create_history=create_history,
        add_jobs=add_jobs,
        finish_enqueue=finish_enqueue,
        update_run=update_run,
        get_run=get_run,
        added_job_calls=added_job_calls,
    )


def test_disabled_not_due_and_locked_attempts_do_not_create_history(tick_mocks, monkeypatch):
    mocks = tick_mocks
    monkeypatch.setattr(automation, "get_settings", lambda: {
        "enabled": False, "interval_minutes": 60, "auto_dino": False,
        "auto_qwen": False, "last_tick": None,
    })
    assert automation.run_tick() == {"skipped": "disabled"}

    monkeypatch.setattr(automation, "get_settings", lambda: {
        "enabled": True, "interval_minutes": 60, "auto_dino": False,
        "auto_qwen": False, "last_tick": None,
    })
    monkeypatch.setattr(automation, "is_due", lambda _settings: False)
    assert automation.run_tick() == {"skipped": "not_due"}

    monkeypatch.setattr(automation, "is_due", lambda _settings: True)
    monkeypatch.setattr(automation, "get_connection", lambda: _lock_connection(False))
    assert automation.run_tick() == {"skipped": "locked"}
    mocks.create_history.assert_not_called()


def _lock_connection(locked: bool):
    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, _query, _params=None):
            return None

        def fetchone(self):
            return (locked,)

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def cursor(self):
            return Cursor()

    return Connection()


def test_real_empty_tick_creates_and_finishes_one_scheduler_run(tick_mocks, monkeypatch):
    mocks = tick_mocks
    start_pipeline = Mock(return_value=777)
    monkeypatch.setattr(automation, "_start_pipeline_run", start_pipeline)
    monkeypatch.setattr(automation, "get_connection", lambda: _settings_update_connection(locked=True))

    result = automation.run_tick()

    assert result == {"pipeline_run_id": 777, "dino_batch_id": None, "qwen_jobs": 0}
    start_pipeline.assert_called_once_with()
    mocks.create_history.assert_called_once_with(
        kind="scheduler", mode="schedule", title="Тик планировщика",
        status="RUNNING", started=True,
    )
    mocks.finish_enqueue.assert_called_once_with(501, total=1)


def test_tick_starts_one_pipeline_run(tick_mocks, monkeypatch):
    """Тик имитирует «Обновление базы»: один прогон, а не пачка QWEN-заданий."""

    mocks = tick_mocks
    start_pipeline = Mock(return_value=888)
    monkeypatch.setattr(automation, "_start_pipeline_run", start_pipeline)
    monkeypatch.setattr(automation, "get_connection", lambda: _settings_update_connection())

    result = automation._run_tick_locked({"auto_qwen": False}, history_id=501)

    assert result == {"pipeline_run_id": 888, "dino_batch_id": None, "qwen_jobs": 0}
    start_pipeline.assert_called_once_with()
    assert mocks.added_job_calls == []
    mocks.finish_enqueue.assert_called_once_with(501, total=1)


def _settings_update_connection(*, locked: bool = True):
    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, *_args):
            return None

        def fetchone(self):
            return (locked,)

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def cursor(self):
            return Cursor()

    return Connection()


def test_pipeline_busy_tick_is_skipped(tick_mocks, monkeypatch):
    from app.supervisor.runs import PipelineBusy

    mocks = tick_mocks
    monkeypatch.setattr(
        automation, "_start_pipeline_run",
        Mock(side_effect=PipelineBusy("pipeline run already active")),
    )
    monkeypatch.setattr(automation, "get_connection", lambda: _settings_update_connection())

    result = automation._run_tick_locked({"auto_qwen": False}, history_id=501)

    assert result == {
        "pipeline_run_id": None, "dino_batch_id": None, "qwen_jobs": 0,
        "skipped": "pipeline_active",
    }
    mocks.finish_enqueue.assert_called_once_with(501, total=0)
    assert mocks.update_run.call_args.kwargs["counts_delta"] == {"skipped": 1}


def test_scheduler_pipeline_failure_finalizes_history_and_reraises(tick_mocks, monkeypatch):
    mocks = tick_mocks
    monkeypatch.setattr(automation, "get_settings", lambda: {
        "enabled": True, "interval_minutes": 60, "auto_dino": False,
        "auto_qwen": True, "last_tick": None,
    })
    mocks.get_run.return_value = {
        "counts": {"jobs_total": 1}, "enqueue_complete": False,
    }
    monkeypatch.setattr(automation, "get_connection", lambda: _settings_update_connection(locked=True))
    monkeypatch.setattr(
        automation, "_start_pipeline_run",
        Mock(side_effect=RuntimeError("pipeline unavailable")),
    )

    with pytest.raises(RuntimeError, match="pipeline unavailable"):
        automation.run_tick()

    assert mocks.added_job_calls == []
    mocks.update_run.assert_called_once()
    assert mocks.update_run.call_args.kwargs["status"] is None
    assert mocks.update_run.call_args.kwargs["finished"] is False
    assert mocks.update_run.call_args.kwargs["error_count_delta"] == 1
