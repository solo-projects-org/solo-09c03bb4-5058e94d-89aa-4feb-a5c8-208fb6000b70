"""Month spelling canonicalisation: full-width and ASCII years are one month."""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.api import create_app  # noqa: E402
from app.domain import DomainError, normalize_month  # noqa: E402


@pytest.fixture()
def client(tmp_path: Path):
    with TestClient(create_app(str(tmp_path / "tp.sqlite3"))) as test_client:
        yield test_client


def post_report(client, sample_no, report_no, revision, result, **extra):
    body = {"report_no": report_no, "revision": revision, "result": result, **extra}
    return client.post(f"/samples/{sample_no}/reports", json=body)


# ---------------------------------------------------------------------------
# Domain unit tests
# ---------------------------------------------------------------------------


def test_normalize_month_maps_unicode_year_digits_to_ascii():
    assert normalize_month("2026-11") == "2026-11"
    assert normalize_month("２０２６-11") == "2026-11"
    # Equal year/month numbers, mixed digit widths, still collapse to one key.
    assert normalize_month("２０２６-11") == normalize_month("2026-11")
    assert normalize_month("２０２５-01") == "2025-01"


def test_normalize_month_rejects_forms_that_were_never_accepted():
    for bad in ("2026-１１", "２０２６-１１", "2026-13", "202611", "2026-1", None):
        with pytest.raises(DomainError):
            normalize_month(bad)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Registration and queries
# ---------------------------------------------------------------------------


def test_full_width_year_registers_ascii_month_and_is_idempotent(client):
    created = client.post(
        "/samples", json={"sample_no": "S1", "sampling_month": "２０２６-11"}
    )
    assert created.status_code == 201
    assert created.json()["sampling_month"] == "2026-11"

    # The ASCII spelling of the same month is the same fixed month.
    again = client.post(
        "/samples", json={"sample_no": "S1", "sampling_month": "2026-11"}
    )
    assert again.status_code == 201
    assert again.json()["sampling_month"] == "2026-11"

    fetched = client.get("/samples/S1")
    assert fetched.json()["sampling_month"] == "2026-11"


def test_both_spellings_feed_one_monthly_report(client):
    client.post(
        "/samples", json={"sample_no": "S1", "sampling_month": "２０２６-11"}
    )
    client.post("/samples", json={"sample_no": "S2", "sampling_month": "2026-11"})
    post_report(client, "S1", "R1", 1, {"kind": "measured", "lower": 30, "upper": 40})
    post_report(client, "S2", "R2", 1, {"kind": "measured", "lower": 10, "upper": 20})

    # Querying with either spelling returns the ASCII month and both samples.
    for spelling in ("2026-11", "２０２６-11"):
        doc = client.get(
            "/summary", params={"month": spelling, "threshold": 20}
        ).json()
        assert doc["month"] == "2026-11"
        assert doc["total_samples"] == 2
        assert doc["denominator"] == 2
        # S1 certainly reaches 20; S2 only reaches it at its closed endpoint.
        assert doc["at_or_above_lower_bound"] == 1
        assert doc["at_or_above_upper_bound"] == 2

    retest = client.get("/retest", params={"month": "２０２６-11"})
    assert retest.status_code == 200
    assert retest.json()["month"] == "2026-11"


def test_ascii_month_corrects_report_first_seen_with_full_width_year(client):
    client.post(
        "/samples", json={"sample_no": "S1", "sampling_month": "２０２６-11"}
    )
    first = post_report(
        client, "S1", "R1", 1, {"kind": "measured", "lower": 100, "upper": 200}
    )
    assert first.status_code == 201

    # The exact scenario from the incident report: correcting the lab report
    # while supplying the ASCII spelling of the same month must not conflict.
    corrected = post_report(
        client,
        "S1",
        "R1",
        2,
        {"kind": "measured", "lower": 30, "upper": 40},
        sampling_month="2026-11",
    )
    assert corrected.status_code == 201
    interval = corrected.json()["sample"]["current_interval"]
    assert interval["lower"] == 30 and interval["upper"] == 40

    # Re-posting with the full-width spelling is the same idempotent request.
    repeat = post_report(
        client,
        "S1",
        "R1",
        2,
        {"kind": "measured", "lower": 30, "upper": 40},
        sampling_month="２０２６-11",
    )
    assert repeat.status_code == 200
    assert repeat.json()["idempotent"] is True

    doc = client.get(
        "/summary", params={"month": "２０２６-11", "threshold": 100}
    ).json()
    assert doc["month"] == "2026-11"
    assert doc["at_or_above_upper_bound"] == 0
    assert doc["total_samples"] == 1


def test_actual_cross_month_correction_still_conflicts(client):
    client.post(
        "/samples", json={"sample_no": "S1", "sampling_month": "２０２６-11"}
    )
    post_report(client, "S1", "R1", 1, {"kind": "measured", "lower": 10, "upper": 20})

    # A genuinely different month conflicts, regardless of digit width.
    for other_month in ("2026-12", "２０２６-12"):
        conflict = client.post(
            "/samples", json={"sample_no": "S1", "sampling_month": other_month}
        )
        assert conflict.status_code == 409
        assert "2026-11" in conflict.json()["detail"]

        conflict_report = post_report(
            client,
            "S1",
            "R1",
            2,
            {"kind": "measured", "lower": 1, "upper": 2},
            sampling_month=other_month,
        )
        assert conflict_report.status_code == 409

    # December, registered with full-width digits, stays a separate month.
    client.post(
        "/samples", json={"sample_no": "S2", "sampling_month": "２０２６-12"}
    )
    post_report(client, "S2", "R2", 1, {"kind": "measured", "lower": 5, "upper": 9})
    november = client.get(
        "/summary", params={"month": "2026-11", "threshold": 1}
    ).json()
    december = client.get(
        "/summary", params={"month": "２０２６-12", "threshold": 1}
    ).json()
    assert november["total_samples"] == 1
    assert december["month"] == "2026-12"
    assert december["total_samples"] == 1


def test_full_width_month_part_and_other_bad_forms_are_rejected(client):
    # Only the year ever accepted non-ASCII digits; the month part stays ASCII.
    bad = client.post(
        "/samples", json={"sample_no": "S1", "sampling_month": "2026-１１"}
    )
    assert bad.status_code == 422

    bad_query = client.get(
        "/summary", params={"month": "2026-１１", "threshold": 1}
    )
    assert bad_query.status_code == 422
