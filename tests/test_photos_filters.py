"""Фильтры грида: лимит списков, «только после HYBRID» и период в счётчиках."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.api import repository
from app.api.main import app

client = TestClient(app, raise_server_exceptions=False)


def test_many_client_filters_do_not_return_422(monkeypatch):
    """
    «Все» в панели клиентов отправляет каждого клиента отдельным параметром.
    Раньше список был ограничен 64 значениями и запрос падал с 422.
    """

    monkeypatch.setattr(repository, "list_photos", lambda **kwargs: ([], None))
    monkeypatch.setattr(repository, "count_photos", lambda **kwargs: 0)

    params = [("limit", "100")] + [
        ("client", f"client-{index}") for index in range(90)
    ]

    response = client.get("/api/v1/photos", params=params)

    assert response.status_code == 200
    assert response.json()["items"] == []


def test_similarity_sort_is_accepted_for_an_address(monkeypatch):
    """Временный ключ сортировки проходит API и доходит до репозитория."""

    seen: dict = {}

    def fake_list_photos(**kwargs):
        seen.update(kwargs)
        return [], None

    monkeypatch.setattr(repository, "list_photos", fake_list_photos)
    monkeypatch.setattr(repository, "count_photos", lambda **kwargs: 0)

    response = client.get(
        "/api/v1/photos",
        params={"limit": "10", "sort": "similarity", "order": "desc", "address": "addr:51"},
    )

    assert response.status_code == 200
    assert seen["sort"] == "similarity"
    assert seen["addresses"] == ["addr:51"]


def test_a_long_sort_cursor_is_accepted(monkeypatch):
    """
    Курсор страницы длиннее 64 символов не должен давать 422.

    Курсор — base64 от {"v": ключ сортировки, "id": photo_id}. Для даты это
    ~96 символов, для имени файла — до 156; старый Query(max_length=64) отбивал
    вторую страницу, и грид вставал на первых 100 фото с ошибкой
    «String should have at most 64 characters».
    """

    seen: dict = {}

    def fake_list_photos(**kwargs):
        seen.update(kwargs)
        return [], None

    monkeypatch.setattr(repository, "list_photos", fake_list_photos)
    monkeypatch.setattr(repository, "count_photos", lambda **kwargs: 0)

    cursor = repository.encode_cursor(
        "Конной Армии 32 А (10).JPG",
        "PH_a9fa729cd53e78f0ca31b800",
    )

    assert len(cursor) > 64

    response = client.get(
        "/api/v1/photos",
        params={"limit": "100", "sort": "filename", "cursor": cursor},
    )

    assert response.status_code == 200
    # Курсор дошёл до репозитория как есть, а не был обрезан.
    assert seen["cursor"] == cursor


def test_recognized_uses_the_latest_hybrid_verdict_only():
    """Старый успешный вердикт не должен пережить новый провальный прогон."""

    recognized = repository._recognized_sql("t")

    assert "ORDER BY h.finished_at DESC" in recognized
    assert "LIMIT 1" in recognized
    assert "hybrid_final_id IS NOT NULL" not in recognized
    assert "ORDER BY h.finished_at DESC" in repository._PHOTO_BASE
    assert "hybrid_final_id IS NOT NULL" not in repository._PHOTO_BASE


def test_address_filter_requires_an_active_directory_row():
    where, params = repository._photo_where(addresses=["addr:5"])

    assert "public.address_directory" in where
    assert "active" in where
    # Один блок на весь набор адресов: раньше на каждый адрес приходился свой
    # (у группы «Видеоэкраны» — 95 блоков и 190 подзапросов, счёт по корпусу
    # занимал ~100 с; аудит 28.10.2026).
    assert "ov.address_id = ANY(%s)" in where
    assert "af.address_id = ANY(%s)" in where
    assert params == [[5], [5]]


def test_the_grid_asks_only_for_recognized_photos(monkeypatch):
    seen: dict = {}

    def fake_list_photos(**kwargs):
        seen.update(kwargs)
        return [], None

    monkeypatch.setattr(repository, "list_photos", fake_list_photos)
    monkeypatch.setattr(repository, "count_photos", lambda **kwargs: 0)

    response = client.get("/api/v1/photos")

    assert response.status_code == 200
    assert seen["recognized_only"] is True


def test_admin_no_number_filter_bypasses_recognized_only():
    where, _ = repository._photo_where(recognized_only=True, no_number=True)

    assert "public.photo_plate" in where
    assert repository._recognized_sql("t") not in where


def test_admin_no_crop_filter_bypasses_recognized_only():
    where, _ = repository._photo_where(recognized_only=True, no_crop=True)

    assert "pr.detector IS DISTINCT FROM 'deep_scan_fullframe'" in where
    assert repository._recognized_sql("t") not in where


def test_no_description_filter_bypasses_recognized_only():
    where, _ = repository._photo_where(recognized_only=True, no_description=True)

    assert "public.photo_qwen" in where
    assert "qd.description IS NOT NULL" in where
    assert "btrim(qd.description) <> ''" in where
    assert repository._recognized_sql("t") not in where


def test_no_description_reaches_the_repository(monkeypatch):
    seen: dict = {}

    def fake_list_photos(**kwargs):
        seen.update(kwargs)
        return [], None

    monkeypatch.setattr(repository, "list_photos", fake_list_photos)
    monkeypatch.setattr(repository, "count_photos", lambda **kwargs: 0)

    response = client.get("/api/v1/photos", params={"no_description": "true"})

    assert response.status_code == 200
    assert seen["no_description"] is True
    assert seen["recognized_only"] is True


def test_admin_filters_off_keep_recognized_scope():
    where, _ = repository._photo_where(recognized_only=True)

    assert repository._recognized_sql("t") in where


def test_structured_suggestions_pass_exact_filters(monkeypatch):
    seen: dict = {}

    def fake_list_photos(**kwargs):
        seen.update(kwargs)
        return [], None

    monkeypatch.setattr(repository, "list_photos", fake_list_photos)
    monkeypatch.setattr(repository, "count_photos", lambda **kwargs: 0)

    response = client.get(
        "/api/v1/photos",
        params={"brand": "СТС", "tag": "реклама", "category": "щит"},
    )

    assert response.status_code == 200
    assert seen["brand"] == "СТС"
    assert seen["tag"] == "реклама"
    assert seen["category"] == "щит"


def test_addresses_pass_the_selected_period(monkeypatch):
    seen: dict = {}

    def fake_addresses(**kwargs):
        seen.update(kwargs)
        return []

    monkeypatch.setattr(repository, "list_addresses", fake_addresses)

    response = client.get(
        "/api/v1/addresses",
        params={
            "date_from": "2026-10-01",
            "date_to": "2026-10-31",
            "date_mode": "capture",
        },
    )

    assert response.status_code == 200
    assert seen == {
        # Длину списка адресов не ограничиваем (задание, 28.10.2026): усечение
        # прятало адреса от панели. None — «отдать всё».
        "limit": None,
        "date_from": "2026-10-01",
        "date_to": "2026-10-31",
        "date_mode": "capture",
        "clients": None,
        "group": None,
        "include_unresolved": False,
    }


def test_group_is_a_scope_not_an_alternative_to_tags(monkeypatch):
    """
    Закладка верхней панели — область выборки, а не ещё один тег.

    Раньше группа уходила в тот же OR, что бренд и тег: при активной подборке
    выбор тега из подсказок возвращал всю подборку (владелец, 29.10.2026).
    Теперь группа передаётся отдельно и склеивается с остальными условиями
    через И.
    """

    seen: dict = {}

    def fake_list_photos(**kwargs):
        seen.update(kwargs)
        return [], None

    monkeypatch.setattr(repository, "list_photos", fake_list_photos)
    monkeypatch.setattr(repository, "count_photos", lambda **kwargs: 0)
    monkeypatch.setattr(
        "app.api.directory.address_ids_for_tab", lambda group: [140, 141]
    )

    response = client.get(
        "/api/v1/photos", params={"limit": "50", "tag": "Байков", "group": "screens"}
    )

    assert response.status_code == 200
    assert seen["tag"] == "Байков"
    assert seen["group_addresses"] == ["addr:140", "addr:141"]
    # Группа не подменяет выбранные адреса и не уходит в общий список.
    assert seen["addresses"] is None

    # И в SQL это отдельное условие И после условий-альтернатив.
    where, _params = repository._photo_where(
        tag="Байков", group_addresses=["addr:140", "addr:141"]
    )
    tag_at = where.index("jsonb_array_elements_text")
    scope_at = where.index("public.photo_address_overrides AS ov")
    assert tag_at < scope_at
    assert ") AND ((" in where[tag_at:scope_at]


def test_stats_pass_the_selected_period(monkeypatch):
    seen: dict = {}

    def fake_stats(**kwargs):
        seen.update(kwargs)
        return {
            "photos": 1,
            "videos": 2,
            "period_photos": 3,
            "period_videos": 4,
            "addresses": 5,
            "clients": 6,
            "last_photo_at": None,
            "last_video_at": None,
        }

    monkeypatch.setattr(repository, "stats", fake_stats)

    response = client.get(
        "/api/v1/stats",
        params={
            "date_from": "2026-10-01",
            "date_to": "2026-10-31",
            "date_mode": "upload",
        },
    )

    assert response.status_code == 200
    assert seen == {
        "date_from": "2026-10-01",
        "date_to": "2026-10-31",
        "date_mode": "upload",
    }
    assert response.json()["period_photos"] == 3
    assert response.json()["period_videos"] == 4


def test_tag_filter_matches_exactly_case_insensitively():
    """Фильтр по тегу — точное совпадение без учёта регистра (21.10.2026:
    brand/tag/category ищутся точно, а не по части названия)."""

    where, params = repository._photo_where(tag="Байков")

    assert "LOWER(item) = LOWER(%s)" in where
    assert params == ["Байков"]


def test_tag_facets_combine_with_or():
    """
    Клиенты, бренд, тег и категория — альтернативы, а не уточнения:
    выбранный бренд добавляет свои фото к выбранным клиентам.
    """

    where, params = repository._photo_where(
        clients=["Клиент"],
        brand="СТС",
        tag="канал СТС",
    )

    assert "LOWER(t.brand) = LOWER(%s)" in where
    assert "ca.kind = 'brand'" in where
    assert " OR EXISTS (" in where
    assert "LOWER(item) = LOWER(%s)" in where
    assert params == ["Клиент", "Клиент", "СТС", "СТС", "канал СТС"]


def test_combine_union_ors_all_tag_facets():
    where, params = repository._photo_where(
        addresses=["addr:5"],
        clients=["Клиент"],
        brand="СТС",
        combine="union",
    )

    assert params == [[5], [5], "Клиент", "Клиент", "СТС", "СТС"]
    assert "LOWER(t.brand) = LOWER(%s)" in where


def test_combine_address_makes_the_address_the_universe():
    where, params = repository._photo_where(
        addresses=["addr:5"],
        clients=["Клиент"],
        brand="СТС",
        combine="address",
    )

    assert params == [[5], [5], "Клиент", "Клиент", "СТС", "СТС"]
    assert ") AND (" in where


def test_combine_client_prioritises_clients_and_keeps_param_order():
    where, params = repository._photo_where(
        addresses=["addr:5"],
        clients=["Клиент"],
        brand="СТС",
        combine="client",
    )

    assert params == ["Клиент", "Клиент", [5], [5], "СТС", "СТС"]
    assert ") AND (" in where


def test_malformed_address_value_matches_nothing():
    where, params = repository._photo_where(
        addresses=["addr:not-a-number"],
        combine="address",
    )

    assert "FALSE" in where
    assert params == []


def test_combine_rejects_unknown_mode():
    import pytest

    with pytest.raises(ValueError):
        repository._photo_where(addresses=["addr:5"], combine="nope")


def test_invalid_date_is_rejected_with_422(monkeypatch):
    monkeypatch.setattr(repository, "list_photos", lambda **kwargs: ([], None))
    monkeypatch.setattr(repository, "count_photos", lambda **kwargs: 0)

    response = client.get(
        "/api/v1/photos",
        params={"date_from": "abcdefghij"},
    )

    assert response.status_code == 422


def test_inverted_date_range_is_swapped(monkeypatch):
    seen = {}

    def fake_list_photos(**kwargs):
        seen.update(kwargs)
        return [], None

    monkeypatch.setattr(repository, "list_photos", fake_list_photos)
    monkeypatch.setattr(repository, "count_photos", lambda **kwargs: 0)

    response = client.get(
        "/api/v1/photos",
        params={"date_from": "2026-10-31", "date_to": "2026-10-01"},
    )

    assert response.status_code == 200
    assert seen["date_from"] == "2026-10-01"
    assert seen["date_to"] == "2026-10-31"


def test_photo_collection_filter_rejects_other_scopes(monkeypatch):
    monkeypatch.setattr(
        repository,
        "get_collection",
        lambda collection_id, user_id=None: {
            "collection_id": collection_id,
            "scope": "clients",
        },
    )

    response = client.get("/api/v1/photos", params={"collection_id": 5})

    assert response.status_code == 422
    assert response.json()["detail"] == "collection scope must be photos"


def test_collection_limit_is_enforced(monkeypatch):
    monkeypatch.setattr(
        repository,
        "add_collection_members",
        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("limit")),
    )
    monkeypatch.setattr(
        repository,
        "get_collection",
        lambda collection_id, user_id=None: {
            "collection_id": collection_id,
            "scope": "clients",
        },
    )

    response = client.post(
        "/api/v1/collections/5/members",
        json={"member_type": "client", "values": ["a", "b"]},
    )

    assert response.status_code == 422


def test_collection_member_type_must_match_scope(monkeypatch):
    monkeypatch.setattr(
        repository,
        "get_collection",
        lambda collection_id, user_id=None: {
            "collection_id": collection_id,
            "scope": "photos",
        },
    )

    response = client.post(
        "/api/v1/collections/5/members",
        json={"member_type": "client", "values": ["a"]},
    )

    assert response.status_code == 422
    assert "requires member_type photo" in response.json()["detail"]


def test_photo_read_sql_needs_a_preview():
    """
    Фото появляется в гриде и в счётчиках адресов только с превью: прогон
    «Обновление базы» наполняет галерею по мере создания превью, а битый
    файл (превью не создаётся) в выдачу не попадает вовсе.
    """

    assert "photo_previews" in repository._PREVIEW_READY_SQL
    # Условие стоит в базовом SELECT: его наследуют и список, и счётчик
    # периода, и панель адресов с «Требуют проверки».
    assert repository._PREVIEW_READY_SQL.strip() in repository._PHOTO_BASE
    assert "photo_previews" in repository._PHOTO_SELECT


def test_grid_page_can_skip_the_counter(monkeypatch):
    """
    Страница без счётчика: `count=0` не запускает подсчёт по всему корпусу.

    Счётчик нужен подписи «За период N фото» и стоит секунды; окно берёт его
    отдельным запросом, чтобы фотографии показывались сразу (аудит 28.10.2026).
    """

    counts: list[dict] = []

    def fake_photos(**kwargs):
        return [], None

    def fake_count(**kwargs):
        counts.append(kwargs)
        return 56934

    monkeypatch.setattr(repository, "list_photos", fake_photos)
    monkeypatch.setattr(repository, "count_photos", fake_count)

    without = client.get("/api/v1/photos?count=0")

    assert without.status_code == 200
    assert without.json()["total"] is None
    assert counts == []

    # По умолчанию счётчик на месте: старые клиенты получают прежний ответ.
    with_count = client.get("/api/v1/photos")

    assert with_count.json()["total"] == 56934
    assert len(counts) == 1


def test_pipeline_status_is_read_without_the_file_manifest(monkeypatch):
    """
    Статус прогона читается без колонки манифеста.

    В манифесте список ВСЕХ имён файлов прогона: на корпусе в 57 тысяч фото это
    3,4 МБ JSONB, а шапка опрашивает статус каждые 3 секунды и берёт отсюда
    только стадии. Чтение строки с манифестом стоит 0,26 с вместо 0,02 с
    (аудит 28.10.2026). Супервизор по-прежнему читает манифест — для
    возобновления прогона.
    """

    from app.supervisor import runs as pipeline_runs

    seen: dict = {}

    def fake_run_with_stages(run_id, **kwargs):
        seen.update(kwargs)
        return {
            "run_id": run_id,
            "status": "RUNNING",
            "stages": [{"stage": "INGEST", "status": "RUNNING"}],
        }

    monkeypatch.setattr(pipeline_runs, "active_run", lambda **kwargs: {"run_id": 5})
    monkeypatch.setattr(pipeline_runs, "latest_run", lambda **kwargs: None)
    monkeypatch.setattr(pipeline_runs, "get_run_with_stages", fake_run_with_stages)

    body = client.get("/api/v1/pipeline/current").json()["run"]

    assert seen["with_manifest"] is False
    assert "manifest" not in body
    assert body["stages"][0]["stage"] == "INGEST"


def test_pipeline_history_is_read_without_the_manifest(monkeypatch):
    from app.supervisor import runs as pipeline_runs

    seen: dict = {}

    def fake_list_runs(**kwargs):
        seen.update(kwargs)
        return [{"run_id": 4}]

    monkeypatch.setattr(pipeline_runs, "list_runs", fake_list_runs)
    monkeypatch.setattr(
        pipeline_runs,
        "get_run_with_stages",
        lambda run_id, **kwargs: {"run_id": run_id, "stages": []},
    )

    client.get("/api/v1/pipeline?limit=5")

    assert seen["with_manifest"] is False


def test_qwen_period_rescan_blocks_only_running_jobs(monkeypatch):
    """
    Постановка периода в очередь не должна зависеть от ждущих заданий.

    29.10.2026: после остановки описания в очереди остались десятки тысяч
    PENDING-заданий, и «Поставить в очередь» было заблокировано — хотя модель
    не работала. Блокирует только работающая модель; ждущие задания
    обработаются, когда запустится воркер.
    """

    from app.jobs import database as jobs_db

    monkeypatch.setattr(jobs_db, "running_count", lambda _type: 0)
    monkeypatch.setattr(
        jobs_db,
        "active_count",
        lambda _type: (_ for _ in ()).throw(AssertionError("проверять очередь незачем")),
    )
    monkeypatch.setattr(
        "app.api.routes.qwen_db.photo_ids_in_period",
        lambda **_kwargs: [],
    )

    # Гард пройден — отказ будет по другой причине (нет фото за период), а не
    # «остановите описание».
    response = client.post(
        "/api/v1/jobs/qwen/rescan",
        json={"date_from": "2026-10-01", "date_to": "2026-10-02"},
    )

    assert response.status_code == 422
    assert "остановите" not in response.text.lower()

    # А работающая модель по-прежнему блокирует.
    monkeypatch.setattr(jobs_db, "running_count", lambda _type: 1)

    running = client.post(
        "/api/v1/jobs/qwen/rescan",
        json={"date_from": "2026-10-01", "date_to": "2026-10-02"},
    )

    assert running.status_code == 409
    assert "выполняется" in running.text


def test_qwen_stats_report_the_queue_separately(monkeypatch):
    """
    «В работе» считается по заданиям, а не по статусам строк photo_qwen.

    29.10.2026: убитый воркер оставил две строки photo_qwen в RUNNING без
    заданий — окно показывало «2 в работе» и не давало поставить период.
    """

    monkeypatch.setattr(
        repository,
        "qwen_stats",
        lambda: {"photos": 10, "counts": {"DONE": 5, "RUNNING": 2}},
    )
    monkeypatch.setattr(
        repository,
        "qwen_queue_counts",
        lambda: {"PENDING": 7},
    )
    monkeypatch.setattr(repository, "photo_ids_with_qwen_status", lambda _status: [])
    monkeypatch.setattr(
        repository,
        "qwen_run_timeline",
        lambda: {"started_at": None, "paused": False, "eta_seconds": None, "stuck": 0},
    )

    body = client.get("/api/v1/qwen/stats").json()

    assert body["queue"] == {"PENDING": 7}
    # Статусы строк остаются в ответе: по ним карточка показывает корпус.
    assert body["counts"]["RUNNING"] == 2


def test_service_address_values_survive_the_group_scope():
    """Корзины и подкорзины не адреса группы: их нельзя выбрасывать."""

    from app.api import routes

    for value in (
        "addr:review",
        "addr:unresolved",
        "addr:unresolved:no_number",
        "addr:unresolved:number_not_in_pool",
    ):
        assert routes._service_address_value(value) is True

    for value in ("addr:51", "51_v33", "", None):
        assert routes._service_address_value(value) is False


def test_group_scope_keeps_unresolved_sub_bucket(monkeypatch):
    """Регрессия: с активной группой фильтр по подкорзине исчезал."""

    from app.api import routes

    seen: dict = {}

    def fake_list(**kwargs):
        seen.update(kwargs)
        return [], None

    monkeypatch.setattr(routes.repository, "list_photos", fake_list)
    monkeypatch.setattr(routes.repository, "count_photos", lambda **kwargs: 0)
    monkeypatch.setattr(routes.directory_mod, "address_ids_for_tab", lambda _tab: [140])
    monkeypatch.setattr(routes.cache, "cached", lambda _key, load: load())

    routes.list_photos(
        limit=50,
        cursor=None,
        q=None,
        address=["addr:unresolved:no_number"],
        client=None,
        brand=None,
        tag=None,
        category=None,
        date_from=None,
        date_to=None,
        date_mode="upload",
        combine="union",
        collection_id=None,
        ids=None,
        nl_job_id=None,
        group="screens",
        count=False,
        principal=None,
        sort="photo_id",
        order="asc",
    )

    assert seen["addresses"] == ["addr:unresolved:no_number"]


def test_unknown_sort_key_returns_422_not_500():
    """Раньше ключ передавался в repository.list_photos, который бросал
    ValueError, и запрос падал с 500 вместо ожидаемого 422."""

    response = client.get(
        "/api/v1/photos", params={"limit": 5, "sort": "hack", "count": "0"}
    )

    assert response.status_code == 422
    assert "unsupported sort key" in response.json()["detail"]
