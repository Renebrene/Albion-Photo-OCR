"""DB-free tests for the optional OCR_NUMBER stage wiring."""

from __future__ import annotations

from types import SimpleNamespace

from app.billboard import database as billboard_db, ocr, ocr_config

try:
    from PIL import Image
except Exception:  # pragma: no cover
    Image = None  # type: ignore[assignment]


def _settings(**overrides) -> dict:
    settings = {
        "enabled": ocr_config.DEFAULT_ENABLED,
        "mode": ocr_config.DEFAULT_MODE,
        "backend": ocr_config.DEFAULT_BACKEND,
        "variants": list(ocr_config.DEFAULT_VARIANTS),
        "workers": ocr_config.DEFAULT_WORKERS,
        "gpu": ocr_config.DEFAULT_GPU,
        "address_ids": list(ocr_config.DEFAULT_ADDRESS_IDS),
        "run_after_sort": ocr_config.DEFAULT_RUN_AFTER_SORT,
        "default_backend": ocr_config.DEFAULT_BACKEND,
        "default_variants": list(ocr_config.DEFAULT_VARIANTS),
        "modes": list(ocr_config.VALID_MODES),
        "backends": list(ocr_config.VALID_BACKENDS),
    }
    settings.update(overrides)
    return settings


def test_ocr_run_is_noop_when_disabled(monkeypatch):
    monkeypatch.setattr(ocr_config, "resolve_settings", lambda: _settings(enabled=False))

    result = ocr.run({"photo_ids": ["PH_0123456789abcdef0123456789abcdef"], "mode": "all"})

    assert result["enabled"] is False
    assert result["processed"] == 0
    assert result["numbers_found"] == 0
    assert result["statuses"] == {}


def test_ocr_run_rejects_unknown_backend(monkeypatch):
    monkeypatch.setattr(ocr_config, "resolve_settings", lambda: _settings(enabled=True, backend="bogus"))

    assert ocr._backend_list("bogus", gpu=False, workers=1) == []


def test_select_photo_ids_off_returns_empty():
    assert ocr.select_photo_ids(mode="off") == []


def test_select_photo_ids_addresses_without_pool_returns_empty():
    assert ocr.select_photo_ids(mode="addresses") == []
    assert ocr.select_photo_ids(mode="addresses", address_ids=[]) == []


def test_select_photo_ids_window_uses_registration_time(monkeypatch):
    """Окно OCR — по p.created_at, а не по дате съёмки.

    Фото без EXIF (taken_at IS NULL) раньше молча выпадали: COALESCE(...)
    давал NULL, и сравнение с датой съёмки было ложным. Тест фиксирует, что
    окно инкрементального прогона строится по дате регистрации, как у
    остальных стадий, и берёт полные метки времени, а не только дату.
    """

    recorded = []

    class _Cursor:
        def execute(self, sql, params=None):
            recorded.append((" ".join(str(sql).split()), params))

        def fetchall(self):
            return []

    class _CursorCM:
        def __enter__(self):
            return _Cursor()

        def __exit__(self, *args):
            return False

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cursor(self):
            return _CursorCM()

    import app.ingest.database as db

    monkeypatch.setattr(db, "get_connection", lambda: _Conn())

    run = {
        "manifest": {
            "photo_since": "2026-12-12 23:21:14.456564+03:00",
            "photo_cutoff": "2026-12-13 17:36:52.719720",
        }
    }

    assert ocr.select_photo_ids(mode="all", run=run) == []

    sql, params = recorded[-1]
    assert "p.created_at > %s::timestamp" in sql
    assert "p.created_at <= %s::timestamp" in sql
    assert "photo_taken_at" not in sql
    assert params == [
        "2026-12-12 23:21:14.456564+03:00",
        "2026-12-13 17:36:52.719720",
    ]


def test_defaults_snapshot_and_reset_restore_working_settings(monkeypatch):
    """Снимок текущих настроек — заводские значения для кнопки «Вернуть»."""

    store: dict = {}

    monkeypatch.setattr(
        ocr_config.settings_store, "get", lambda key, default=None: store.get(key, default)
    )
    monkeypatch.setattr(
        ocr_config.settings_store, "set_value", lambda key, value: store.__setitem__(key, value)
    )

    # Испорченные значения: reset обязан вернуть снимок.
    store["ocr_number_enabled"] = False
    store["ocr_number_mode"] = "off"
    store["ocr_number_backend"] = "paddle"
    store["ocr_number_numbering_only_address_ids"] = [1]

    restored = ocr_config.reset_settings()

    assert restored["enabled"] == ocr_config.DEFAULT_ENABLED
    assert restored["mode"] == ocr_config.DEFAULT_MODE
    assert restored["backend"] == ocr_config.DEFAULT_BACKEND == "qwen"
    assert restored["numbering_only_address_ids"] == list(
        ocr_config.DEFAULT_NUMBERING_ONLY_ADDRESS_IDS
    )
    assert store["ocr_number_backend"] == "qwen"


