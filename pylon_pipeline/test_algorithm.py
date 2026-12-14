"""Юнит-тесты чистой логики пилонов (без моделей и БД)."""

from pylon_pipeline.algorithm import (
    band_box,
    classify_family,
    extract_number,
    extract_suffix,
    fingerprint_id,
    majority_number,
)


def test_classify_family_by_aspect():
    assert classify_family(1000, 1600) == "pylon"
    assert classify_family(1000, 1250) == "pylon"
    assert classify_family(1000, 1240) == "flat"
    assert classify_family(3000, 1700) == "flat"
    assert classify_family(0, 100) == "flat"


def test_band_box_expands_down_and_sides_with_clamp():
    x0, y0, x1, y1 = band_box(6000, 3368, (2000, 500, 1000, 1600))
    assert x0 == 1920 and x1 == 3080
    assert y0 == int(500 + 1600 * 0.86)
    assert y1 == min(3368, int(500 + 1600 * 1.04))
    # У краёв кадра не вылезает за картинку.
    assert band_box(6000, 3368, (0, 3000, 500, 368))[:2] == (0, int(3000 + 368 * 0.86))


def test_extract_number_from_field_and_text():
    assert extract_number("13495", "whatever") == "13495"
    # Модель пишет номер с суффиксом одним полем — валидатор чистых цифр
    # такой ответ резал; текст спасает.
    assert extract_number("2194M", '№ 2194M "СкайЛайн" т 320-30-20') == "2194"
    assert extract_number("", "№11874M Рекламист") == "11874"
    assert extract_number(None, "320-30-20") == ""
    assert extract_suffix("2194M", '№ 2194M "СкайЛайн"') == "M"


def test_majority_and_fingerprint_id():
    assert majority_number(["2194", "2194", "320", ""]) == "2194"
    assert majority_number([]) == ""
    assert fingerprint_id("13495", "a", 3) == "Pylon13495_A3"
    assert fingerprint_id("10064", "B", 5) == "Pylon10064_B5"
