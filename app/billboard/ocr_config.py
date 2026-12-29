"""
Настройки этапа OCR номеров табличек (stage ``OCR_NUMBER``).

Этап не является обязательным: без него пайплайн работает как раньше
(Гибрид без номера, серии по времени/папке). Включение и режимы хранятся в
``public.app_settings`` — правятся из «Технического раздела» без перезапуска
и без redeploy. Все чтения ленивые: без БД берутся env-умолчания.

Режимы:

* ``off`` — этап выключен, пайплайн без номера работает.
* ``all`` — читаем номера всех billboard-регионов прогона.

Заводские значения этапа берутся из ``ocr_number_defaults.json`` (снимок
рабочих настроек): сейчас этап включён и работает в режиме ``all``. Значения
``enabled=False`` / ``off`` — только fallback, если файл недоступен.
* ``disputed`` — читаем номера только «спорных» кадров: у которых DINO/HYBRID
  уже сменил адрес или уверенность ниже порога (самые дешёвые проверки,
  дающие самый большой прирост).
* ``addresses`` — читаем номера только по выбранному пулу адресов
  (``ocr_number_address_ids``).
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

from app import settings_store

OCR_NUMBER_ENABLED_KEY = "ocr_number_enabled"
OCR_NUMBER_MODE_KEY = "ocr_number_mode"
OCR_NUMBER_BACKEND_KEY = "ocr_number_backend"
OCR_NUMBER_VARIANTS_KEY = "ocr_number_variants"
OCR_NUMBER_WORKERS_KEY = "ocr_number_workers"
OCR_NUMBER_GPU_RATIO_KEY = "ocr_number_gpu_ratio"
OCR_NUMBER_ENHANCE_KEY = "ocr_number_enhance"
OCR_NUMBER_GPU_KEY = "ocr_number_gpu"
OCR_NUMBER_DEVICE_KEY = "ocr_number_device"
OCR_NUMBER_ADDRESS_IDS_KEY = "ocr_number_address_ids"
OCR_NUMBER_RUN_AFTER_SORT_KEY = "ocr_number_run_after_sort"
OCR_NUMBER_NUMBERING_ONLY_ENABLED_KEY = "ocr_number_numbering_only_enabled"
OCR_NUMBER_NUMBERING_ONLY_ADDRESS_IDS_KEY = "ocr_number_numbering_only_address_ids"
OCR_NUMBER_SCAN_ONLY_NEW_KEY = "ocr_number_scan_only_new"
OCR_NUMBER_DEEP_SCAN_KEY = "ocr_number_deep_scan"
OCR_NUMBER_PROVIDER_KEY = "ocr_number_provider"
OCR_NUMBER_MODEL_KEY = "ocr_number_model"
OCR_NUMBER_BASE_URL_KEY = "ocr_number_base_url"
OCR_NUMBER_API_KEY_KEY = "ocr_number_api_key"

# Снимок рабочих настроек этапа (14.12.2026): именно эти значения считаются
# «заводскими». Кнопка «Вернуть настройки по умолчанию» записывает их обратно
# в app_settings; файл читается один раз и остаётся источником истины.
_DEFAULTS_FILE = Path(__file__).with_name("ocr_number_defaults.json")


@lru_cache(maxsize=1)
def _defaults() -> dict:
    try:
        with _DEFAULTS_FILE.open(encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


def _default(key: str, fallback: Any) -> Any:
    value = _defaults().get(key, fallback)
    return fallback if value is None else value


DEFAULT_ENABLED = bool(_default("enabled", False))
DEFAULT_MODE = str(_default("mode", "off"))
# Массово принятый прогон (аудит 07.12.2026, 42 923 фото): qwen3-vl:2b, GPU, strip.
DEFAULT_BACKEND = str(_default("backend", "qwen"))
DEFAULT_VARIANTS = list(_default("variants", ["strip"]))
# 0 — «половина ядер»: CPU-параллелизм подбирается под машину, а не
# фиксируется единицей. Один процесс на 2 ядра оставляет запас API/БД.
DEFAULT_WORKERS = int(_default("workers", 0))
DEFAULT_GPU_RATIO = float(_default("gpu_ratio", 0.5))
DEFAULT_ENHANCE = str(_default("enhance", "auto"))
VALID_ENHANCE = ("off", "auto", "always")
DEFAULT_DEVICE = str(_default("device", "gpu"))
DEFAULT_GPU = DEFAULT_DEVICE == "gpu"
DEFAULT_ADDRESS_IDS: list[int] = [
    int(item) for item in (_default("address_ids", []) or [])
    if str(item).strip().isdigit()
]
DEFAULT_RUN_AFTER_SORT = bool(_default("run_after_sort", True))
DEFAULT_NUMBERING_ONLY_ENABLED = bool(_default("numbering_only_enabled", False))
DEFAULT_NUMBERING_ONLY_ADDRESS_IDS: list[int] = [
    int(item)
    for item in (_default("numbering_only_address_ids", []) or [])
    if str(item).strip().isdigit()
]
DEFAULT_SCAN_ONLY_NEW = bool(_default("scan_only_new", False))
DEFAULT_DEEP_SCAN = bool(_default("deep_scan", True))
DEFAULT_PROVIDER = str(_default("provider", "ollama"))
DEFAULT_MODEL = str(_default("model", "qwen3-vl:2b-instruct"))
DEFAULT_BASE_URL = str(_default("base_url", ""))

VALID_MODES = ("off", "all", "disputed", "addresses")
VALID_BACKENDS = ("qwen", "paddle", "both")
VALID_DEVICES = ("cpu", "gpu")
VALID_PROVIDERS = ("ollama", "openai")


def default_workers() -> int:
    """CPU-процессы по умолчанию: половина логических ядер, минимум один."""

    return max(1, (os.cpu_count() or 1) // 2)


def _setting(key: str, default: Any) -> Any:
    """Значение из ``public.app_settings`` с env-умолчанием (без БД — env)."""

    try:
        value = settings_store.get(key)
    except Exception:  # noqa: BLE001 - без БД остаётся env-умолчание
        value = None

    if value is None:
        env_value = os.getenv(f"SCENE_{key.upper()}")
        if env_value is not None and str(env_value).strip() != "":
            value = env_value

    return default if value is None else value


def _raw_setting(key: str) -> Any:
    """Значение из БД/env без подстановки default (None — не задано)."""

    try:
        value = settings_store.get(key)
    except Exception:  # noqa: BLE001 - без БД остаётся env
        value = None

    if value is None:
        value = os.getenv(f"SCENE_{key.upper()}")

    if value is None or (isinstance(value, str) and not value.strip()):
        return None

    return value


def _to_bool(value: object, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _to_int(value: object, default: int, minimum: int = 1, maximum: int = 8) -> int:
    try:
        parsed = int(value if value is not None else default)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))


def _to_list(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    if isinstance(value, (str, int, float)):
        text = str(value).strip()
        if not text:
            return []
        return [part.strip() for part in text.split(",") if part.strip()]
    return []


def resolve_device() -> str:
    """
    Устройство OCR: ``cpu`` | ``gpu``.

    Нумерация табличек — чисто GPU-процесс: разделение CPU + GPU (``both``)
    исключено; устаревшее значение ``both`` нормализуется в ``gpu``.

    Совместимость: старый ключ ``ocr_number_gpu`` (bool) продолжает работать,
    пока устройство не задано явно. Без CUDA/драйвера выбор GPU не ломает
    запуск — бэкенды сами откатываются на CPU.
    """

    explicit = _raw_setting(OCR_NUMBER_DEVICE_KEY)

    if explicit is not None:
        value = str(explicit).strip().lower()
        if value == "both":
            return "gpu"
        return value if value in VALID_DEVICES else DEFAULT_DEVICE

    legacy_gpu = _raw_setting(OCR_NUMBER_GPU_KEY)

    if legacy_gpu is not None and _to_bool(legacy_gpu, DEFAULT_GPU):
        return "gpu"

    return DEFAULT_DEVICE


def resolve_workers(value: object = None) -> int:
    """Число CPU-процессов: 0/пусто — половина ядер, иначе clamp 1..ядра."""

    maximum = max(1, os.cpu_count() or 1)

    if value is None:
        value = _raw_setting(OCR_NUMBER_WORKERS_KEY)

    if value is None:
        return default_workers()

    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default_workers()

    if parsed <= 0:
        return default_workers()

    return max(1, min(maximum, parsed))


def resolve_enhance(value: object = None) -> str:
    """Подготовка кропа перед OCR: off | auto (только тёмные) | always."""

    if value is None:
        value = _raw_setting(OCR_NUMBER_ENHANCE_KEY)

    text = str(value or DEFAULT_ENHANCE).strip().lower()

    return text if text in VALID_ENHANCE else DEFAULT_ENHANCE


def set_enhance(value: object) -> str:
    text = str(value or "").strip().lower()

    if text not in VALID_ENHANCE:
        raise ValueError(f"enhance must be one of: {', '.join(VALID_ENHANCE)}")

    settings_store.set_value(OCR_NUMBER_ENHANCE_KEY, text)
    return text


def resolve_gpu_ratio(value: object = None) -> float:
    """Доля фото/пачек GPU в режиме `both`; 0.75 = 75% на GPU."""

    if value is None:
        value = _raw_setting(OCR_NUMBER_GPU_RATIO_KEY)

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
    settings_store.set_value(OCR_NUMBER_GPU_RATIO_KEY, ratio)
    return ratio


def resolve_settings() -> dict:
    """Текущие настройки этапа (значения из app_settings с env-умолчаниями)."""

    backend = str(_setting(OCR_NUMBER_BACKEND_KEY, DEFAULT_BACKEND) or DEFAULT_BACKEND)
    if backend not in VALID_BACKENDS:
        backend = DEFAULT_BACKEND

    variants = _to_list(_setting(OCR_NUMBER_VARIANTS_KEY, DEFAULT_VARIANTS))
    valid_variants = [variant for variant in ("strip", "edges", "cv") if variant in variants]

    device = resolve_device()

    return {
        "enabled": _to_bool(_setting(OCR_NUMBER_ENABLED_KEY, DEFAULT_ENABLED), DEFAULT_ENABLED),
        "mode": str(_setting(OCR_NUMBER_MODE_KEY, DEFAULT_MODE) or DEFAULT_MODE),
        "backend": backend,
        "variants": valid_variants or list(DEFAULT_VARIANTS),
        "workers": resolve_workers(),
        "gpu": device in {"gpu", "both"},
        "device": device,
        "gpu_ratio": resolve_gpu_ratio(),
        "enhance": resolve_enhance(),
        "address_ids": [
            int(item)
            for item in (
                _setting(OCR_NUMBER_ADDRESS_IDS_KEY, DEFAULT_ADDRESS_IDS) or []
            )
            if str(item).strip().isdigit()
        ],
        "numbering_only_enabled": _to_bool(
            _setting(
                OCR_NUMBER_NUMBERING_ONLY_ENABLED_KEY, DEFAULT_NUMBERING_ONLY_ENABLED
            ),
            DEFAULT_NUMBERING_ONLY_ENABLED,
        ),
        "numbering_only_address_ids": [
            int(item)
            for item in (
                _setting(
                    OCR_NUMBER_NUMBERING_ONLY_ADDRESS_IDS_KEY,
                    DEFAULT_NUMBERING_ONLY_ADDRESS_IDS,
                )
                or []
            )
            if str(item).strip().isdigit()
        ],
        "run_after_sort": _to_bool(
            _setting(OCR_NUMBER_RUN_AFTER_SORT_KEY, DEFAULT_RUN_AFTER_SORT),
            DEFAULT_RUN_AFTER_SORT,
        ),
        "scan_only_new": _to_bool(
            _setting(OCR_NUMBER_SCAN_ONLY_NEW_KEY, DEFAULT_SCAN_ONLY_NEW),
            DEFAULT_SCAN_ONLY_NEW,
        ),
        "deep_scan": _to_bool(
            _setting(OCR_NUMBER_DEEP_SCAN_KEY, DEFAULT_DEEP_SCAN),
            DEFAULT_DEEP_SCAN,
        ),
        "provider": resolve_ocr_provider(),
        "model": resolve_ocr_model(),
        "base_url": resolve_ocr_base_url(),
        "api_key_set": bool(resolve_ocr_api_key()),
        "api_key_hint": mask_api_key(resolve_ocr_api_key()),
        "providers": list(VALID_PROVIDERS),
        "default_enabled": DEFAULT_ENABLED,
        "default_mode": DEFAULT_MODE,
        "default_backend": DEFAULT_BACKEND,
        "default_variants": list(DEFAULT_VARIANTS),
        "default_device": DEFAULT_DEVICE,
        "default_gpu_ratio": DEFAULT_GPU_RATIO,
        "default_enhance": DEFAULT_ENHANCE,
        "enhance_modes": list(VALID_ENHANCE),
        "default_workers": default_workers(),
        "default_provider": DEFAULT_PROVIDER,
        "default_model": DEFAULT_MODEL,
        "default_base_url": DEFAULT_BASE_URL,
        "default_numbering_only_enabled": DEFAULT_NUMBERING_ONLY_ENABLED,
        "default_numbering_only_address_ids": list(DEFAULT_NUMBERING_ONLY_ADDRESS_IDS),
        "default_scan_only_new": DEFAULT_SCAN_ONLY_NEW,
        "default_deep_scan": DEFAULT_DEEP_SCAN,
        "modes": list(VALID_MODES),
        # Бэкенд больше не выбирается в UI: всегда основной (qwen).
        "backends": [DEFAULT_BACKEND],
        "devices": list(VALID_DEVICES),
    }


def reset_settings() -> dict:
    """Вернуть настройки этапа к запомненному снимку (ocr_number_defaults.json)."""

    settings_store.set_value(OCR_NUMBER_ENABLED_KEY, DEFAULT_ENABLED)
    settings_store.set_value(OCR_NUMBER_MODE_KEY, DEFAULT_MODE)
    settings_store.set_value(OCR_NUMBER_BACKEND_KEY, DEFAULT_BACKEND)
    settings_store.set_value(OCR_NUMBER_VARIANTS_KEY, list(DEFAULT_VARIANTS))
    settings_store.set_value(OCR_NUMBER_WORKERS_KEY, DEFAULT_WORKERS)
    settings_store.set_value(OCR_NUMBER_DEVICE_KEY, DEFAULT_DEVICE)
    settings_store.set_value(OCR_NUMBER_GPU_RATIO_KEY, DEFAULT_GPU_RATIO)
    settings_store.set_value(OCR_NUMBER_ENHANCE_KEY, DEFAULT_ENHANCE)
    settings_store.set_value(OCR_NUMBER_ADDRESS_IDS_KEY, list(DEFAULT_ADDRESS_IDS))
    settings_store.set_value(
        OCR_NUMBER_NUMBERING_ONLY_ENABLED_KEY, DEFAULT_NUMBERING_ONLY_ENABLED
    )
    settings_store.set_value(
        OCR_NUMBER_NUMBERING_ONLY_ADDRESS_IDS_KEY,
        list(DEFAULT_NUMBERING_ONLY_ADDRESS_IDS),
    )
    settings_store.set_value(OCR_NUMBER_RUN_AFTER_SORT_KEY, DEFAULT_RUN_AFTER_SORT)
    settings_store.set_value(OCR_NUMBER_SCAN_ONLY_NEW_KEY, DEFAULT_SCAN_ONLY_NEW)
    settings_store.set_value(OCR_NUMBER_DEEP_SCAN_KEY, DEFAULT_DEEP_SCAN)
    settings_store.set_value(OCR_NUMBER_PROVIDER_KEY, DEFAULT_PROVIDER)
    settings_store.set_value(OCR_NUMBER_MODEL_KEY, DEFAULT_MODEL)
    settings_store.set_value(OCR_NUMBER_BASE_URL_KEY, DEFAULT_BASE_URL)
    settings_store.set_value(OCR_NUMBER_API_KEY_KEY, "")
    return resolve_settings()


def set_enabled(enabled: object) -> bool:
    """Включить/выключить stage (после выключения прогон продолжается без номера)."""

    value = _to_bool(enabled, DEFAULT_ENABLED)
    settings_store.set_value(OCR_NUMBER_ENABLED_KEY, value)
    return value


def set_mode(mode: object) -> str:
    value = str(mode or DEFAULT_MODE)
    if value not in VALID_MODES:
        raise ValueError(f"mode must be one of: {', '.join(VALID_MODES)}")
    settings_store.set_value(OCR_NUMBER_MODE_KEY, value)
    return value


def set_backend(backend: object) -> str:
    value = str(backend or DEFAULT_BACKEND)
    if value not in VALID_BACKENDS:
        raise ValueError(f"backend must be one of: {', '.join(VALID_BACKENDS)}")
    settings_store.set_value(OCR_NUMBER_BACKEND_KEY, value)
    return value


def set_variants(variants: object) -> list[str]:
    values = _to_list(variants)
    selected = [variant for variant in ("strip", "edges", "cv") if variant in values]
    if not selected:
        raise ValueError("variants must include at least one of: strip, edges, cv")
    settings_store.set_value(OCR_NUMBER_VARIANTS_KEY, selected)
    return selected


def set_workers(workers: object) -> int:
    value = resolve_workers(workers)
    settings_store.set_value(OCR_NUMBER_WORKERS_KEY, value)
    return value


def set_gpu(gpu: object) -> bool:
    """Совместимость: старый переключатель GPU теперь задаёт устройство."""

    value = "gpu" if _to_bool(gpu, DEFAULT_GPU) else "cpu"
    return set_device(value) != "cpu"


def set_device(device: object) -> str:
    value = str(device or DEFAULT_DEVICE).strip().lower()
    # Чисто GPU-процесс: CPU+GPU-разделение (both) исключено.
    if value == "both":
        value = "gpu"
    if value not in VALID_DEVICES:
        raise ValueError(f"device must be one of: {', '.join(VALID_DEVICES)}")
    settings_store.set_value(OCR_NUMBER_DEVICE_KEY, value)
    return value


def set_numbering_only_enabled(enabled: object) -> bool:
    value = _to_bool(enabled, DEFAULT_NUMBERING_ONLY_ENABLED)
    settings_store.set_value(OCR_NUMBER_NUMBERING_ONLY_ENABLED_KEY, value)
    return value


def set_numbering_only_address_ids(address_ids: object) -> list[int]:
    values = _address_id_list(address_ids)
    settings_store.set_value(OCR_NUMBER_NUMBERING_ONLY_ADDRESS_IDS_KEY, values)
    return values


def _address_id_list(address_ids: object) -> list[int]:
    if address_ids is None:
        return []
    if isinstance(address_ids, list):
        return [int(item) for item in address_ids if str(item).strip().isdigit()]
    text = str(address_ids).strip()
    return [int(part) for part in text.split(",") if part.strip().isdigit()]


def set_address_ids(address_ids: object) -> list[int]:
    values = _address_id_list(address_ids)
    settings_store.set_value(OCR_NUMBER_ADDRESS_IDS_KEY, values)
    return values


def set_run_after_sort(enabled: object) -> bool:
    value = _to_bool(enabled, DEFAULT_RUN_AFTER_SORT)
    settings_store.set_value(OCR_NUMBER_RUN_AFTER_SORT_KEY, value)
    return value


def set_ocr_provider(provider: object) -> str:
    value = str(provider or DEFAULT_PROVIDER).strip().lower()
    if value not in VALID_PROVIDERS:
        raise ValueError(f"provider must be one of: {', '.join(VALID_PROVIDERS)}")
    settings_store.set_value(OCR_NUMBER_PROVIDER_KEY, value)
    return value


def resolve_ocr_provider() -> str:
    value = str(_setting(OCR_NUMBER_PROVIDER_KEY, DEFAULT_PROVIDER) or DEFAULT_PROVIDER)
    value = value.strip().lower()
    return value if value in VALID_PROVIDERS else DEFAULT_PROVIDER


def set_ocr_model(model: object) -> str:
    value = str(model or "").strip()
    settings_store.set_value(OCR_NUMBER_MODEL_KEY, value)
    return value


def resolve_ocr_model() -> str:
    value = str(_setting(OCR_NUMBER_MODEL_KEY, DEFAULT_MODEL) or "").strip()
    if value:
        return value
    # Порядок как в `_backend_list`, если явная модель не задана.
    import os as _os

    return str(
        _os.getenv("OCR_NUMBER_QWEN_MODEL")
        or _os.getenv("SCENE_QWEN_MODEL")
        or "qwen3-vl:4b-instruct"
    )


def set_ocr_base_url(base_url: object) -> str:
    value = str(base_url or "").strip().rstrip("/")
    settings_store.set_value(OCR_NUMBER_BASE_URL_KEY, value)
    return value


def resolve_ocr_base_url() -> str:
    """Base URL облачного OCR; пусто — берём Base URL из настроек QWEN."""

    value = str(_raw_setting(OCR_NUMBER_BASE_URL_KEY) or "").strip().rstrip("/")
    if value:
        return value
    try:
        from app.qwen import processor as app_qwen

        return str(app_qwen.resolve_settings().get("base_url") or "").rstrip("/")
    except Exception:  # noqa: BLE001 - облачный OCR необязателен
        return ""


def set_ocr_api_key(api_key: object) -> str:
    """Пустая строка очищает ключ; None в API означает «не менять»."""

    value = str(api_key or "")
    settings_store.set_value(OCR_NUMBER_API_KEY_KEY, value)
    return value


def resolve_ocr_api_key() -> str:
    """API-ключ облачного OCR; пусто — берём ключ из настроек QWEN."""

    value = str(_raw_setting(OCR_NUMBER_API_KEY_KEY) or "")
    if value:
        return value
    try:
        from app.qwen import processor as app_qwen

        return str(app_qwen.resolve_settings().get("api_key") or "")
    except Exception:  # noqa: BLE001 - облачный OCR необязателен
        return ""


def mask_api_key(api_key: str) -> str | None:
    if not api_key:
        return None
    if len(api_key) <= 8:
        return "…" + api_key[-2:]
    return "…" + api_key[-4:]


def set_scan_only_new(enabled: object) -> bool:
    value = _to_bool(enabled, DEFAULT_SCAN_ONLY_NEW)
    settings_store.set_value(OCR_NUMBER_SCAN_ONLY_NEW_KEY, value)
    return value


def resolve_scan_only_new() -> bool:
    """Сканировать только фото без результата OCR (новые для стадии)."""

    return _to_bool(
        _setting(OCR_NUMBER_SCAN_ONLY_NEW_KEY, DEFAULT_SCAN_ONLY_NEW),
        DEFAULT_SCAN_ONLY_NEW,
    )


def set_deep_scan(enabled: object) -> bool:
    value = _to_bool(enabled, DEFAULT_DEEP_SCAN)
    settings_store.set_value(OCR_NUMBER_DEEP_SCAN_KEY, value)
    return value


def resolve_deep_scan(value: object = None) -> bool:
    """Второй проход OCR по всему кадру для фото без номера."""

    if value is None:
        value = _raw_setting(OCR_NUMBER_DEEP_SCAN_KEY)
    return _to_bool(value, DEFAULT_DEEP_SCAN)


def resolve_backend_config(
    backend: str, *, gpu: bool, workers: int = 1, model: str | None = None
) -> dict:
    """Подготовка конфигурации бэкендов OCR (GPU/параллелизм/модель).

    `model` приходит из задания очереди: прогон может выбрать 2B/4B/8B,
    не меняя env воркера.
    """

    ollama_url = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434")
    ollama_model = str(model or "").strip() or os.getenv(
        "OCR_NUMBER_QWEN_MODEL",
        os.getenv("SCENE_QWEN_MODEL", "qwen3-vl:4b-instruct"),
    )

    if gpu:
        # Ollama выбирает устройство сама (GPU при наличии); здесь фиксируем
        # разрешённый объём параллельных запросов для процесса OCR воркера.
        os.environ["OLLAMA_NUM_PARALLEL"] = str(max(1, int(workers or 1)))

    return {
        "qwen": {
            "model": str(ollama_model),
            "url": str(ollama_url),
            "gpu": bool(gpu),
        },
        "paddle": {
            "use_gpu": bool(gpu),
        },
        "backend": backend,
    }
