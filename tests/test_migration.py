"""Legacy-database upgrade: merge same-month rows split by month spellings."""

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import db, migrations, service  # noqa: E402
from app.domain import ReportContent  # noqa: E402

NOV = "2026-11"
NOV_FW = "２０２６-11"
DEC = "2026-12"


def _build_legacy_database(path: str) -> None:
    """Create a database exactly as the pre-fix service would have stored it.

    Both accepted month spellings coexist as distinct month keys, each with its
    own summary row and histogram bins. Sample judgments and full report
    histories are preserved by the migration, never rebuilt.
    """
    db.create_schema(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute("DELETE FROM schema_migrations")
        # S1, full-width spelling: measured [30, 40] -> ok, in denominator.
        conn.execute(
            "INSERT INTO samples(sample_no, sampling_month, created_at) "
            "VALUES ('S1', ?, '2026-11-01T00:00:00.000+00:00')",
            (NOV_FW,),
        )
        conn.execute(
            "INSERT INTO reports(report_no, sample_no, revision, kind, lower, upper, "
            "upper_inclusive, detection_limit, fingerprint, created_at) "
            "VALUES ('S1-A', 'S1', 1, 'measured', 30, 40, 1, NULL, 'fp-s1', "
            "'2026-11-02T00:00:00.000+00:00')"
        )
        conn.execute(
            "INSERT INTO sample_state(sample_no, status, lower, upper, "
            "upper_inclusive, updated_at) VALUES ('S1', 'ok', 30, 40, 1, "
            "'2026-11-02T00:00:00.000+00:00')"
        )
        # S2, ASCII spelling: two disjoint reports -> retest, full history kept.
        conn.execute(
            "INSERT INTO samples(sample_no, sampling_month, created_at) "
            "VALUES ('S2', ?, '2026-11-01T00:00:00.000+00:00')",
            (NOV,),
        )
        conn.execute(
            "INSERT INTO reports(report_no, sample_no, revision, kind, lower, upper, "
            "upper_inclusive, detection_limit, fingerprint, created_at) "
            "VALUES ('S2-A', 'S2', 1, 'measured', 10, 15, 1, NULL, 'fp-s2a', "
            "'2026-11-03T00:00:00.000+00:00')"
        )
        conn.execute(
            "INSERT INTO reports(report_no, sample_no, revision, kind, lower, upper, "
            "upper_inclusive, detection_limit, fingerprint, created_at) "
            "VALUES ('S2-B', 'S2', 1, 'measured', 16, 20, 1, NULL, 'fp-s2b', "
            "'2026-11-03T00:01:00.000+00:00')"
        )
        conn.execute(
            "INSERT INTO sample_state(sample_no, status, lower, upper, "
            "upper_inclusive, updated_at) VALUES ('S2', 'retest', NULL, NULL, NULL, "
            "'2026-11-03T00:01:00.000+00:00')"
        )
        # S3, another month: must remain isolated after the upgrade.
        conn.execute(
            "INSERT INTO samples(sample_no, sampling_month, created_at) "
            "VALUES ('S3', ?, '2026-12-01T00:00:00.000+00:00')",
            (DEC,),
        )
        conn.execute(
            "INSERT INTO reports(report_no, sample_no, revision, kind, lower, upper, "
            "upper_inclusive, detection_limit, fingerprint, created_at) "
            "VALUES ('S3-A', 'S3', 1, 'measured', 5, 9, 1, NULL, 'fp-s3', "
            "'2026-12-02T00:00:00.000+00:00')"
        )
        conn.execute(
            "INSERT INTO sample_state(sample_no, status, lower, upper, "
            "upper_inclusive, updated_at) VALUES ('S3', 'ok', 5, 9, 1, "
            "'2026-12-02T00:00:00.000+00:00')"
        )
        # Split monthly summaries, one per spelling.
        conn.execute(
            "INSERT INTO monthly_summary(month, total_samples, denominator, "
            "retest_count, updated_at) VALUES (?, 1, 1, 0, "
            "'2026-11-03T00:01:00.000+00:00')",
            (NOV_FW,),
        )
        conn.execute(
            "INSERT INTO monthly_summary(month, total_samples, denominator, "
            "retest_count, updated_at) VALUES (?, 1, 0, 1, "
            "'2026-11-03T00:01:00.000+00:00')",
            (NOV,),
        )
        conn.execute(
            "INSERT INTO monthly_summary(month, total_samples, denominator, "
            "retest_count, updated_at) VALUES (?, 1, 1, 0, "
            "'2026-12-02T00:00:00.000+00:00')",
            (DEC,),
        )
        # Split histograms: S1 contributes lower 30 / max 40 under the fw key.
        conn.execute(
            "INSERT INTO monthly_lower_hist(month, value, sample_count) "
            "VALUES (?, 30, 1)",
            (NOV_FW,),
        )
        conn.execute(
            "INSERT INTO monthly_max_hist(month, value, sample_count) "
            "VALUES (?, 40, 1)",
            (NOV_FW,),
        )
        conn.execute(
            "INSERT INTO monthly_lower_hist(month, value, sample_count) "
            "VALUES (?, 5, 1)",
            (DEC,),
        )
        conn.execute(
            "INSERT INTO monthly_max_hist(month, value, sample_count) "
            "VALUES (?, 9, 1)",
            (DEC,),
        )
        conn.commit()
    finally:
        conn.close()


def test_migration_merges_split_month_and_keeps_judgments_and_history(tmp_path):
    path = str(tmp_path / "legacy.sqlite3")
    _build_legacy_database(path)

    db.initialize(path)  # runs the migration on startup

    conn = sqlite3.connect(path)
    try:
        stored_months = {
            row[0]: row[1]
            for row in conn.execute("SELECT sample_no, sampling_month FROM samples")
        }
        assert stored_months == {"S1": NOV, "S2": NOV, "S3": DEC}
        summary_months = {
            row[0]
            for row in conn.execute("SELECT DISTINCT month FROM monthly_summary")
        }
        assert summary_months == {NOV, DEC}

        merged = conn.execute(
            "SELECT total_samples, denominator, retest_count "
            "FROM monthly_summary WHERE month = ?",
            (NOV,),
        ).fetchone()
        assert merged == (2, 1, 1)
        # Histogram bins from both spellings are summed under the ASCII key.
        lower_bins = dict(
            conn.execute(
                "SELECT value, sample_count FROM monthly_lower_hist WHERE month = ?",
                (NOV,),
            )
        )
        max_bins = dict(
            conn.execute(
                "SELECT value, sample_count FROM monthly_max_hist WHERE month = ?",
                (NOV,),
            )
        )
        assert lower_bins == {30: 1}
        assert max_bins == {40: 1}
        # No full-width key survives anywhere.
        for table, column in (
            ("monthly_summary", "month"),
            ("monthly_lower_hist", "month"),
            ("monthly_max_hist", "month"),
        ):
            leftovers = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {column} = ?", (NOV_FW,)
            ).fetchone()[0]
            assert leftovers == 0
        # Judgments and the full report history are preserved, not replayed.
        assert dict(
            conn.execute(
                "SELECT sample_no, status FROM sample_state ORDER BY sample_no"
            )
        ) == {"S1": "ok", "S2": "retest", "S3": "ok"}
        assert conn.execute("SELECT COUNT(*) FROM reports").fetchone()[0] == 4
        revisions = conn.execute(
            "SELECT report_no, revision FROM reports ORDER BY report_no"
        ).fetchall()
        assert revisions == [
            ("S1-A", 1),
            ("S2-A", 1),
            ("S2-B", 1),
            ("S3-A", 1),
        ]
        # Migration marker is recorded so restarts skip it.
        versions = [
            row[0] for row in conn.execute("SELECT version FROM schema_migrations")
        ]
        assert versions == [migrations.SAMPLING_MONTH_VERSION]
    finally:
        conn.close()

    # Queries and corrections now behave against one merged month.
    doc = service.month_summary(path, NOV_FW, 20)
    assert doc["month"] == NOV
    assert doc["total_samples"] == 2
    assert doc["denominator"] == 1
    assert doc["at_or_above_lower_bound"] == 1
    assert doc["at_or_above_upper_bound"] == 1
    assert doc["retest_samples"] == ["S2"]

    december = service.month_summary(path, DEC, 1)
    assert december["total_samples"] == 1 and december["denominator"] == 1


