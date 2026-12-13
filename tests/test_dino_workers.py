"""
DINO worker-count resolution (SCENE_DINO_WORKERS).

Pure logic only: no model loading, no PostgreSQL.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from app.core.config import settings
from app.dino import runner


def test_explicit_workers_win():
    assert runner.resolve_workers(3) == 3


def test_settings_workers_used(monkeypatch):
    from app import settings_store
    from app.dino import config as dino_config

    monkeypatch.setattr(settings_store, "get", lambda _key: None)
    monkeypatch.setenv("SCENE_DINO_WORKERS", "4")
    assert dino_config.resolve_workers_setting() == 4
    assert runner.resolve_workers() == 4


def test_zero_means_automatic_half_cpu(monkeypatch):
    from app import settings_store

    monkeypatch.setattr(settings_store, "get", lambda _key: None)
    monkeypatch.setenv("SCENE_DINO_WORKERS", "0")
    assert runner.resolve_workers() == runner.default_workers()


def test_default_workers_is_half_the_cores(monkeypatch):
    from app import settings_store
    from app.dino import config as dino_config

    monkeypatch.setattr(settings_store, "get", lambda _key: None)
    monkeypatch.delenv("SCENE_DINO_WORKERS", raising=False)

    assert dino_config.resolve_workers_setting() == dino_config.default_workers()
    assert dino_config.default_workers() == max(1, dino_config.cpu_count() // 2)


def test_set_workers_validates_range(monkeypatch):
    from app import settings_store
    from app.dino import config as dino_config

    saved = {}
    monkeypatch.setattr(
        settings_store, "set_value", lambda key, value: saved.update({key: value})
    )

    assert dino_config.set_workers(2) == 2
    assert saved == {dino_config.DINO_WORKERS_KEY: 2}

    with pytest.raises(ValueError):
        dino_config.set_workers(0)

    with pytest.raises(ValueError):
        dino_config.set_workers(dino_config.cpu_count() + 1)


def test_invalid_workers_rejected():
    with pytest.raises(ValueError):
        runner.resolve_workers(-1)


def test_default_workers_at_least_one():
    assert runner.default_workers() >= 1


def test_explicit_batch_wins():
    assert runner.resolve_batch(8) == 8


def test_settings_batch_used(monkeypatch):
    monkeypatch.setattr(runner, "settings", replace(settings, dino_batch=4))
    assert runner.resolve_batch() == 4


def test_invalid_batch_rejected():
    with pytest.raises(ValueError):
        runner.resolve_batch(0)
