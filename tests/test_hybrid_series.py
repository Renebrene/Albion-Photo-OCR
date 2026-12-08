"""Series consensus by capture time and source folder."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from app.hybrid.series import plate_series_corrections, series_consensus


def _frame(photo_id: str, seconds: int, final: str | None, folder: str = "/photos/1"):
    return SimpleNamespace(
        photo_id=photo_id,
        taken_at=datetime(2026, 9, 1, 12, 0, 0) + timedelta(seconds=seconds),
        source_dir=folder,
        previous_final_id=final,
    )


def test_four_frame_series_outvotes_one_outlier():
    items = [
        _frame("a", 0, "zorge"),
        _frame("b", 4, "zorge"),
        _frame("c", 8, "zorge"),
        _frame("d", 9, "other"),
    ]

    assert series_consensus(items) == {"d": "zorge"}


def test_two_frames_are_not_a_series():
    items = [_frame("a", 0, "zorge"), _frame("b", 5, "other")]

    assert series_consensus(items) == {}


def test_different_folders_are_not_a_series():
    items = [
        _frame("a", 0, "zorge", "/photos/1"),
        _frame("b", 5, "other", "/photos/2"),
        _frame("c", 9, "other", "/photos/2"),
    ]

    assert series_consensus(items) == {}


def test_large_time_gap_breaks_the_series():
    items = [
        _frame("a", 0, "zorge"),
        _frame("b", 11, "other"),
        _frame("c", 12, "other"),
    ]

    assert series_consensus(items) == {}


def test_frames_without_previous_verdict_do_not_vote():
    items = [
        _frame("a", 0, None),
        _frame("b", 5, "zorge"),
        _frame("c", 9, "other"),
    ]

    assert series_consensus(items) == {}


def _plate_frame(photo_id: str, seconds: int, final: str | None, plate: str = "2683"):
    return SimpleNamespace(
        photo_id=photo_id,
        taken_at=datetime(2026, 9, 1, 12, 0, 0) + timedelta(seconds=seconds),
        source_dir="/photos/1",
        previous_final_id=final,
        plate_number=plate,
    )


def test_plate_series_ignores_time_gap():
    """Одна табличка — одна серия, даже если кадры сняты с паузой."""

    items = [
        _plate_frame("a", 0, "zorge"),
        _plate_frame("b", 3600, "zorge"),
        _plate_frame("c", 7200, "zorge"),
        _plate_frame("d", 10800, "other"),
    ]

    assert series_consensus(items) == {"d": "zorge"}


def test_plate_series_corrects_outlier_with_previous_verdict():
    items = [
        _plate_frame("a", 0, "zorge"),
        _plate_frame("b", 30, "zorge"),
        _plate_frame("c", 60, "zorge"),
        _plate_frame("d", 90, "other"),
    ]

    assert series_consensus(items) == {"d": "zorge"}


def _plate_at(
    photo_id: str,
    seconds: int,
    final: str | None,
    plate: str,
    folder: str = "/photos/burst",
    dino: str | None = None,
):
    return SimpleNamespace(
        photo_id=photo_id,
        taken_at=datetime(2026, 9, 1, 12, 0, 0) + timedelta(seconds=seconds),
        source_dir=folder,
        previous_final_id=final,
        plate_number=plate,
        dino_best_id=dino,
    )


def test_misread_plate_falls_back_to_the_folder_series():
    """Один кадр серии прочитал 18 вместо 48: исправляем по соседям из папки."""

    items = [
        _plate_at("a", 0, "zorge", "48"),
        _plate_at("b", 7, "other", "18"),
        _plate_at("c", 8, "zorge", "48"),
        _plate_at("d", 9, "zorge", "48"),
    ]

    assert series_consensus(items) == {"b": "zorge"}


def test_folder_fallback_does_not_override_a_full_plate_group():
    """Полная группа по номеру решает сама: запасное голосование не вмешивается."""

    items = [
        _plate_at("a", 0, "plate_side", "48"),
        _plate_at("b", 1, "plate_side", "48"),
        _plate_at("c", 2, "plate_side", "48"),
        _plate_at("d", 3, "folder_side", "18"),
    ]

    # Группа по 18 мала (1 голос), но в папке 3 из 4 голосов за plate_side:
    # одиночный кадр получает согласие папки.
    assert series_consensus(items) == {"d": "plate_side"}


def test_folder_fallback_keeps_the_plate_winner():
    items = [
        _plate_at("a", 0, "plate_side", "48"),
        _plate_at("b", 1, "plate_side", "48"),
        _plate_at("c", 2, "plate_side", "48"),
    ]

    assert series_consensus(items) == {}


def test_folder_fallback_uses_the_dino_series_when_hybrid_has_none():
    """Нет прошлых вердиктов Hybrid: сравниваем серию DINO."""

    items = [
        _plate_at("a", 0, None, "48", dino="x"),
        _plate_at("b", 1, None, "48", dino="x"),
        _plate_at("c", 2, None, "48", dino="x"),
        _plate_at("d", 3, None, "18", dino="y"),
    ]

    consensus = series_consensus(items)

    # Выбившийся кадр исправлен, у остальных серия совпадает с их DINO.
    assert consensus.get("d") == "x"
    assert set(consensus.values()) == {"x"}


def test_folder_fallback_ignores_conflicting_series():
    """Hybrid и DINO расходятся — серия неоднозначна, ничего не меняем."""

    items = [
        _plate_at("a", 0, "hybrid_x", "48", dino="dino_y"),
        _plate_at("b", 1, "hybrid_x", "48", dino="dino_y"),
        _plate_at("c", 2, "hybrid_x", "48", dino="dino_y"),
        _plate_at("d", 3, "other", "18", dino="other"),
    ]

    assert series_consensus(items) == {}


def test_folder_fallback_accepts_agreeing_series():
    items = [
        _plate_at("a", 0, "same", "48", dino="same"),
        _plate_at("b", 1, "same", "48", dino="same"),
        _plate_at("c", 2, "same", "48", dino="same"),
        _plate_at("d", 3, "other", "18", dino="other"),
    ]

    assert series_consensus(items) == {"d": "same"}


def _plate_correction_frame(photo_id: str, seconds: int, plate: str, owners: tuple[int, ...]):
    return SimpleNamespace(
        photo_id=photo_id,
        taken_at=datetime(2026, 9, 1, 12, 0, 0) + timedelta(seconds=seconds),
        source_dir="/photos/burst",
        previous_final_id="zorge",
        plate_number=plate,
        plate_address_ids=owners,
    )


def test_plate_series_does_not_correct_shared_number_between_two_owners():
    """Общий номер двух сторон щита (owner_ids > 1) не перетираем серией."""

    items = [
        _plate_correction_frame("a", 0, "48", (1,)),
        _plate_correction_frame("b", 1, "48", (1,)),
        _plate_correction_frame("c", 2, "48", (1,)),
        _plate_correction_frame("d", 3, "99", (2, 3)),
    ]

    assert plate_series_corrections(items) == {}


def test_plate_series_corrects_unknown_owner_plate_noise():
    """OCR-шум без владельца (owner_ids пусто) исправляем по серии."""

    items = [
        _plate_correction_frame("a", 0, "48", (1,)),
        _plate_correction_frame("b", 1, "48", (1,)),
        _plate_correction_frame("c", 2, "48", (1,)),
        _plate_correction_frame("d", 3, "99", ()),
    ]

    assert plate_series_corrections(items) == {"d": "48"}


def test_plate_series_does_not_correct_registered_plate_without_owner():
    """Зарегистрированный номер (8875 → «Стачки 190 Б») не перетираем серией.

    Было: серия исправляла корректный read (8875) на выбившийся номер (3245,
    «Зорге / Стачки») — неправильная логика, «это быть не должно».
    """

    items = [
        _plate_correction_frame("a", 0, "3245", (211,)),
        _plate_correction_frame("b", 1, "3245", (211,)),
        _plate_correction_frame("c", 2, "3245", (211,)),
        _plate_correction_frame("d", 3, "8875", ()),
    ]

    assert plate_series_corrections(items, known_plates={"8875", "3245"}) == {}