def test_failed_migration_keeps_legacy_data_and_retry_does_not_double_count(
    tmp_path, monkeypatch
):
    path = str(tmp_path / "legacy.sqlite3")
    _build_legacy_database(path)

    original_verify = migrations._verify_merged_state

    def fail_once(conn):
        if not getattr(fail_once, "failed", False):
            fail_once.failed = True
            raise RuntimeError("simulated post-merge verification failure")
        return original_verify(conn)

    monkeypatch.setattr(migrations, "_verify_merged_state", fail_once)
    with pytest.raises(RuntimeError, match="simulated"):
        db.initialize(path)
    monkeypatch.undo()

    # The failed transaction was rolled back: the legacy database is intact.
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 0
        split = conn.execute(
            "SELECT month, total_samples, denominator, retest_count "
            "FROM monthly_summary ORDER BY month"
        ).fetchall()
        assert sorted(split) == sorted(
            [(NOV_FW, 1, 1, 0), (NOV, 1, 0, 1), (DEC, 1, 1, 0)]
        )
        # Full-width sample month still present, untouched.
        assert conn.execute(
            "SELECT sampling_month FROM samples WHERE sample_no = 'S1'"
        ).fetchone()[0] == NOV_FW
    finally:
        conn.close()

    # Restart retries the whole migration; it must succeed exactly once.
    db.initialize(path)
    conn = sqlite3.connect(path)
    try:
        merged = conn.execute(
            "SELECT total_samples, denominator, retest_count "
            "FROM monthly_summary WHERE month = ?",
            (NOV,),
        ).fetchone()
        assert merged == (2, 1, 1)
        assert conn.execute(
            "SELECT COUNT(*) FROM monthly_summary"
        ).fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 1
        lower_total = conn.execute(
            "SELECT COALESCE(SUM(sample_count), 0) FROM monthly_lower_hist "
            "WHERE month = ?",
            (NOV,),
        ).fetchone()[0]
        max_total = conn.execute(
            "SELECT COALESCE(SUM(sample_count), 0) FROM monthly_max_hist "
            "WHERE month = ?",
            (NOV,),
        ).fetchone()[0]
        assert lower_total == 1 and max_total == 1
    finally:
        conn.close()

    # A second restart is a no-op: counters must not move.
    db.initialize(path)
    doc = service.month_summary(path, NOV, 20)
    assert (doc["total_samples"], doc["denominator"], doc["retest_count"]) == (2, 1, 1)


