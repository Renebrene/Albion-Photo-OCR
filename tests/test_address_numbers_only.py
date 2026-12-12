"""Numbers-only address import: only `number`, never names or panel structure."""

from __future__ import annotations

import os

import pytest

from app.api import directory as directory_mod

PREFIX = "ТЕСТ-ТОЛЬКО-НОМЕР "

# ----------------------------- pure matching -----------------------------


def _row(
    address_id: int,
    legal: str,
    *,
    simple: str = "",
    number: str = "",
    value_format: str = "Щит",
    panel_group: str = "rostov",
    scope: str = "other",
):
    """Строка в порядке `_find_existing_address`, который ждёт directory."""

    return (
        address_id,  # address_id
        simple,  # simple_address
        legal,  # legal_address
        number or None,  # number
        value_format,  # format
        "",  # city
        scope,  # scope
        panel_group,  # panel_group
    )


def test_match_prefers_confident_name_and_keeps_sides_and_surfaces_together():
    groups = directory_mod._num_match_build_groups(
        [
            _row(1, "Космонавтов пр-кт 15, A"),
            _row(2, "Космонавтов пр-кт 15, B"),
            _row(3, "Космонавтов пр-кт 15-17, A"),
        ]
    )

    match = directory_mod._num_match_construction(
        "Космонавтов пр-кт 15", "", groups
    )

    assert match["accepted"] is True
    matched_ids = sorted(row[0] for row in match["group"]["rows"])
    assert matched_ids == [1, 2]


def test_match_reports_ambiguous_and_unmatched_without_guessing():
    groups = directory_mod._num_match_build_groups(
        [
            _row(1, "Малиновского ул. 25 (на разделительной слева), A"),
            _row(2, "Малиновского ул. 25 (на разделительной справа), A"),
        ]
    )

    ambiguous = directory_mod._num_match_construction(
        "Малиновского ул. 25", "", groups
    )
    unmatched = directory_mod._num_match_construction(
        "Несуществующая ул. 99", "", groups
    )

    assert ambiguous["accepted"] is False
    assert unmatched["accepted"] is False
    assert unmatched["reason"] in {"unmatched", "ambiguous"}


def test_number_cell_normalization_is_digits_only():
    assert directory_mod.normalize_plate_number("8463 М") == "8463"
    assert directory_mod.normalize_plate_number("Разр. № 2683 М") == "2683"
    assert directory_mod.normalize_plate_number("12/34") == "1234"


# ------------------------------- database -------------------------------


def _db_available() -> bool:
    if not os.getenv("INGEST_DB_PASSWORD"):
        return False

    try:
        from app.ingest.database import get_connection

        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("select to_regclass('public.address_directory')")
                return cur.fetchone()[0] is not None
    except Exception:
        return False


requires_directory = pytest.mark.skipif(
    not _db_available(),
    reason="schema/022 (address_directory) is not applied",
)


@pytest.fixture
def cleanup_numbers_only():
    yield

    from app.ingest.database import get_connection

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM public.address_directory WHERE legal_address LIKE %s",
                (PREFIX + "%",),
            )


def _insert_construction(panel_group: str = "rostov", scope: str = "other") -> list[int]:
    from app.ingest.database import get_connection

    ids = []

    with get_connection() as conn:
        with conn.cursor() as cur:
            for side in ("A", "B"):
                cur.execute(
                    """
                    INSERT INTO public.address_directory
                        (legal_address, simple_address, number, format, city,
                         scope, panel_group, active)
                    VALUES (%s, %s, '', 'Щит', 'ТЕСТ-ГОРОД', %s, %s, true)
                    RETURNING address_id
                    """,
                    (
                        PREFIX + f"Мира ул. 1, {side}",
                        f"Мира 1 {side}",
                        scope,
                        panel_group,
                    ),
                )
                ids.append(cur.fetchone()[0])

    return ids


