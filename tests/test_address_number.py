"""
Номер конструкции в справочнике адресов (schema/064).

Чистые тесты разбора XLS и нормализации идут без БД; тесты импорта/маппинга
пропускаются, если PostgreSQL не настроен, и убирают созданные адреса.
"""

from __future__ import annotations

import io
import os

import pytest
from openpyxl import Workbook

from app.api import directory as directory_mod
from app.billboard import database as billboard_db

PREFIX = "ТЕСТ-НОМЕР "


def _db_available() -> bool:
    if not os.getenv("INGEST_DB_PASSWORD"):
        return False

    try:
        from app.ingest.database import get_connection

        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("select to_regclass('public.address_directory')")
                if cur.fetchone()[0] is None:
                    return False
                cur.execute(
                    "select 1 from information_schema.columns "
                    "where table_name = 'address_directory' and column_name = 'number'"
                )
                return cur.fetchone() is not None
    except Exception:
        return False


requires_number_column = pytest.mark.skipif(
    not _db_available(),
    reason="schema/064 (address_directory.number) is not applied",
)


def _xlsx(rows: list[list[str]]) -> bytes:
    workbook = Workbook()
    sheet = workbook.active

    for row in rows:
        sheet.append(row)

    buffer = io.BytesIO()
    workbook.save(buffer)

    return buffer.getvalue()


@pytest.fixture
def cleanup_number_addresses():
    yield

    from app.ingest.database import get_connection

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM public.address_directory WHERE legal_address LIKE %s",
                (PREFIX + "%",),
            )


# ---- pure parsing ----


def test_number_normalization_keeps_digits_only():
    assert directory_mod.normalize_plate_number("Разр. № 2683 М") == "2683"
    assert directory_mod.normalize_plate_number("№ 61-21-002-2025") == "61210022025"
    assert directory_mod.normalize_plate_number(None) == ""


def test_xlsx_number_column_is_parsed():
    content = _xlsx(
        [
            ["Юридический адрес", "Номер конструкции"],
            ["ООО «Ромашка», ул. Мира, 1", "Разр. № 2683 М"],
            ["ООО «Тюльпан», ул. Садовая, 7", ""],
        ]
    )

    items = directory_mod.parse_address_table(content, "адреса.xlsx")

    assert items[0]["number"] == "2683"
    assert "number" not in items[1]


def test_permit_header_is_recognised():
    content = _xlsx(
        [
            ["Наименование", "Разр. №"],
            ["ООО «Ромашка», ул. Мира, 1", "2684"],
        ]
    )

    items = directory_mod.parse_address_table(content, "разрешения.xlsx")

    assert items == [
        {
            "legal_address": "ООО «Ромашка», ул. Мира, 1",
            "simple_address": "",
            "number": "2684",
        }
    ]


# ---- import and matching (database) ----


@requires_number_column
def test_import_stores_and_updates_number(cleanup_number_addresses):
    legal = PREFIX + "ул. Мира, 1"

    first = directory_mod.import_addresses(
        [{"legal_address": legal, "simple_address": "Мира 1", "number": "2683"}]
    )

    assert first["created"] == 1

    stored = next(
        item for item in directory_mod.list_addresses() if item["legal_address"] == legal
    )
    assert stored["number"] == "2683"

    # Пустая ячейка номера не стирает уже записанный.
    directory_mod.import_addresses(
        [{"legal_address": legal, "simple_address": "Мира 1", "number": ""}]
    )

    stored = next(
        item for item in directory_mod.list_addresses() if item["legal_address"] == legal
    )
    assert stored["number"] == "2683"


@requires_number_column
def test_import_matches_by_alias_and_number(cleanup_number_addresses):
    legal = PREFIX + "ул. Садовая, 7"

    directory_mod.import_addresses(
        [{"legal_address": legal, "simple_address": "Садовая 7", "number": "2700"}]
    )

    # То же название с другим написанием — находится по alias.
    alias_result = directory_mod.import_addresses(
        [{"legal_address": "", "simple_address": "Садовая 7", "number": "2700"}]
    )

    assert alias_result["created"] == 0

    # Номер совпал, название другое — это тот же адрес, а не дубль.
    number_result = directory_mod.import_addresses(
        [{"legal_address": PREFIX + "Садовая, 7 (дубль)", "number": "2700"}]
    )

    assert number_result["created"] == 0

    matches = [
        item
        for item in directory_mod.list_addresses()
        if item["legal_address"] == legal
    ]
    assert len(matches) == 1


@requires_number_column
def test_number_only_row_does_not_create_nameless_address(cleanup_number_addresses):
    result = directory_mod.import_addresses([{"number": "9999"}])

    assert result["created"] == 0
    assert result["skipped"] == 1


@requires_number_column
def test_map_number_to_address_respects_pool_and_ambiguity(cleanup_number_addresses):
    first = directory_mod.create_address(
        legal_address=PREFIX + "Номер один",
        simple_address="Номер 1",
        number="2683",
    )
    second = directory_mod.create_address(
        legal_address=PREFIX + "Номер два",
        simple_address="Номер 2",
        number="2684",
    )
    directory_mod.create_address(
        legal_address=PREFIX + "Дубль номера",
        simple_address="Дубль",
        number="2683",
    )

    # Пул ограничивает поиск: 2683 есть у двух адресов, но в пуле — один.
    assert (
        billboard_db.map_number_to_address("2683", [first["address_id"]])
        == first["address_id"]
    )
    assert (
        billboard_db.map_number_to_address("2684", [first["address_id"]])
        is None
    )
    assert (
        billboard_db.map_number_to_address("2683", [first["address_id"], second["address_id"]])
        == first["address_id"]
    )


@requires_number_column
def test_numbering_override_does_not_replace_manual(
    cleanup_number_addresses, sample_photo
):
    address = directory_mod.create_address(
        legal_address=PREFIX + "Override",
        simple_address="Override",
        number="3000",
    )

    assert billboard_db.set_numbering_override(sample_photo, address["address_id"])
    # Повторная автоматика перепривязывает только свою строку (`numbering`).
    assert billboard_db.set_numbering_override(sample_photo, address["address_id"])
    # Ручная правка не перетирается автоматикой.
    from app.ingest.database import get_connection

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE public.photo_address_overrides SET source = 'manual' "
                "WHERE photo_id = %s",
                (sample_photo,),
            )
    assert not billboard_db.set_numbering_override(sample_photo, address["address_id"])
