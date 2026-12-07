"""
Закладка кнопки верхней панели у адреса (schema/056, задание 28.10.2026).

Списки адресов меняются редко, поэтому закладка считается при разборе XLS и
хранится в `address_directory.panel_group`; панель и грид фильтруют по ней в
SQL, до всякого ограничения длины. База здесь не нужна: соединение подменяется.
"""

from __future__ import annotations

from contextlib import contextmanager

import pytest

from app.api import directory as directory_mod
from app.api import repository, routes


class _Cursor:
    """Курсор-запись: отдаёт заготовленные ответы и запоминает SQL с параметрами."""

    def __init__(self, responses: list | None = None):
        self.responses = list(responses or [])
        self.queries: list[tuple[str, object]] = []
        self.current = None

    def execute(self, sql, params=None):
        self.queries.append((" ".join(sql.split()), params))
        self.current = self.responses.pop(0) if self.responses else None

    def executemany(self, sql, params_seq):
        params = list(params_seq)
        self.queries.append((" ".join(sql.split()), params))

    def fetchone(self):
        return self.current

    def fetchall(self):
        return self.current or []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def _patch(monkeypatch, module, cursor: _Cursor):
    @contextmanager
    def fake():
        yield type("Conn", (), {"cursor": lambda _self: cursor})()

    monkeypatch.setattr(module, "get_connection", fake)
    return cursor


# ---- правило ----


@pytest.mark.parametrize(
    ("scope", "city", "format_name", "expected"),
    [
        ("screens", "", "Видеоэкран", "screens"),
        ("other", "Ростов-на-Дону", "Щит", "rostov"),
        ("other", "Ростов-на-Дону", "Сити-формат", "small"),
        ("other", "Таганрог", "Щит", "cities"),
        ("other", "АЗОВСКИЙ РАЙОН", "Щит", "roads"),
        ("other", "ТРАССА М-4", "Щит", "roads"),
        ("other", "Ростов-на-Дону", "", "unknown"),
    ],
)
def test_the_same_rule_covers_every_button(scope, city, format_name, expected):
    assert directory_mod.address_tab(scope, city, format_name) == expected


# ---- пересчёт ----


def test_recompute_writes_only_changed_rows(monkeypatch):
    cursor = _patch(
        monkeypatch,
        directory_mod,
        _Cursor(
            responses=[
                [
                    (1, "screens", "", "Видеоэкран", "screens"),
                    (2, "other", "Ростов-на-Дону", "Щит", None),
                    (3, "other", "Таганрог", "Щит", "rostov"),
                ]
            ]
        ),
    )

    result = directory_mod.recompute_panel_groups()

    assert result["total"] == 3
    assert result["changed"] == 2
    assert result["counts"]["screens"] == 1
    assert result["counts"]["rostov"] == 1
    assert result["counts"]["cities"] == 1

    written = [query for query in cursor.queries if "SET panel_group" in query[0]]
    assert len(written) == 1
    assert written[0][1] == [("rostov", 2), ("cities", 3)]


def test_recompute_dry_run_does_not_write(monkeypatch):
    cursor = _patch(
        monkeypatch,
        directory_mod,
        _Cursor(responses=[[(1, "other", "Таганрог", "Щит", None)]]),
    )

    result = directory_mod.recompute_panel_groups(dry_run=True)

    assert result["changed"] == 1
    assert result["dry_run"] is True
    assert not [query for query in cursor.queries if "panel_group = %s" in query[0]]


# ---- запись при разборе XLS ----


def _import_cursor(existing=None):
    return _Cursor(responses=[existing] if existing is not None else [])


def test_import_writes_the_group_for_a_new_address(monkeypatch):
    cursor = _patch(monkeypatch, directory_mod, _import_cursor())

    directory_mod.import_addresses(
        [
            {
                "legal_address": "ООО «Тест»",
                "simple_address": "Тест",
                "format": "Щит",
                "city": "Ростов-на-Дону",
            }
        ]
    )

    insert = next(query for query in cursor.queries if "INSERT INTO public.address_directory" in query[0])
    assert "panel_group" in insert[0]
    # Щит в Ростове — «Р-н-Д 6х3».
    assert insert[1][-1] == "rostov"


def test_import_recomputes_the_group_of_an_existing_address(monkeypatch):
    cursor = _patch(
        monkeypatch,
        directory_mod,
        _import_cursor(existing=(5, "", "ООО «Тест»", "", "", "other", "cities")),
    )

    directory_mod.import_addresses(
        [
            {
                "legal_address": "ООО «Тест»",
                "format": "Щит",
                "city": "Ростов-на-Дону",
            }
        ]
    )

    written = [query for query in cursor.queries if "SET panel_group" in query[0]]
    assert written and written[0][1] == ("rostov", 5)


def test_import_does_not_rewrite_an_equal_group(monkeypatch):
    cursor = _patch(
        monkeypatch,
        directory_mod,
        _import_cursor(existing=(5, "", "ООО «Тест»", "Щит", "Таганрог", "other", "cities")),
    )

    directory_mod.import_addresses([{"legal_address": "ООО «Тест»"}])

    assert not [query for query in cursor.queries if "SET panel_group" in query[0]]


# ---- фильтр в SQL ----


def test_panel_filters_by_group_before_any_limit(monkeypatch):
    cursor = _patch(monkeypatch, repository, _Cursor(responses=[[], (0, 0), []]))

    repository.list_addresses(group="roads")

    sql, params = cursor.queries[0]
    assert "d.panel_group = %s" in sql
    # Список адресов отдаётся целиком: усечение прятало адреса от панели.
    # (LIMIT внутри CTE с последним вердиктом не считается — он про другое.)
    assert "LIMIT %s" not in sql
    assert params == ["roads"]