def test_optional_cloud_credentials_stored_for_ocr(monkeypatch):
    store: dict = {}

    monkeypatch.setattr(
        ocr_config.settings_store, "get", lambda key, default=None: store.get(key, default)
    )
    monkeypatch.setattr(
        ocr_config.settings_store, "set_value", lambda key, value: store.__setitem__(key, value)
    )

    ocr_config.set_ocr_base_url("https://ocr.example/v1/")
    ocr_config.set_ocr_api_key("secret-token")

    assert ocr_config.resolve_ocr_base_url() == "https://ocr.example/v1"
    assert ocr_config.resolve_ocr_api_key() == "secret-token"
    assert ocr_config.resolve_settings()["api_key_hint"] == "…oken"

    # Пустая строка очищает ключ: дальше используется значение QWEN.
    ocr_config.set_ocr_api_key("")
    assert store["ocr_number_api_key"] == ""


def test_read_plate_skips_edges_when_strip_found_number(monkeypatch):
    """edges/cv — только догонка: при номере из strip второй вариант не зовём."""

    from PIL import Image

    calls = []

    def fake_strip(zone_image, base, **kwargs):
        calls.append("strip")
        return [{"variant": "strip", "number": "22", "confidence": 0.9}]

    def fake_edges(zone_image, base, **kwargs):
        calls.append("edges")
        return [{"variant": "edges", "number": "22", "confidence": 0.8}]

    monkeypatch.setattr(ocr, "_variant_strip", fake_strip)
    monkeypatch.setattr(ocr, "_variant_edges", fake_edges)

    image = Image.new("RGB", (400, 120), (255, 255, 255))
    results = ocr.read_plate(
        image,
        {"photo_id": "PH", "region_id": 1, "bbox_x": 0, "bbox_y": 0, "bbox_w": 10, "bbox_h": 10},
        variants=["strip", "edges"],
        backends=[],
    )

    assert [row["variant"] for row in results] == ["strip"]
    assert calls == ["strip"]


def test_read_plate_falls_back_to_edges_when_strip_found_nothing(monkeypatch):
    from PIL import Image

    calls = []

    def fake_strip(zone_image, base, **kwargs):
        calls.append("strip")
        return [{"variant": "strip", "number": None, "confidence": 0.0}]

    def fake_edges(zone_image, base, **kwargs):
        calls.append("edges")
        return [{"variant": "edges", "number": "22", "confidence": 0.8}]

    monkeypatch.setattr(ocr, "_variant_strip", fake_strip)
    monkeypatch.setattr(ocr, "_variant_edges", fake_edges)

    image = Image.new("RGB", (400, 120), (255, 255, 255))
    results = ocr.read_plate(
        image,
        {"photo_id": "PH", "region_id": 1, "bbox_x": 0, "bbox_y": 0, "bbox_w": 10, "bbox_h": 10},
        variants=["strip", "edges"],
        backends=[],
    )

    assert calls == ["strip", "edges"]
    assert [row["variant"] for row in results] == ["strip", "edges"]


def test_read_region_result_marks_disagreement_for_manual_review():
    rows = [
        {
            "text": "Разр. № 2683 М",
            "score": 1.0,
            "bbox": None,
            "number": "2683",
            "suffix": "М",
            "raw_text": "Разр. № 2683 М",
            "confidence": 1.0,
            "variant": "strip",
            "backend": "qwen",
        },
        {
            "text": "Разр. № 2684 М",
            "score": 0.9,
            "bbox": None,
            "number": "2684",
            "suffix": "М",
            "raw_text": "Разр. № 2684 М",
            "confidence": 0.9,
            "variant": "edges",
            "backend": "paddle",
        },
    ]

    outcome = ocr.read_region_result(rows)

    assert outcome["status"] == "REVIEW"
    assert outcome["numbers"] == ["2683", "2684"]


def test_read_region_result_accepts_agreement():
    rows = [
        {
            "text": "Разр. № 2683 М",
            "score": 1.0,
            "bbox": None,
            "number": "2683",
            "suffix": "М",
            "raw_text": "Разр. № 2683 М",
            "confidence": 1.0,
            "variant": "strip",
            "backend": "qwen",
        },
        {
            "text": "Разр. № 2683 М",
            "score": 1.0,
            "bbox": None,
            "number": "2683",
            "suffix": "М",
            "raw_text": "Разр. № 2683 М",
            "confidence": 1.0,
            "variant": "edges",
            "backend": "qwen",
        },
    ]

    outcome = ocr.read_region_result(rows)

    assert outcome["status"] == "DONE"
    assert outcome["number"] == "2683"
    assert outcome["suffix"] == "М"


def test_read_region_result_marks_backend_error():
    rows = [
        {
            "text": "ERROR: timed out",
            "score": 0.0,
            "bbox": None,
            "number": None,
            "suffix": None,
            "raw_text": "",
            "confidence": 0.0,
            "variant": "strip",
            "backend": "qwen",
        },
    ]

    assert ocr.read_region_result(rows)["status"] == "FAILED"


def test_workers_default_to_half_cores(monkeypatch):
    monkeypatch.setattr(ocr_config.os, "cpu_count", lambda: 12)

    assert ocr_config.resolve_workers(0) == 6
    assert ocr_config.resolve_workers(None) == 6


def test_device_falls_back_to_legacy_gpu_setting(monkeypatch):
    values = {"ocr_number_gpu": True}

    monkeypatch.setattr(ocr_config, "_raw_setting", lambda key: values.get(key))

    assert ocr_config.resolve_device() == "gpu"


