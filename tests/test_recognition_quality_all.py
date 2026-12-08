"""Качество сортировки за все периоды: чистый агрегат и API-контракт."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.api import recognition_quality_all as quality
from app.api.main import app


def _row(
    photo_id: str,
    expected: int | None,
    verdict: int | None,
    *,
    override: int | None = None,
    confidence: float | None = 1.0,
    margin: float | None = 0.05,
    original: int | None = 1,
    changed: bool = False,
) -> dict:
    return {
        "photo_id": photo_id,
        "filename": f"{photo_id}.jpg",
        "expected": expected,
        "verdict": verdict,
        "override": override,
        "confidence": confidence,
        "margin": margin,
        "original": original,
        "changed": changed,
    }


def _snapshot(rows, **kwargs):
    return quality.build_all_snapshot(
        rows,
        address_names={1: "Нагибина 19", 2: "Нагибина 21", 3: "Ошибочная подпись"},
        fingerprint_photos=kwargs.pop("fingerprint_photos", {}),
        **kwargs,
    )


def test_verdict_state_separates_review_and_unprocessed():
    assert quality.verdict_state(_row("p", 1, None, confidence=None, margin=None)) == "unprocessed"
    assert quality.verdict_state(_row("p", 1, 1, confidence=0.7)) == "trusted"
    assert quality.verdict_state(_row("p", 1, 1, confidence=0.7), low_score=0.8) == "review"
    assert quality.verdict_state(_row("p", 1, 1, margin=0.01), min_margin=0.015) == "review"


def test_total_covers_all_photos_and_review_is_not_an_error():
    rows = [
        _row("p1", 1, 1),
        _row("p2", 1, 2, original=1, changed=True),
        _row("p3", None, 1),
        _row("p4", 1, 1, confidence=0.7),
        _row("p5", 2, 2),
    ]

    snapshot = _snapshot(rows, fingerprint_photos={1: 10}, low_score=0.8)

    assert snapshot["totals"] == {
        "photos": 5,
        "labelled": 4,
        "no_label": 1,
        "correct": 2,
        "wrong": 1,
        "review": 1,
        "no_prediction": 0,
        "plate_overrode_name": 0,
        "accuracy": 0.5,
    }

    first = next(item for item in snapshot["addresses"] if item["address_id"] == 1)

    # «Распознанных фото» включает чужой подписанный кадр и фото без подписи.
    # Кадр «на проверке» адреса не получает.
    assert first["photos"] == 2
    assert first["fingerprint_photos"] == 10
    assert first["labelled"] == 3
    assert first["correct"] == 1
    assert first["wrong"] == 1
    assert first["review"] == 1
    assert first["accuracy"] == 0.3333
    assert first["influence"]["counts"] == {"dino": 2}
    assert first["confused_with"] == [
        {
            "address_id": 2,
            "name": "Нагибина 21",
            "count": 1,
            "pct_of_labelled": 0.3333,
            "pct_of_errors": 1.0,
        }
    ]

    codes = {item["code"] for item in first["recommendations"]}
    assert "unstable_sample" in codes
    assert "review_share" in codes


def test_normalization_variants_and_manual_corrections_are_counted():
    rows = [
        _row("p1", 100, 1),  # дубль справочника → канонический адрес
        _row("p2", 1, 2),  # вариант названия того же адреса
        _row("p3", 3, 3),  # подпись признана ошибочной
        _row("p4", None, None, override=1, confidence=None, margin=None),
    ]

    snapshot = _snapshot(
        rows,
        canonical={100: 1},
        excluded={3},
        variants={1: {1, 2}},
    )

    assert snapshot["totals"]["photos"] == 4
    assert snapshot["totals"]["labelled"] == 2
    assert snapshot["totals"]["correct"] == 2
    assert snapshot["totals"]["accuracy"] == 1.0
    assert {item["address_id"] for item in snapshot["addresses"]} == {1, 3}

    first = snapshot["addresses"][0]
    assert first["address_id"] == 1
    assert first["photos"] == 3  # две подписанных + одно ручное исправление
    assert first["accuracy"] == 1.0
    assert first["strict_accuracy"] == 0.5
    assert first["overrides"] == 1

    codes = {item["code"] for item in first["recommendations"]}
    assert "variant_mismatch" in codes
    assert "label_conflict" in codes


def test_one_way_variant_file_matches_from_both_sides():
    """В файле варианты записаны B → A; совпадение считаем в обе стороны."""

    rows = [
        _row("p1", 147, 1506),  # «Вавилова 52» → «Вавилова ул. 52, B»
        _row("p2", 1506, 147),  # обратная сторона
    ]

    snapshot = _snapshot(rows, variants={1506: {147}})

    assert snapshot["totals"]["labelled"] == 2
    assert snapshot["totals"]["correct"] == 2
    assert snapshot["totals"]["accuracy"] == 1.0
    assert len(snapshot["addresses"]) == 1
    assert snapshot["addresses"][0]["wrong"] == 0


def test_screen_rows_are_one_per_screen_and_fold_aliases():
    """В таблице ровно по строке на экран; неэкранный алиас в неё сворачивается."""

    rows = [
        _row("p1", 2, 2),
        _row("p2", 99, 2),  # неэкранный дубль, подпись должна уйти на экран 2
    ]

    snapshot = _snapshot(
        rows,
        variants={99: {2}},
        screen_ids={2, 3},
        fingerprint_photos={99: 10},
    )

    assert {item["address_id"] for item in snapshot["addresses"]} == {2, 3}
    assert len(snapshot["addresses"]) == 2

    screen = next(item for item in snapshot["addresses"] if item["address_id"] == 2)
    assert screen["labelled"] == 2
    assert screen["correct"] == 2
    assert screen["fingerprint_photos"] == 10

    empty = next(item for item in snapshot["addresses"] if item["address_id"] == 3)
    assert empty["labelled"] == 0
    assert empty["accuracy"] is None


def test_accepted_prediction_counts_as_correct_without_merging_screens():
    """Частный случай владельца: подпись 161, распознан 162 — это верно."""

    snapshot = _snapshot(
        [_row("p1", 161, 162)],
        accepted_predictions={161: {162}},
        screen_ids={161, 162},
    )

    assert len(snapshot["addresses"]) == 2

    labelled = next(item for item in snapshot["addresses"] if item["address_id"] == 161)
    assert labelled["labelled"] == 1
    assert labelled["correct"] == 1
    assert labelled["wrong"] == 0
    assert labelled["accuracy"] == 1.0

    other = next(item for item in snapshot["addresses"] if item["address_id"] == 162)
    assert other["labelled"] == 0


def test_two_screens_are_never_merged_as_name_variants():
    """Даже ошибочная связь A↔B в файле вариантов не должна съедать экран."""

    rows = [
        _row("p1", 1, 1),
        _row("p2", 2, 2),
    ]

    snapshot = _snapshot(rows, variants={1: {1, 2}}, screen_ids={1, 2})

    assert {item["address_id"] for item in snapshot["addresses"]} == {1, 2}
    assert len(snapshot["addresses"]) == 2


def test_address_label_joins_short_full_and_variant_names():
    snapshot = _snapshot(
        [_row("p1", 207, 2347)],
        variants={207: {2347}},
        name_pairs={
            207: ("Сельмаш 20", "Сельмаш пр-кт. 20 / Селиванова ул. 51, A"),
            2347: (
                "Сельмаш пр-кт. 20 / Селиванова ул. 51, B*",
                "Сельмаш пр-кт. 20 / Селиванова ул. 51, B*",
            ),
        },
    )

    label = snapshot["addresses"][0]["name"]

    assert label.startswith("Сельмаш 20 = ")
    assert "Селиванова ул. 51, A" in label
    assert "Селиванова ул. 51, B*" in label
    assert label.count(" = ") == 2


def test_thresholds_are_applied_when_building_snapshot():
    rows = [
        _row("p1", 1, 1, confidence=0.9, margin=0.05),
        _row("p2", 1, 1, confidence=0.7, margin=0.05),
        _row("p3", 1, 1, confidence=0.9, margin=0.01),
    ]

    snapshot = _snapshot(rows, low_score=0.8, min_margin=0.015)

    assert snapshot["totals"]["correct"] == 1
    assert snapshot["totals"]["review"] == 2
    assert snapshot["totals"]["accuracy"] == 0.3333
    assert snapshot["settings"] == {"low_score": 0.8, "min_margin": 0.015}


def test_recommendation_for_missing_fingerprint_and_dominant_confusion():
    rows = [_row(f"p{i}", 1, 2, original=1, changed=True) for i in range(25)]

    snapshot = _snapshot(rows)

    expected_address = next(item for item in snapshot["addresses"] if item["address_id"] == 1)
    predicted_address = next(item for item in snapshot["addresses"] if item["address_id"] == 2)

    codes = {item["code"] for item in expected_address["recommendations"]}
    assert "no_fingerprint" in codes
    assert "low_accuracy" in codes
    assert "dominant_confusion" in codes

    # Путаницу подписываем коротким адресом, а не числовым id.
    texts = " ".join(item["text"] for item in expected_address["recommendations"])
    assert "Нагибина 21" in texts
    assert "адресом 2" not in texts

    assert "neighbor_dominance" in {
        item["code"] for item in predicted_address["recommendations"]
    }

    severities = {
        item["code"]: item["severity"] for item in expected_address["recommendations"]
    }
    assert severities["no_fingerprint"] == "critical"
    assert severities["low_accuracy"] == "critical"


def test_empty_database_returns_zeroes():
    snapshot = _snapshot([])

    assert snapshot["totals"]["photos"] == 0
    assert snapshot["totals"]["accuracy"] is None
    assert snapshot["addresses"] == []


def test_all_endpoint_returns_snapshot_and_requires_read_scope(monkeypatch):
    payload = {
        "totals": {"photos": 10, "labelled": 5, "accuracy": 0.8},
        "settings": {"low_score": 0.8, "min_margin": 0.015},
        "addresses": [],
    }
    monkeypatch.setattr(quality, "all_snapshot", lambda mode="current": payload)

    client = TestClient(app, raise_server_exceptions=False)

    response = client.get("/api/v1/recognition-quality/all")
    assert response.status_code == 200
    assert response.json() == payload

    monkeypatch.setenv("SCENE_API_TOKENS", "quality-reader:read")
    response = client.get(
        "/api/v1/recognition-quality/all",
        headers={"Authorization": "Bearer quality-reader"},
    )
    assert response.status_code == 200

    response = client.get(
        "/api/v1/recognition-quality/all?mode=current",
        headers={"Authorization": "Bearer quality-reader"},
    )
    assert response.status_code == 200

    monkeypatch.setenv("SCENE_API_TOKENS", "quality-reader:jobs:read")
    response = client.get(
        "/api/v1/recognition-quality/all",
        headers={"Authorization": "Bearer quality-reader"},
    )
    assert response.status_code == 403

def test_compare_plate_dino_hybrid_filename_with_confusion_percentages():
    """Number + known owner vs DINO / HYBRID / filename; percentages + confusion."""
    p1 = _row("p1", expected=1, verdict=1, original=1)
    p2 = _row("p2", expected=1, verdict=1, original=3, changed=True)
    p3 = _row("p3", expected=1, verdict=2, original=1)
    p4 = _row("p4", expected=1, verdict=3, original=1)

    p1.update(
        filename="Нагибина 19 А (1).JPG",
        plate_number="48",
        plate_address="Транспортная / Шило",
        plate_corrected=True,
    )
    p2["filename"] = "Ошибочная подпись (2).JPG"
    p3["filename"] = "Нагибина 19 А (3).JPG"
    p4["filename"] = "Нагибина 19 А (4).JPG"

    snapshot = _snapshot([p1, p2, p3, p4], fingerprint_photos={})
    totals = snapshot["totals"]

    assert totals["labelled"] == 4
    assert totals["correct"] == 2
    assert totals["wrong"] == 2
    assert totals["accuracy"] == 0.5
    assert totals["plate_overrode_name"] == 1

    address1 = next(item for item in snapshot["addresses"] if item["address_id"] == 1)
    assert address1["labelled"] == 4
    assert address1["correct"] == 2
    assert address1["wrong"] == 2
    assert address1["accuracy"] == 0.5
    assert address1["strict_accuracy"] == 0.25

    confused = {item["name"]: item for item in address1["confused_with"]}
    assert confused["Нагибина 21"]["count"] == 1
    assert confused["Нагибина 21"]["pct_of_labelled"] == 0.25
    assert confused["Нагибина 21"]["pct_of_errors"] == 0.5
    assert confused["Ошибочная подпись"]["count"] == 1
    assert confused["Ошибочная подпись"]["pct_of_labelled"] == 0.25
    assert confused["Ошибочная подпись"]["pct_of_errors"] == 0.5