def test_panel_keeps_the_parameters_in_query_order(monkeypatch):
    cursor = _patch(monkeypatch, repository, _Cursor(responses=[[], (0, 0), []]))

    repository.list_addresses(
        group="roads",
        clients=["Клиент"],
        date_from="2026-10-01",
        limit=10,
    )

    sql, params = cursor.queries[0]
    # Плейсхолдеры идут по тексту: клиенты → период → закладка → предел.
    assert sql.index("ca.canonical") < sql.index("e.created_at")
    assert sql.index("e.created_at") < sql.index("d.panel_group")
    assert sql.index("d.panel_group") < sql.rindex("LIMIT %s")
    assert params == ["Клиент", "Клиент", "2026-10-01", "roads", 10]


def test_ids_for_tab_are_taken_from_the_stored_group(monkeypatch):
    cursor = _patch(monkeypatch, directory_mod, _Cursor(responses=[[(7,), (9,)]]))

    assert directory_mod.address_ids_for_tab("rows") == [7, 9]
    sql, params = cursor.queries[0]
    assert "WHERE active AND panel_group = %s" in sql
    assert params == ("rows",)


def test_the_panel_route_asks_for_the_group(monkeypatch):
    seen: dict = {}

    def fake_list(**kwargs):
        seen.update(kwargs)
        return []

    monkeypatch.setattr(routes.repository, "list_addresses", fake_list)
    monkeypatch.setattr(routes.repository, "collection_panel_filter", lambda _ids: (None, []))

    assert routes.list_addresses(
        limit=None,
        date_from=None,
        date_to=None,
        date_mode="upload",
        client=None,
        group="small",
    ) == {"items": []}

    assert seen["group"] == "small"
    assert seen["limit"] is None


# ---- «Нераспознанные» (тестовый режим администратора) ----


def test_unresolved_filter_requires_plate_to_confirm_the_photo_address():
    sql = repository._unresolved_filter_sql("t.addr_fp")

    # Низкая уверенность + только номера, принадлежащие назначенному адресу.
    # Источник номера — photo_plate (один лучший DONE-номер на фото), а не
    # произвольный регион.
    assert "c.score" in sql
    assert "btrim(COALESCE(d.number, '')) = pp.plate_number" in sql
    assert "d.address_id = COALESCE(" in sql
    assert "photo_address_overrides" in sql
    assert "hybrid_results" in sql
    assert "photo_plate" in sql


def test_unresolved_bucket_counts_reasons(monkeypatch):
    cursor = _patch(
        monkeypatch,
        repository,
        _Cursor(
            responses=[
                [],
                (0, 0),
                [("no_number", 3, 2), ("number_mismatch", 1, 1)],
                [],
            ]
        ),
    )

    items = repository.list_addresses(include_unresolved=True)

    bucket = next(
        item for item in items
        if item.get("unresolved") and not item.get("unresolved_reason")
    )
    assert bucket["address"] == "addr:unresolved"
    assert bucket["count"] == 4
    assert bucket["period_count"] == 3

    # Подкорзины по причинам: пустые причины не показываются.
    subs = {
        item["unresolved_reason"]: item
        for item in items
        if item.get("unresolved_reason")
    }
    assert set(subs) == {"no_number", "number_mismatch"}
    assert subs["no_number"]["address"] == "addr:unresolved:no_number"
    assert subs["no_number"]["parent"] == "addr:unresolved"
    assert subs["no_number"]["count"] == 3
    assert subs["no_number"]["period_count"] == 2
    assert subs["number_mismatch"]["count"] == 1

    reasons_sql, params = cursor.queries[2]
    assert "plate_pool" in reasons_sql
    assert params[-1] == repository.UNRESOLVED_LOW_CONFIDENCE


def test_unresolved_bucket_is_hidden_by_default(monkeypatch):
    _patch(monkeypatch, repository, _Cursor(responses=[[], (0, 0), []]))

    items = repository.list_addresses()

    assert not [item for item in items if item.get("unresolved")]


def test_panel_route_passes_the_unresolved_flag(monkeypatch):
    seen: dict = {}

    def fake_list(**kwargs):
        seen.update(kwargs)
        return []

    monkeypatch.setattr(routes.repository, "list_addresses", fake_list)
    monkeypatch.setattr(routes.repository, "collection_panel_filter", lambda _ids: (None, []))
    monkeypatch.setattr(routes.cache, "cached", lambda _key, load: load())
    monkeypatch.setenv("SCENE_AUTH_REQUIRED", "0")

    routes.list_addresses(
        limit=None,
        date_from=None,
        date_to=None,
        date_mode="upload",
        client=None,
        group=None,
        collection_id=None,
        include_unresolved=True,
        request=None,
    )

    assert seen["include_unresolved"] is True


def test_unresolved_reason_filter_adds_its_own_predicate():
    base = repository._unresolved_filter_sql("t.addr_fp")
    mismatch = repository._unresolved_filter_sql("t.addr_fp", reason="number_mismatch")
    no_number = repository._unresolved_filter_sql("t.addr_fp", reason="no_number")

    assert "photo_plate" in mismatch
    assert "pp.plate_number" in mismatch
    assert mismatch.count("EXISTS") > base.count("EXISTS")
    assert "NOT EXISTS (SELECT 1 FROM public.photo_plate" in no_number