def test_explicit_device_wins_over_legacy_gpu(monkeypatch):
    values = {"ocr_number_device": "both", "ocr_number_gpu": False}

    monkeypatch.setattr(ocr_config, "_raw_setting", lambda key: values.get(key))

    # Чисто GPU-процесс: устаревшее `both` (CPU+GPU) нормализуется в `gpu`.
    assert ocr_config.resolve_device() == "gpu"


def test_chunk_device_alternates_cpu_and_gpu():
    assert ocr.chunk_device("both", 0) == {"device": "gpu", "gpu": True}
    assert ocr.chunk_device("both", 1) == {"device": "cpu", "gpu": False}
    assert ocr.chunk_device("cpu", 0) == {"device": "cpu", "gpu": False}
    assert ocr.chunk_device("gpu", 0) == {"device": "gpu", "gpu": True}


def test_chunk_device_gpu_ratio_75_with_total():
    # total=4, ratio=0.75 -> 3 GPU + 1 CPU
    assert ocr.chunk_device("both", 0, gpu_ratio=0.75, total=4)["device"] == "gpu"
    assert ocr.chunk_device("both", 1, gpu_ratio=0.75, total=4)["device"] == "gpu"
    assert ocr.chunk_device("both", 2, gpu_ratio=0.75, total=4)["device"] == "gpu"
    assert ocr.chunk_device("both", 3, gpu_ratio=0.75, total=4)["device"] == "cpu"



def test_merge_numbering_pool_adds_selected_address_photos(monkeypatch):
    calls = []

    def fake_select(*, mode, run=None, address_ids=None):
        calls.append((mode, address_ids))
        return ["PH_B"]

    monkeypatch.setattr(ocr, "select_photo_ids", fake_select)

    assert ocr.merge_numbering_pool(
        ["PH_A"], numbering_ids=[7, 8]
    ) == ["PH_A", "PH_B"]
    assert calls == [("addresses", [7, 8])]


def test_merge_numbering_pool_is_noop_without_ids():
    assert ocr.merge_numbering_pool(["PH_A"], numbering_ids=[]) == ["PH_A"]


def test_run_device_both_normalizes_to_pure_gpu(monkeypatch):
    """CPU+GPU-разделение исключено: `both` → чисто GPU (device=gpu)."""

    monkeypatch.setattr(
        ocr_config,
        "resolve_settings",
        lambda: _settings(enabled=True, mode="all"),
    )

    calls = {"gpu": [], "cpu": []}

    def fake_single(photo_id, **kwargs):
        calls["gpu"].append(photo_id)
        return {"photo_id": photo_id, "status": "DONE", "regions": []}

    def fake_pool(photo_id, **kwargs):
        calls["cpu"].append(photo_id)
        return {"photo_id": photo_id, "status": "DONE", "regions": []}

    monkeypatch.setattr(ocr, "_process_photo_single", fake_single)
    monkeypatch.setattr(ocr, "_process_photo_pool", fake_pool)

    captured = {}

    def fake_backends(backend, *, gpu, workers, model=None, provider=None):
        captured["gpu"] = gpu
        return ["gpu-backend"]

    monkeypatch.setattr(ocr, "_backend_list", fake_backends)

    photo_ids = [f"PH_{index:02d}" for index in range(8)]
    result = ocr.run(
        {
            "photo_ids": photo_ids,
            "mode": "all",
            "device": "both",
            "gpu_ratio": 0.75,
            "workers": 2,
            "backend": "qwen",
            "variants": ["strip"],
        }
    )

    assert len(calls["gpu"]) == 8  # все фото — по GPU-потоку
    assert calls["cpu"] == []  # CPU-пул не запускается
    assert set(calls["gpu"]) == set(photo_ids)
    assert captured["gpu"] is True
    assert result["processed"] == 8


def test_run_device_both_ratio_is_ignored_always_gpu(monkeypatch):
    """Доля GPU при `both` не нужна: всё идёт через GPU."""

    monkeypatch.setattr(
        ocr_config,
        "resolve_settings",
        lambda: _settings(enabled=True, mode="all"),
    )

    calls = []
    monkeypatch.setattr(ocr, "_backend_list", lambda backend, *, gpu, workers, model=None, provider=None: [gpu])
    monkeypatch.setattr(
        ocr,
        "_process_photo_single",
        lambda photo_id, **kwargs: (
            calls.append((photo_id, kwargs["backends"][0]))
            or {"photo_id": photo_id, "status": "DONE", "regions": []}
        ),
    )

    for ratio in (0.0, 1.0, 0.75):
        calls.clear()
        ocr.run(
            {
                "photo_ids": ["PH_A", "PH_B"],
                "mode": "all",
                "device": "both",
                "gpu_ratio": ratio,
                "workers": 1,
                "backend": "qwen",
                "variants": ["strip"],
            }
        )
        assert [gpu for _, gpu in calls] == [True, True]


def test_payload_model_wins_over_env(monkeypatch):
    monkeypatch.setenv("OCR_NUMBER_QWEN_MODEL", "env-model")

    config = ocr_config.resolve_backend_config(
        "qwen", gpu=False, workers=1, model="qwen3-vl:2b-instruct"
    )

    assert config["qwen"]["model"] == "qwen3-vl:2b-instruct"


def test_model_env_is_the_fallback(monkeypatch):
    monkeypatch.setenv("OCR_NUMBER_QWEN_MODEL", "env-model")

    config = ocr_config.resolve_backend_config("qwen", gpu=False, workers=1)

    assert config["qwen"]["model"] == "env-model"


