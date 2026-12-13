"""
Настройки устройства DINO-сортировки.

DINO исторически считался только на CPU. Теперь устройство выбирается в
«Техническом разделе»: ``gpu`` (по умолчанию с 12.12.2026), ``cpu`` или ``both``
— прогон делит пачки между CPU- и GPU-раннером. Без рабочей CUDA выбор
``gpu``/``both`` не ломает сортировку: раннер проверяет доступность и
откатывается на CPU (``effective_device``).

Значение хранится в ``public.app_settings`` с env-умолчанием
``SCENE_DINO_DEVICE``. Чтение ленивое: без БД берётся env/умолчание.
"""

from __future__ import annotations

import os
from typing import Any

from app import settings_store

DINO_DEVICE_KEY = "dino_device"
DINO_GPU_RATIO_KEY = "dino_gpu_ratio"
DEFAULT_DEVICE = "gpu"
DEFAULT_GPU_RATIO = 0.5
VALID_DEVICES = ("cpu", "gpu", "both")


def cuda_available() -> bool:
    """Есть ли рабочая CUDA у текущего процесса (без падения при её нет)."""

    try:
        import torch

        return bool(torch.cuda.is_available())
    except Exception:  # noqa: BLE001 - отсутствие torch/CUDA не ошибка
        return False


def _raw_device() -> Any:
    try:
        value = settings_store.get(DINO_DEVICE_KEY)
    except Exception:  # noqa: BLE001 - без БД остаётся env
        value = None

    if value is None:
        value = os.getenv("SCENE_DINO_DEVICE")

    if value is None or (isinstance(value, str) and not value.strip()):
        return None

    return value


def resolve_device() -> str:
    """Текущее устройство: cpu | gpu | both (неизвестное → cpu)."""

    value = str(_raw_device() or DEFAULT_DEVICE).strip().lower()

    return value if value in VALID_DEVICES else DEFAULT_DEVICE


def effective_device() -> str:
    """Устройство с учётом доступности CUDA: gpu/both без CUDA → cpu."""

    device = resolve_device()

    if device in {"gpu", "both"} and not cuda_available():
        return "cpu"

    return device


def _raw_gpu_ratio() -> object:
    try:
        value = settings_store.get(DINO_GPU_RATIO_KEY)
    except Exception:  # noqa: BLE001 - без БД остаётся env
        value = None

    if value is None:
        value = os.getenv("SCENE_DINO_GPU_RATIO")

    if value is None or (isinstance(value, str) and not value.strip()):
        return None

    return value


def resolve_gpu_ratio(value: object = None) -> float:
    """Доля фото GPU в режиме both; 0.75 — GPU получает три четверти."""

    if value is None:
        value = _raw_gpu_ratio()

    if value is None:
        return DEFAULT_GPU_RATIO

    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return DEFAULT_GPU_RATIO

    if parsed != parsed or parsed in (float("inf"), float("-inf")):
        return DEFAULT_GPU_RATIO

    return max(0.0, min(1.0, parsed))


def set_gpu_ratio(value: object) -> float:
    ratio = resolve_gpu_ratio(value)
    settings_store.set_value(DINO_GPU_RATIO_KEY, ratio)
    return ratio


def set_device(device: object) -> str:
    """Сохранить устройство DINO; неизвестное значение — ошибка 422."""

    value = str(device or DEFAULT_DEVICE).strip().lower()

    if value not in VALID_DEVICES:
        raise ValueError(f"device must be one of: {', '.join(VALID_DEVICES)}")

    settings_store.set_value(DINO_DEVICE_KEY, value)

    return value


def public_settings() -> dict:
    """Настройки для вкладки «Сортировка» (с подсказкой про CUDA)."""

    return {
        "device": resolve_device(),
        "effective_device": effective_device(),
        "devices": list(VALID_DEVICES),
        "default_device": DEFAULT_DEVICE,
        "gpu_ratio": resolve_gpu_ratio(),
        "default_gpu_ratio": DEFAULT_GPU_RATIO,
        "cuda_available": cuda_available(),
    }