def test_migration_merges_histogram_bins_sharing_an_endpoint(tmp_path):
    """Two spellings contributing to the same bin must sum, not collide."""
    path = str(tmp_path / "legacy.sqlite3")
    _build_legacy_database(path)
    conn = sqlite3.connect(path)
    try:
        # ASCII spelling also contributes to lower bin 30 / max bin 40.
        conn.execute("DELETE FROM monthly_summary WHERE month = ?", (NOV,))
        conn.execute(
            "INSERT INTO monthly_summary(month, total_samples, denominator, "
            "retest_count, updated_at) VALUES (?, 1, 1, 0, "
            "'2026-11-04T00:00:00.000+00:00')",
            (NOV,),
        )
        conn.execute(
            "INSERT INTO monthly_lower_hist(month, value, sample_count) "
            "VALUES (?, 30, 1)",
            (NOV,),
        )
        conn.execute(
            "INSERT INTO monthly_max_hist(month, value, sample_count) "
            "VALUES (?, 40, 1)",
            (NOV,),
        )
        conn.execute("UPDATE sample_state SET status='ok', lower=30, upper=40, "
                     "upper_inclusive=1 WHERE sample_no='S2'")
        conn.commit()
    finally:
        conn.close()

    db.initialize(path)
    conn = sqlite3.connect(path)
    try:
        merged = conn.execute(
            "SELECT total_samples, denominator, retest_count "
            "FROM monthly_summary WHERE month = ?",
            (NOV,),
        ).fetchone()
        assert merged == (2, 2, 0)
        assert conn.execute(
            "SELECT sample_count FROM monthly_lower_hist WHERE month = ? AND value = 30",
            (NOV,),
        ).fetchone()[0] == 2
        assert conn.execute(
            "SELECT sample_count FROM monthly_max_hist WHERE month = ? AND value = 40",
            (NOV,),
        ).fetchone()[0] == 2
    finally:
        conn.close()


def test_post_migration_correction_recomputes_only_its_sample(tmp_path, monkeypatch):
    path = str(tmp_path / "legacy.sqlite3")
    _build_legacy_database(path)
    db.initialize(path)

    calls: list[str] = []
    original = service._current_intervals

    def recorder(conn, sample_no):
        calls.append(sample_no)
        return original(conn, sample_no)

    monkeypatch.setattr(service, "_current_intervals", recorder)
    service.submit_report(
        path, "S1", "S1-A", 2, ReportContent.measured(10, 20)
    )
    assert calls == ["S1"]

    doc = service.month_summary(path, NOV, 20)
    # S1 now reaches 20 only possibly (max 20, closed); S2 still retested.
    assert doc["denominator"] == 1
    assert doc["at_or_above_lower_bound"] == 0
    assert doc["at_or_above_upper_bound"] == 1
    assert doc["retest_samples"] == ["S2"]
    # The revision history grew by one row; nothing was replayed.
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM reports").fetchone()[0] == 5
    finally:
        conn.close()