def _image(level: int):
    from PIL import Image

    return Image.new("RGB", (48, 16), (level, level, max(0, level - 10)))


def test_enhance_off_returns_the_original():
    image = _image(20)
    assert ocr.enhance_zone(image, "off") is image


def test_enhance_auto_skips_bright_crops():
    image = _image(180)
    assert ocr.enhance_zone(image, "auto") is image


def test_enhance_auto_brightens_dark_crops():
    from PIL import Image
    from PIL import ImageStat

    # Тёмный градиент: как недоэкспонированная табличка с деталями.
    dark = Image.new("RGB", (64, 16))
    for y in range(16):
        for x in range(64):
            value = 5 + x + y
            dark.putpixel((x, y), (value, value, value))

    enhanced = ocr.enhance_zone(dark, "auto")

    assert enhanced.size == dark.size
    assert ImageStat.Stat(enhanced).mean[0] > ImageStat.Stat(dark).mean[0] + 10


def test_enhance_always_processes_bright_crops():
    from PIL import ImageStat

    bright = _image(180)
    enhanced = ocr.enhance_zone(bright, "always")

    assert enhanced is not bright
    assert enhanced.size == bright.size


def test_enhance_setting_is_validated(monkeypatch):
    assert ocr_config.resolve_enhance("always") == "always"
    assert ocr_config.resolve_enhance("off") == "off"
    assert ocr_config.resolve_enhance("bogus") == "auto"


def test_ocr_args_expose_dump_crops_for_the_cv_variant():
    # Стенд обращается к args.dump_crops при найденном кандидате cv;
    # этапу кропы не нужны, но атрибут должен существовать.
    args = ocr._ocr_args(2400, 0.42, 5)

    assert args.dump_crops is False


def test_select_photos_without_region_uses_window_and_no_region(monkeypatch):
    recorded = []

    class _Cursor:
        def execute(self, sql, params=None):
            recorded.append((" ".join(str(sql).split()), params))

        def fetchall(self):
            return [("PH_c",)]

    class _CursorCM:
        def __enter__(self):
            return _Cursor()

        def __exit__(self, *args):
            return False

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cursor(self):
            return _CursorCM()

    import app.ingest.database as db

    monkeypatch.setattr(db, "get_connection", lambda: _Conn())

    run = {
        "manifest": {
            "photo_since": "2026-12-12 23:21:14+03:00",
            "photo_cutoff": "2026-12-13 17:36:52",
        }
    }

    assert ocr.select_photos_without_region(run) == ["PH_c"]

    assert "READ ONLY" in recorded[0][0]
    sql, params = recorded[1]
    assert "NOT EXISTS" in sql
    assert "kind = 'billboard'" in sql
    assert "p.created_at > %s::timestamp" in sql
    assert "p.created_at <= %s::timestamp" in sql
    assert params == ["2026-12-12 23:21:14+03:00", "2026-12-13 17:36:52"]


def test_select_new_photos_uses_text_ids_and_filters_read(monkeypatch):
    recorded = []

    class _Cursor:
        def execute(self, sql, params=None):
            recorded.append((" ".join(str(sql).split()), params))

        def fetchall(self):
            return [("PH_1",)]

    class _CursorCM:
        def __enter__(self):
            return _Cursor()

        def __exit__(self, *args):
            return False

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cursor(self):
            return _CursorCM()

    import app.ingest.database as db

    monkeypatch.setattr(db, "get_connection", lambda: _Conn())

    out = ocr.select_new_photos(["PH_1", "PH_2"])

    assert out == ["PH_1"]
    sql, params = recorded[0]
    assert "ANY(%s::text[])" in sql
    assert "ANY(%s::uuid[])" not in sql
    assert "plate_status = 'DONE'" in sql
    assert "plate_number IS NOT NULL" in sql
    # Шумовой незарегистрированный DONE-номер не исключает фото из перечитывания.
    assert "JOIN public.address_directory AS ad" in sql
    assert "ad.active" in sql
    assert "btrim(ad.number) = btrim(pr.plate_number)" in sql
    assert params == (["PH_1", "PH_2"],)


def test_qwen_backend_sends_num_gpu(monkeypatch):
    import io
    import json

    import scripts.ocr_number_probe as probe

    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return io.BytesIO(
            json.dumps({"message": {"content": "{}"}}).encode("utf-8")
        )

    monkeypatch.setattr(probe.urllib.request, "urlopen", fake_urlopen)

    backend = probe.QwenBackend("m", "http://x", 1.0, num_gpu=0)
    backend.read(Image.new("RGB", (16, 16)))

    options = captured["body"]["options"]
    assert options["num_gpu"] == 0
    assert options["temperature"] == 0
    assert options["num_predict"] == 60


def test_manual_ocr_run_blocked_during_pipeline(monkeypatch):
    # Ручной запуск нумерации во время «Обновления базы» запрещён (409):
    # прогон сам ставит OCR-задания по новым правилам.
    import pytest
    from fastapi import HTTPException

    from app.api.routes import run_ocr_number
    from app.api.schemas import OcrNumberRunRequest
    from app.runs import coordination

    monkeypatch.setattr(
        coordination,
        "active_operation",
        lambda: {"kind": "pipeline", "run_id": 50, "stage": "OCR"},
    )

    with pytest.raises(HTTPException) as excinfo:
        run_ocr_number(OcrNumberRunRequest(photo_ids=["PH_a"]))

    assert excinfo.value.status_code == 409
    assert "обновление базы" in excinfo.value.detail


