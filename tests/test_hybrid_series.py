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


def _named_frame(
    photo_id: str,
    seconds: int,
    final: str | None,
    filename: str,
    folder: str = "/photos/14,12",
    plate: str | None = None,
):
    return SimpleNamespace(
        photo_id=photo_id,
        taken_at=datetime(2026, 12, 14, 14, 0, 0) + timedelta(seconds=seconds),
        source_dir=folder,
        filename=filename,
        previous_final_id=final,
        plate_number=plate,
    )


def test_filename_family_series_survives_a_long_pause():
    """Адресное имя + дата: пауза 49 с внутри серии её не рвёт.

    Серия «нагибина_19_Б» (14.12): кадры 001–007 и 008–011 разделены
    паузой 49 с — раньше это рвало серию, и кадры без таблички (008/010/011)
    оставались с неверным финалом.
    """

    items = [
        _named_frame("a", 0, "zorge", "нагибина_19_Б_007.JPG", plate="7925"),
        _named_frame("b", 49, "other", "нагибина_19_Б_008.JPG"),
        _named_frame("c", 50, "zorge", "нагибина_19_Б_009.JPG", plate="7925"),
        _named_frame("d", 51, "zorge", "нагибина_19_Б_010.JPG"),
        _named_frame("e", 52, "zorge", "нагибина_19_Б_011.JPG"),
    ]

    # Пауза не делит: консенсус зорге видит всю серию (4 из 5).
    assert series_consensus(items) == {"b": "zorge"}


def test_filename_family_unifies_naming_styles():
    """«нагибина_19_Б_008» и «Нагибина 19 Б (10)» — один адресный ряд."""

    items = [
        _named_frame("a", 0, "zorge", "нагибина_19_Б_008.JPG", plate="7925"),
        _named_frame("b", 1, "zorge", "Нагибина 19 Б (10).JPG", plate="7925"),
        _named_frame("c", 2, "zorge", "нагибина_19_Б_011.JPG"),
        _named_frame("d", 3, "other", "Нагибина 19 Б (11).JPG"),
    ]

    # Три «зорге» из четырёх (0.75) — кадр d исправляется, несмотря на
    # разный стиль записи имени в одной серии.
    assert series_consensus(items) == {"d": "zorge"}


def test_filename_family_separates_addresses_in_one_folder():
    """В одной папке в одно время — разные адресные ряды, не одна серия."""

    items = [
        _named_frame("a", 0, "zorge", "нагибина_19_Б_001.JPG", plate="7925"),
        _named_frame("b", 1, "zorge", "нагибина_19_Б_002.JPG", plate="7925"),
        _named_frame("c", 2, "zorge", "нагибина_19_Б_003.JPG", plate="7925"),
        _named_frame("d", 3, "other", "нагибина_19_А_004.JPG"),
    ]

    assert series_consensus(items) == {}


def test_filename_family_separates_dates():
    """Один и тот же адрес в разные дни — разные серии."""

    items = [
        _named_frame("a", 0, "zorge", "нагибина_19_Б_001.JPG", plate="7925"),
        _named_frame("b", 1, "zorge", "нагибина_19_Б_002.JPG", plate="7925"),
        _named_frame("c", 2, "other", "нагибина_19_Б_003.JPG"),
    ]
    # Тот же «день», но кадр c снят на следующие сутки.
    items[2] = SimpleNamespace(
        **{
            **items[2].__dict__,
            "taken_at": items[2].taken_at + timedelta(days=1),
        }
    )

    assert series_consensus(items) == {}


def test_camera_names_keep_the_folder_gap_behaviour():
    """«IMG_6655» vs «DSC_0123» в одной папке — разные серии (разные
    камеры), но серия такой камеры по-прежнему рвётся паузой > 10 с."""

    items = [
        _named_frame("a", 0, "zorge", "IMG_6655.JPG"),
        _named_frame("b", 5, "zorge", "IMG_6656.JPG"),
        _named_frame("c", 40, "other", "IMG_6657.JPG"),
        _named_frame("d", 6, "other", "DSC_0123.JPG"),
    ]

    # IMG: пауза 35 с рвёт; DSC — отдельная серия вовсе.
    assert series_consensus(items) == {}


def test_camera_names_same_second_different_camines_do_not_mix():
    """Кадры разных камер в одну секунду не голосуют друг за друга.

    Серия считается внутри каждой камеры: «IMG_…» и «DSC_…» в одной папке
    в одно время — разные серии (ориентир — дата/время, имя лишь различает
    камеры).
    """

    items = [
        _named_frame("a", 0, "zorge", "IMG_6655.JPG"),
        _named_frame("b", 0, "zorge", "IMG_6656.JPG"),
        _named_frame("c", 1, "zorge", "IMG_6657.JPG"),
        _named_frame("d", 0, "zorge", "DSC_0123.JPG"),
        _named_frame("e", 0, "zorge", "DSC_0124.JPG"),
        _named_frame("f", 0, "zorge", "DSC_0125.JPG"),
        _named_frame("g", 1, "other", "DSC_0126.JPG"),
    ]

    # Консенсус работает внутри каждой камеры: g исправляется голосами
    # DSC-кадров (3 из 4), а IMG-серия остаётся нетронутой.
    assert series_consensus(items) == {"g": "zorge"}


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


