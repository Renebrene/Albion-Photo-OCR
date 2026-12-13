"""
DINO device mode (schema/config): cpu | gpu | both.

Pure logic only: no CUDA, no model loading, no PostgreSQL.
"""

from __future__ import annotations

import pytest

from app.dino import config as dino_config
from app.dino import runner


def test_default_device_is_gpu(monkeypatch):
    # Дефолт с 12.12.2026 — GPU; без CUDA effective_device всё равно даст cpu.
    monkeypatch.setattr(dino_config, "_raw_device", lambda: None)

    assert dino_config.resolve_device() == "gpu"


def test_invalid_setting_falls_back_to_default(monkeypatch):
    monkeypatch.setattr(dino_config, "_raw_device", lambda: "tpu")

    assert dino_config.resolve_device() == "gpu"


def test_effective_device_without_cuda_is_cpu(monkeypatch):
    monkeypatch.setattr(dino_config, "_raw_device", lambda: "both")
    monkeypatch.setattr(dino_config, "cuda_available", lambda: False)

    assert dino_config.effective_device() == "cpu"


def test_effective_device_with_cuda(monkeypatch):
    monkeypatch.setattr(dino_config, "_raw_device", lambda: "both")
    monkeypatch.setattr(dino_config, "cuda_available", lambda: True)

    assert dino_config.effective_device() == "both"


def test_runner_resolve_device_degrades_without_cuda(monkeypatch):
    monkeypatch.setattr(dino_config, "cuda_available", lambda: False)

    assert runner.resolve_device("both") == "cpu"
    assert runner.resolve_device("gpu") == "cpu"
    assert runner.resolve_device("cpu") == "cpu"


def test_runner_resolve_device_keeps_gpu_with_cuda(monkeypatch):
    monkeypatch.setattr(dino_config, "cuda_available", lambda: True)

    assert runner.resolve_device("gpu") == "gpu"
    assert runner.resolve_device("both") == "both"


def test_runner_rejects_unknown_device():
    with pytest.raises(ValueError):
        runner.resolve_device("tpu")


def test_gpu_ratio_defaults_and_clamps(monkeypatch):
    monkeypatch.setattr(dino_config, "_raw_gpu_ratio", lambda: None)
    assert dino_config.resolve_gpu_ratio() == 0.5
    assert dino_config.resolve_gpu_ratio("0.75") == 0.75
    assert dino_config.resolve_gpu_ratio(1.5) == 1.0
    assert dino_config.resolve_gpu_ratio(-1) == 0.0
    assert dino_config.resolve_gpu_ratio("nope") == 0.5


def test_dual_device_gpu_ratio_75(monkeypatch):
    constructed = []

    class _R:
        def __init__(self, workers, device):
            constructed.append((workers, device))

    parts = {}

    def fake_exec(runner, items, batch_size, control=None):
        parts[runner] = len(items)
        return (len(items), 0)

    monkeypatch.setattr(runner, "DinoRunner", _R)
    monkeypatch.setattr(runner, "_execute_items", fake_exec)

    items = list(range(8))
    runner._execute_dual_device(
        items, workers=1, batch_size=1, gpu_ratio=0.75
    )
    total = sum(parts.values())
    assert total == 8
    # 75% GPU, 25% CPU
    assert sorted(parts.values()) == [2, 6]