def test_qwen_backend_omits_num_gpu_when_none(monkeypatch):
    import io
    import json

    import scripts.ocr_number_probe as probe

    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return io.BytesIO(
            json.dumps({"message": {"content": "{}"}}).encode("utf-8")
        )

    monkeypatch.setattr(probe.urllib.request, "urlopen", fake_urlopen)

    backend = probe.QwenBackend("m", "http://x", 1.0)
    backend.read(Image.new("RGB", (16, 16)))

    assert "num_gpu" not in captured["body"]["options"]

def test_read_region_result_prefers_registered_number_on_conflict():
    rows = [
        {"text": "Разр. № 127", "score": 1.0, "bbox": None, "number": "127",
         "suffix": None, "raw_text": "Разр. № 127", "confidence": 1.0,
         "variant": "edges", "backend": "qwen"},
        {"text": "Разр. № 22", "score": 0.9, "bbox": None, "number": "22",
         "suffix": None, "raw_text": "Разр. № 22", "confidence": 0.9,
         "variant": "strip", "backend": "qwen"},
    ]

    outcome = ocr.read_region_result(rows, known_plates={"22", "4154"})

    assert outcome["status"] == "DONE"
    assert outcome["number"] == "22"
    assert outcome["numbers"] == ["127", "22"]


def test_read_region_result_keeps_review_when_conflict_not_in_directory():
    rows = [
        {"text": "Разр. № 127", "score": 1.0, "bbox": None, "number": "127",
         "suffix": None, "raw_text": "Разр. № 127", "confidence": 1.0,
         "variant": "edges", "backend": "qwen"},
        {"text": "Разр. № 27", "score": 0.9, "bbox": None, "number": "27",
         "suffix": None, "raw_text": "Разр. № 27", "confidence": 0.9,
         "variant": "strip", "backend": "qwen"},
    ]

    outcome = ocr.read_region_result(rows, known_plates={"22"})

    assert outcome["status"] == "REVIEW"
    assert outcome["number"] is None


def test_read_region_result_keeps_review_when_both_conflicts_registered():
    rows = [
        {"text": "1", "score": 1.0, "bbox": None, "number": "22",
         "suffix": None, "raw_text": "1", "confidence": 1.0,
         "variant": "edges", "backend": "qwen"},
        {"text": "2", "score": 1.0, "bbox": None, "number": "4154",
         "suffix": None, "raw_text": "2", "confidence": 1.0,
         "variant": "strip", "backend": "qwen"},
    ]

    outcome = ocr.read_region_result(rows, known_plates={"22", "4154"})

    assert outcome["status"] == "REVIEW"
    assert outcome["number"] is None


def test_needs_right_plaque_fallback_for_unregistered_done_number():
    outcome = {"status": "DONE", "number": "127"}
    assert ocr._needs_right_plaque_fallback(outcome, {"22"}) is True
    assert ocr._needs_right_plaque_fallback(outcome, {"127"}) is False
    assert ocr._needs_right_plaque_fallback({"status": "REVIEW", "number": None}, {"22"}) is True


class _PlateRecordingCursor:
    def __init__(self):
        self.executed: list[tuple[str, tuple | None]] = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.executed.append((" ".join(str(sql).split()), params))


class _PlateRecordingConnection:
    def __init__(self):
        self.cur = _PlateRecordingCursor()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return self.cur


def test_save_plate_result_without_number_keeps_previous_number(monkeypatch):
    """REVIEW/пустое чтение не стирает ранее прочитанный номер (B-01)."""

    conn = _PlateRecordingConnection()
    monkeypatch.setattr(billboard_db, "get_connection", lambda: conn)

    billboard_db.save_plate_result(
        7,
        status="REVIEW",
        number=None,
        suffix=None,
        text="Разр. № 2683 М",
        confidence=0.0,
        variants=["strip", "edges"],
        crop_path=None,
        model="qwen3-vl:2b-instruct",
        time_sec=1.2,
    )

    sql, params = conn.cur.executed[-1]
    # Номер и его поля сохраняются, если новая попытка номера не дала.
    assert "plate_number = COALESCE(%s::text, plate_number)" in sql
    assert "plate_suffix = CASE WHEN %s::text IS NOT NULL THEN %s ELSE plate_suffix END" in sql
    assert "plate_text = CASE WHEN %s::text IS NOT NULL THEN %s ELSE plate_text END" in sql
    assert "plate_confidence = CASE WHEN %s::text IS NOT NULL THEN %s::real ELSE plate_confidence END" in sql
    assert "plate_crop_path = COALESCE(%s::text, plate_crop_path)" in sql
    assert "plate_number = %s" not in sql
    # Статус попытки обновляется: конфликт виден как REVIEW.
    assert params[0] == "REVIEW"
    assert params[2] == "REVIEW"
    assert params[3] is None


