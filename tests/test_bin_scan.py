from __future__ import annotations

from app.hybrid.bin_scan import aggregate_bin_cases, render_markdown


def test_scan_bins_counts_number_mapped_name_bin_matches_and_confusions():
    cases = [
        {
            "bin_id": 1,
            "bin_name": "Космонавтов 15",
            "has_number": True,
            "number_in_pool": True,
            "number_matches_bin": True,
            "name_matches_bin": True,
            "reasons": [],
        },
        {
            "bin_id": 1,
            "bin_name": "Космонавтов 15",
            "has_number": True,
            "number_in_pool": True,
            "number_matches_bin": False,
            "name_matches_bin": False,
            "mapped_name": "Космонавтов 15-17",
            "reason": "number_mismatch",
            "reasons": ["number_mismatch"],
        },
        {
            "bin_id": 1,
            "bin_name": "Космонавтов 15",
            "has_billboard": True,
            "has_number": False,
            "number_in_pool": False,
            "number_matches_bin": False,
            "name_matches_bin": False,
            "reason": "no_number",
            "reasons": ["no_number"],
        },
        {
            "bin_id": 1,
            "bin_name": "Космонавтов 15",
            "has_number": True,
            "number_in_pool": False,
            "number_matches_bin": False,
            "name_matches_bin": False,
            "reason": "number_not_in_pool",
            "reasons": ["number_not_in_pool"],
        },
    ]

    result = aggregate_bin_cases(cases)

    assert len(result) == 1
    bin_row = result[0]
    assert bin_row["checked"] == 4
    assert bin_row["with_number"] == 3
    assert bin_row["number_in_pool"] == 2
    assert bin_row["number_matches_bin"] == 1
    assert bin_row["name_matches_bin"] == 1
    assert bin_row["mismatch"] == 1
    assert bin_row["not_in_pool"] == 1
    assert bin_row["no_number"] == 1
    assert bin_row["match_pct"] == 25.0
    assert bin_row["match_pct_of_with_number"] == 33.33
    assert bin_row["match_pct_of_number_in_pool"] == 50.0
    assert bin_row["name_match_pct"] == 25.0
    assert bin_row["reasons"]["number_mismatch"] == 1
    assert bin_row["reasons"]["number_not_in_pool"] == 1
    assert bin_row["reasons"]["no_number"] == 1

    confused = {item["name"]: item for item in bin_row["confused_with"]}
    assert confused["Космонавтов 15-17"]["count"] == 1
    assert confused["Космонавтов 15-17"]["pct_of_checked"] == 25.0
    assert confused["Космонавтов 15-17"]["pct_of_errors"] == 100.0


def test_scan_bins_markdown_has_matching_percentages_and_confused_addresses():
    aggregated = aggregate_bin_cases(
        [
            {"bin_id": 1, "bin_name": "A", "number_matches_bin": True, "has_number": True, "number_in_pool": True},
            {
                "bin_id": 1,
                "bin_name": "A",
                "number_matches_bin": False,
                "has_number": True,
                "number_in_pool": True,
                "mapped_name": "B",
                "reason": "number_mismatch",
                "reasons": ["number_mismatch"],
            },
        ]
    )
    report = {"bins": aggregated, "photos_checked": 2}

    rendered = render_markdown(report)

    assert "match %" in rendered
    assert "50.0" in rendered
    assert "Confused addresses per bin" in rendered
    assert "| B | 1 | 50.0 | 100.0 |" in rendered
