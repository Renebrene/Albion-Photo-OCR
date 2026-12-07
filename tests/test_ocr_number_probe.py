from __future__ import annotations

from scripts.ocr_number_probe import _looks_like_permit, extract_number


def test_extract_number_reads_short_permit():
    assert extract_number("Разр. № 2683 М") == ("2683", "М")
    assert extract_number("Разр. №7925М") == ("7925", "М")
    assert extract_number("Рекламист № 7766 М") == ("7766", "М")


def test_extract_number_reads_long_state_permit():
    assert extract_number("Разр. №61-21-002-2025 М") == (
        "61-21-002-2025",
        "М",
    )


def test_extract_number_ignores_phone_without_permit_marker():
    assert extract_number("т. 320-30-20") == (None, None)


def test_permit_marker_rejects_phones_and_dates():
    assert _looks_like_permit("т. 320-30-20") is False
    assert _looks_like_permit("320-30-20") is False
    assert _looks_like_permit("Разр. 1801-21-04") is False


def test_permit_marker_accepts_plates_and_owner_signs():
    assert _looks_like_permit("Разр. № 2683 М") is True
    assert _looks_like_permit("Разр. №61-21-002-2025 М") is True
    assert _looks_like_permit('№ 7972 М "Рекламист"') is True