def test_save_plate_result_with_number_rewrites_number_fields(monkeypatch):
    conn = _PlateRecordingConnection()
    monkeypatch.setattr(billboard_db, "get_connection", lambda: conn)

    billboard_db.save_plate_result(
        7,
        status="DONE",
        number="22",
        suffix="М",
        text="Разр. № 22 М",
        confidence=0.9,
        variants=["strip"],
        crop_path="plate_7.jpg",
        model="qwen3-vl:2b-instruct",
        time_sec=0.5,
    )

    sql, params = conn.cur.executed[-1]
    assert "plate_number = COALESCE(%s::text, plate_number)" in sql
    assert params[2] == "DONE"
    assert params[3:10] == ("22", "22", "М", "22", "Разр. № 22 М", "22", 0.9)
    assert params[11] == "plate_7.jpg"


def test_save_plate_result_failed_only_records_attempt(monkeypatch):
    conn = _PlateRecordingConnection()
    monkeypatch.setattr(billboard_db, "get_connection", lambda: conn)

    billboard_db.save_plate_result(7, status="FAILED", error="timed out")

    sql, params = conn.cur.executed[-1]
    assert "plate_attempt_status = %s" in sql
    assert "plate_number" not in sql
    assert "plate_status" not in sql
    assert params == ("FAILED", "timed out", 7)


def test_deep_scan_setting_is_resolved_and_reset(monkeypatch):
    store = {}
    monkeypatch.setattr(
        ocr_config.settings_store, "get", lambda key, default=None: store.get(key, default)
    )
    monkeypatch.setattr(
        ocr_config.settings_store, "set_value", lambda key, value: store.__setitem__(key, value)
    )

    assert ocr_config.resolve_deep_scan() == ocr_config.DEFAULT_DEEP_SCAN
    ocr_config.set_deep_scan(False)
    assert ocr_config.resolve_deep_scan() is False
    restored = ocr_config.reset_settings()
    assert restored["deep_scan"] == ocr_config.DEFAULT_DEEP_SCAN
    assert restored["default_deep_scan"] == ocr_config.DEFAULT_DEEP_SCAN


def test_filter_photos_without_number_uses_done_plate_filter(monkeypatch):
    recorded = []

    class _Cursor:
        def execute(self, sql, params=None):
            recorded.append((" ".join(str(sql).split()), params))

        def fetchall(self):
            return [("PH_2",)]

    class _CursorCM:
        def __enter__(self):
            return _Cursor()

        def __exit__(self, *args):
            return False

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cursor(self):
            return _CursorCM()

    import app.ingest.database as db

    monkeypatch.setattr(db, "get_connection", lambda: _Conn())

    out = ocr.filter_photos_without_number(["PH_1", "PH_2", "PH_3"])

    assert out == ["PH_2"]
    sql, params = recorded[0]
    assert "NOT EXISTS" in sql
    assert "plate_status = 'DONE'" in sql
    assert "plate_number IS NOT NULL" in sql
    assert "pr.kind = 'billboard'" in sql
    assert params == (["PH_1", "PH_2", "PH_3"],)


def test_deep_scan_plate_accepts_unanimous_tiles(monkeypatch):
    from PIL import Image

    image = Image.new("RGB", (1200, 800), (255, 255, 255))
    calls = []

    def fake_read(image_tile, region, *, x_from, x_to, **kwargs):
        calls.append((x_from, x_to))
        return {
            "number": "22",
            "suffix": None,
            "raw_text": "Разр. № 22",
            "confidence": 0.99,
        }

    monkeypatch.setattr(ocr, "_read_deep_tile", fake_read)

    result = ocr.deep_scan_plate(
        image,
        {"photo_id": "PH", "region_id": 1, "bbox_x": 0, "bbox_y": 0, "bbox_w": 10, "bbox_h": 10},
        backends=["backend"],
    )

    assert result["status"] == "DONE"
    assert result["number"] == "22"
    assert result["numbers"] == ["22"]
    assert len(calls) == 2


def test_deep_scan_plate_uses_middle_tiebreaker_on_conflict(monkeypatch):
    from PIL import Image

    image = Image.new("RGB", (1200, 800), (255, 255, 255))

    def fake_read(image_tile, region, *, x_from, x_to, **kwargs):
        if (x_from, x_to) == ocr.DEEP_SCAN_TILES[0][1:]:
            return {"number": "127", "suffix": None, "raw_text": "127", "confidence": 0.8}
        if (x_from, x_to) == ocr.DEEP_SCAN_TILES[1][1:]:
            return {"number": "22", "suffix": None, "raw_text": "22", "confidence": 0.8}
        if (x_from, x_to) == ocr.DEEP_SCAN_TIEBREAKER[1:]:
            return {"number": "22", "suffix": None, "raw_text": "22", "confidence": 0.95}
        return None

    monkeypatch.setattr(ocr, "_read_deep_tile", fake_read)

    result = ocr.deep_scan_plate(
        image,
        {"photo_id": "PH", "region_id": 1, "bbox_x": 0, "bbox_y": 0, "bbox_w": 10, "bbox_h": 10},
        backends=["backend"],
    )

    assert result["status"] == "DONE"
    assert result["number"] == "22"
    assert result["numbers"] == ["127", "22"]