def test_same_burst_requires_same_folder_date_and_close_time():
    a = _frame("a", 0, "x", "/p/17.12")
    b = _frame("b", 9, "y", "/p/17.12")
    far = _frame("c", 20, "y", "/p/17.12")
    other_folder = _frame("d", 1, "y", "/p/28,12")
    other_day = SimpleNamespace(
        **{**a.__dict__, "photo_id": "e", "taken_at": a.taken_at + timedelta(days=1)}
    )
    no_time = SimpleNamespace(photo_id="f", taken_at=None, source_dir="/p/17.12")
    no_time_other_folder = SimpleNamespace(
        photo_id="g", taken_at=None, source_dir="/p/28,12"
    )

    from app.hybrid.series import same_burst

    assert same_burst(a, b) is True
    assert same_burst(a, far) is False
    assert same_burst(a, other_folder) is False
    assert same_burst(a, other_day) is False
    # Unknown boundaries keep positional behavior.
    assert same_burst(a, no_time) is True
    # Но известные разные папки — не один burst даже без даты.
    assert same_burst(a, no_time_other_folder) is False


def test_series_consensus_allows_two_to_one_small_series():
    items = [
        _frame("a", 0, "zorge"),
        _frame("b", 4, "zorge"),
        _frame("c", 8, "other"),
    ]

    assert series_consensus(items) == {"c": "zorge"}


def test_plate_series_corrections_does_not_overwrite_single_owner_minority():
    """2:1 majority is recognized, but a single-owner minority is not overwritten."""
    items = [
        _plate_correction_frame("a", 0, "48", (1,)),
        _plate_correction_frame("b", 1, "48", (1,)),
        _plate_correction_frame("c", 2, "99", (2,)),
    ]

    assert plate_series_corrections(items) == {}


def test_plate_series_corrections_transfers_number_inside_burst():
    """Кадр без номера в одном burst-е получает номер согласованного соседа."""

    def item(photo_id, seconds, plate, owners):
        return SimpleNamespace(
            photo_id=photo_id,
            taken_at=datetime(2026, 9, 1, 12, 0, 0) + timedelta(seconds=seconds),
            source_dir="/photos/burst",
            previous_final_id=None,
            plate_number=plate,
            plate_address_ids=owners,
        )

    items = [
        item("9708", 0, "4154", (199,)),
        item("9709", 0, None, ()),
        item("9710", 21, "123456", ()),
        item("9711", 21, "4154", (199,)),
        item("9712", 22, "4154", (199,)),
        item("9713", 22, "4154", (199,)),
    ]

    # 9709 получает 4154 от 9708 (тот же burst, 0 с).
    # 9710 (ошибочный 123456, без владельца) исправляется по большинству burst-а.
    assert plate_series_corrections(items) == {"9709": "4154", "9710": "4154"}


def test_plate_series_corrections_does_not_transfer_across_bursts():
    def item(photo_id, seconds, plate, owners):
        return SimpleNamespace(
            photo_id=photo_id,
            taken_at=datetime(2026, 9, 1, 12, 0, 0) + timedelta(seconds=seconds),
            source_dir="/photos/burst",
            previous_final_id=None,
            plate_number=plate,
            plate_address_ids=owners,
        )

    items = [
        item("a", 0, "22", (203,)),
        item("b", 30, None, ()),  # другой burst
    ]

    assert plate_series_corrections(items) == {}


def test_filename_family_breaks_on_long_gap():
    """Большой разрыв (5 минут) рвёт адресную серию: номер не переносится."""

    items = [
        _named_frame("a", 0, "zorge", "Таганрогская 157 (1).JPG", plate="11530"),
        _named_frame("b", 1, "zorge", "Таганрогская 157 (2).JPG", plate="11530"),
        _named_frame("c", 2, "zorge", "Таганрогская 157 (3).JPG", plate="11530"),
        _named_frame("d", 300, "other", "Таганрогская 157 (24).JPG"),
    ]

    assert series_consensus(items) == {}
    assert plate_series_corrections(items) == {}


def test_filename_family_keeps_short_pause_within_limit():
    """Пауза 49 с (как «нагибина_19_Б») всё ещё внутри одной серии."""

    items = [
        _named_frame("a", 0, "zorge", "нагибина_19_Б_007.JPG", plate="7925"),
        _named_frame("b", 49, "other", "нагибина_19_Б_008.JPG"),
    ]

    # Без номера у b, но серия из 2 голосов не консенсус; проверим перенос
    # номера по короткой паузе на трёх кадрах.
    items2 = [
        _named_frame("a", 0, "zorge", "нагибина_19_Б_007.JPG", plate="7925"),
        _named_frame("c", 49, "zorge", "нагибина_19_Б_009.JPG", plate="7925"),
        _named_frame("b", 50, "other", "нагибина_19_Б_008.JPG"),
    ]

    assert plate_series_corrections(items2) == {}
    assert series_consensus(items2) == {"b": "zorge"}