def _snapshot(address_ids: list[int]) -> dict[int, dict]:
    from app.ingest.database import get_connection

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT address_id, legal_address, simple_address, number,
                       format, city, scope, panel_group
                FROM public.address_directory
                WHERE address_id = ANY(%s)
                ORDER BY address_id
                """,
                (address_ids,),
            )
            rows = cur.fetchall()

    return {
        row[0]: {
            "legal_address": row[1],
            "simple_address": row[2],
            "number": row[3],
            "format": row[4],
            "city": row[5],
            "scope": row[6],
            "panel_group": row[7],
        }
        for row in rows
    }


@requires_directory
def test_numbers_only_dry_run_and_apply_update_only_number(cleanup_numbers_only):
    address_ids = _insert_construction()
    before = _snapshot(address_ids)
    item = {
        "legal_address": PREFIX + "Мира ул. 1",
        "simple_address": "совершенно другое alias, не сохранять",
        "number": "1234 М",
        "format": "Пилон",
        "city": "НЕ ПИСАТЬ",
    }

    preview = directory_mod.import_addresses(
        [item],
        numbers_only=True,
        dry_run=True,
        scope="other",
        allow_create=False,
    )

    assert preview["created"] == 0
    assert preview["renamed"] == 0
    assert preview["numbers_only"] is True
    assert preview["updated"] == len(address_ids)
    assert preview["preview"][0]["number_after"] == "1234"
    assert _snapshot(address_ids) == before

    result = directory_mod.import_addresses(
        [item],
        numbers_only=True,
        dry_run=False,
        scope="other",
        allow_create=False,
    )

    assert result["created"] == 0
    assert result["renamed"] == 0
    assert result["updated"] == len(address_ids)
    assert result["unmatched"] == 0
    assert result["ambiguous"] == 0

    after = _snapshot(address_ids)

    for address_id in address_ids:
        assert after[address_id]["number"] == "1234"
        for field in (
            "legal_address",
            "simple_address",
            "format",
            "city",
            "scope",
            "panel_group",
        ):
            assert after[address_id][field] == before[address_id][field]


@requires_directory
def test_numbers_only_conflict_writes_nothing_and_unmatched_creates_nothing(
    cleanup_numbers_only,
):
    address_ids = _insert_construction()
    before = _snapshot(address_ids)
    query_address = PREFIX + "Мира ул. 1"

    conflict = directory_mod.import_addresses(
        [
            {"legal_address": query_address, "simple_address": "", "number": "1111"},
            {"legal_address": query_address, "simple_address": "", "number": "2222"},
        ],
        numbers_only=True,
        dry_run=False,
        scope="other",
        allow_create=False,
    )

    assert conflict["created"] == 0
    assert conflict["updated"] == 0
    assert conflict["conflicts"] >= 1
    assert _snapshot(address_ids) == before

    count_before = len(_snapshot(address_ids))
    unmatched = directory_mod.import_addresses(
        [
            {
                "legal_address": PREFIX + "Нет такого адреса, 999",
                "simple_address": "",
                "number": "3333",
            }
        ],
        numbers_only=True,
        dry_run=False,
        scope="other",
        allow_create=False,
    )

    assert unmatched["created"] == 0
    assert unmatched["updated"] == 0
    assert unmatched["unmatched"] == 1
    assert len(_snapshot(address_ids)) == count_before


@requires_directory
def test_numbers_only_matches_screens_but_never_overwrites_them(cleanup_numbers_only):
    address_ids = _insert_construction(panel_group="screens", scope="screens")

    from app.ingest.database import get_connection

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE public.address_directory SET number = '7777', format = 'Видеоэкран' WHERE address_id = ANY(%s)",
                (address_ids,),
            )

    before = _snapshot(address_ids)
    result = directory_mod.import_addresses(
        [
            {
                "legal_address": PREFIX + "Мира ул. 1",
                "simple_address": "",
                "number": "1234",
            }
        ],
        numbers_only=True,
        dry_run=False,
        scope="other",
        allow_create=False,
    )

    assert result["created"] == 0
    assert result["updated"] == 0
    assert result["protected_screens"] == 1
    assert result["unmatched"] == 0
    assert _snapshot(address_ids) == before


@requires_directory
def test_numbers_only_rejects_screens_and_other_scopes(cleanup_numbers_only):
    with pytest.raises(directory_mod.DirectoryError):
        directory_mod.import_addresses(
            [],
            numbers_only=True,
            scope="screens",
            allow_create=False,
        )