def test_deep_scan_plate_returns_review_on_unresolved_conflict(monkeypatch):
    from PIL import Image

    image = Image.new("RGB", (1200, 800), (255, 255, 255))

    def fake_read(image_tile, region, *, x_from, x_to, **kwargs):
        mapping = {
            ocr.DEEP_SCAN_TILES[0][1:]: "11",
            ocr.DEEP_SCAN_TILES[1][1:]: "22",
            ocr.DEEP_SCAN_TIEBREAKER[1:]: None,
        }
        number = mapping.get((x_from, x_to))
        if number is None:
            return None
        return {"number": number, "suffix": None, "raw_text": number, "confidence": 0.8}

    monkeypatch.setattr(ocr, "_read_deep_tile", fake_read)

    result = ocr.deep_scan_plate(
        image,
        {"photo_id": "PH", "region_id": 1, "bbox_x": 0, "bbox_y": 0, "bbox_w": 10, "bbox_h": 10},
        backends=["backend"],
    )

    assert result["status"] == "REVIEW"
    assert result["number"] is None
    assert result["numbers"] == ["11", "22"]


def test_deep_scan_plate_rejects_lone_tiebreaker_number(monkeypatch):
    from PIL import Image

    image = Image.new("RGB", (1200, 800), (255, 255, 255))

    def fake_read(image_tile, region, *, x_from, x_to, **kwargs):
        mapping = {
            ocr.DEEP_SCAN_TILES[0][1:]: "11",
            ocr.DEEP_SCAN_TILES[1][1:]: "22",
            ocr.DEEP_SCAN_TIEBREAKER[1:]: "33",
        }
        number = mapping.get((x_from, x_to))
        if number is None:
            return None
        return {"number": number, "suffix": None, "raw_text": number, "confidence": 0.8}

    monkeypatch.setattr(ocr, "_read_deep_tile", fake_read)

    result = ocr.deep_scan_plate(
        image,
        {"photo_id": "PH", "region_id": 1, "bbox_x": 0, "bbox_y": 0, "bbox_w": 10, "bbox_h": 10},
        backends=["backend"],
    )

    # Тайбрейкер с третьим номером не создаёт большинства: остаёмся на REVIEW.
    assert result["status"] == "REVIEW"
    assert result["number"] is None
    assert result["numbers"] == ["11", "22", "33"]


def test_process_photo_deep_skips_when_number_already_done(monkeypatch):
    monkeypatch.setattr(
        ocr,
        "get_registered_photo",
        lambda photo_id: SimpleNamespace(source_path="/tmp/x.jpg"),
    )
    monkeypatch.setattr(
        ocr.billboard_db,
        "get_billboard_regions",
        lambda photo_id: [{"region_id": 1, "plate_status": "DONE", "plate_number": "22"}],
    )

    result = ocr.process_photo_deep("PH_1", backends=[])

    assert result["status"] == "SKIPPED"

def test_process_photo_deep_creates_synthetic_region_when_no_crop(monkeypatch):
    from PIL import Image

    image = Image.new("RGB", (1200, 800), (255, 255, 255))

    monkeypatch.setattr(
        ocr,
        "get_registered_photo",
        lambda photo_id: SimpleNamespace(source_path="/tmp/x.jpg", taken_at=None),
    )
    monkeypatch.setattr(ocr.billboard_db, "get_billboard_regions", lambda photo_id: [])
    monkeypatch.setattr(ocr, "load_source_image", lambda path: image)

    def fake_deep_scan(img, region, **kwargs):
        assert region["region_id"] is None
        assert region["photo_id"] == "PH_NO_CROP"
        return {
            "status": "DONE",
            "number": "4154",
            "suffix": None,
            "text": "Разр. № 4154",
            "confidence": 0.9,
            "tile": (0.0, 0.5),
        }

    monkeypatch.setattr(ocr, "deep_scan_plate", fake_deep_scan)

    created = {}
    monkeypatch.setattr(
        ocr.billboard_db,
        "insert_synthetic_plate_region",
        lambda photo_id, **kwargs: created.update({"photo_id": photo_id, **kwargs}) or 777,
    )
    saved = {}
    monkeypatch.setattr(
        ocr.billboard_db,
        "save_plate_result",
        lambda region_id, **kwargs: saved.update({"region_id": region_id, **kwargs}),
    )

    result = ocr.process_photo_deep("PH_NO_CROP", backends=[])

    assert result["status"] == "DONE"
    assert result["regions"] == [{"region_id": 777, "status": "DONE", "number": "4154"}]
    assert created["photo_id"] == "PH_NO_CROP"
    assert created["detector"] == "deep_scan_fullframe"
    assert saved["region_id"] == 777
    assert saved["status"] == "DONE"
    assert saved["number"] == "4154"


def test_process_photo_deep_no_crop_no_number(monkeypatch):
    from PIL import Image

    image = Image.new("RGB", (1200, 800), (255, 255, 255))

    monkeypatch.setattr(
        ocr,
        "get_registered_photo",
        lambda photo_id: SimpleNamespace(source_path="/tmp/x.jpg", taken_at=None),
    )
    monkeypatch.setattr(ocr.billboard_db, "get_billboard_regions", lambda photo_id: [])
    monkeypatch.setattr(ocr, "load_source_image", lambda path: image)
    monkeypatch.setattr(
        ocr,
        "deep_scan_plate",
        lambda *a, **k: {"status": "NONE", "number": None, "tile": None},
    )

    called = {"insert": 0}
    monkeypatch.setattr(
        ocr.billboard_db,
        "insert_synthetic_plate_region",
        lambda *a, **k: called.__setitem__("insert", called["insert"] + 1),
    )

    result = ocr.process_photo_deep("PH_NO_CROP", backends=[])

    assert result["status"] == "NONE"
    assert result["deep_status"] == "NONE"
    assert result["regions"] == []
    assert called["insert"] == 0


def test_process_photo_deep_propagates_review_status(monkeypatch):
    from PIL import Image

    image = Image.new("RGB", (1200, 800), (255, 255, 255))

    monkeypatch.setattr(
        ocr,
        "get_registered_photo",
        lambda photo_id: SimpleNamespace(source_path="/tmp/x.jpg", taken_at=None),
    )
    monkeypatch.setattr(ocr.billboard_db, "get_billboard_regions", lambda photo_id: [])
    monkeypatch.setattr(ocr, "load_source_image", lambda path: image)
    monkeypatch.setattr(
        ocr,
        "deep_scan_plate",
        lambda *a, **k: {"status": "REVIEW", "number": None, "tile": None},
    )

    called = {"insert": 0}
    monkeypatch.setattr(
        ocr.billboard_db,
        "insert_synthetic_plate_region",
        lambda *a, **k: called.__setitem__("insert", called["insert"] + 1),
    )

    result = ocr.process_photo_deep("PH_NO_CROP", backends=[])

    assert result["status"] == "REVIEW"
    assert result["regions"] == []
    assert called["insert"] == 0


def test_process_photo_deep_targets_review_region_with_preserved_number(monkeypatch, tmp_path):
    from PIL import Image

    from app.billboard import config as billboard_config

    monkeypatch.setattr(billboard_config, "CROPS_ROOT", tmp_path)
    image = Image.new("RGB", (1200, 800), (255, 255, 255))

    monkeypatch.setattr(
        ocr,
        "get_registered_photo",
        lambda photo_id: SimpleNamespace(source_path="/tmp/x.jpg", taken_at=None),
    )
    monkeypatch.setattr(
        ocr.billboard_db,
        "get_billboard_regions",
        lambda photo_id: [
            {
                "region_id": 5,
                "plate_status": "REVIEW",
                "plate_number": "22",
                "bbox_x": 0,
                "bbox_y": 0,
                "bbox_w": 10,
                "bbox_h": 10,
            }
        ],
    )
    monkeypatch.setattr(ocr, "load_source_image", lambda path: image)

    def fake_deep_scan(img, region, **kwargs):
        assert region["region_id"] == 5
        return {
            "status": "DONE",
            "number": "4154",
            "suffix": None,
            "text": "Разр. № 4154",
            "confidence": 0.9,
            "tile": (0.0, 0.5),
        }

    monkeypatch.setattr(ocr, "deep_scan_plate", fake_deep_scan)

    called = {"insert": 0}
    monkeypatch.setattr(
        ocr.billboard_db,
        "insert_synthetic_plate_region",
        lambda *a, **k: called.__setitem__("insert", called["insert"] + 1) or 777,
    )
    saved = {}
    monkeypatch.setattr(
        ocr.billboard_db,
        "save_plate_result",
        lambda region_id, **kwargs: saved.update({"region_id": region_id, **kwargs}),
    )

    result = ocr.process_photo_deep("PH_REVIEW", backends=[])

    assert called["insert"] == 0
    assert saved["region_id"] == 5
    assert saved["status"] == "DONE"
    assert saved["number"] == "4154"
    assert result["status"] == "DONE"
    assert result["regions"] == [{"region_id": 5, "status": "DONE", "number": "4154"}]



def test_numbering_only_prefers_confident_region_number(monkeypatch):
    """В режиме «только нумерация» шумный read с confidence 0 не должен
    опережать уверенный номер только по порядку региона: ранжируем по
    confidence и правому краю, номер вне пула пропускаем."""

    monkeypatch.setattr(
        ocr_config,
        "resolve_settings",
        lambda: _settings(
            enabled=True,
            mode="all",
            numbering_only_enabled=True,
            numbering_only_address_ids=[100, 101],
        ),
    )
    monkeypatch.setattr(ocr, "_backend_list", lambda *a, **k: ["b"])
    monkeypatch.setattr(
        ocr,
        "_process_photo_single",
        lambda photo_id, **kwargs: {
            "photo_id": photo_id,
            "status": "DONE",
            "regions": [
                # Шум confidence 0 первым регионом, уверенный — вторым.
                {
                    "number": "9601",
                    "confidence": 0.0,
                    "bbox_x": 0,
                    "bbox_y": 0,
                    "bbox_w": 10,
                    "bbox_h": 10,
                },
                {
                    "number": "8297",
                    "confidence": 1.0,
                    "bbox_x": 100,
                    "bbox_y": 0,
                    "bbox_w": 10,
                    "bbox_h": 10,
                },
            ],
        },
    )
    calls = []

    def fake_map(number, ids):
        calls.append(number)
        return {"8297": 100, "9601": 101}.get(number)

    monkeypatch.setattr(ocr.billboard_db, "map_number_to_address", fake_map)
    monkeypatch.setattr(
        ocr.billboard_db,
        "set_numbering_override",
        lambda photo_id, address_id, plate_number=None: True,
    )

    result = ocr.run(
        {
            "photo_ids": ["PH_A"],
            "mode": "all",
            "backend": "qwen",
            "variants": ["strip"],
            "workers": 1,
        }
    )

    assert result["numbering_mapped"] == 1
    assert calls == ["8297"]
