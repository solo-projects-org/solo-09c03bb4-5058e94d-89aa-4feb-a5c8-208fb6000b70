#!/usr/bin/env python3
"""Standalone self-test for the sampling-month ownership fix.

Covers, against real SQLite files (no test framework needed):

1. legacy split-month database -> migration merges denominator, warning-line
   bound histograms and the retest list under one ASCII month;
2. a forced migration failure keeps the legacy data intact, and a retry
   succeeds without double counting;
3. after the upgrade, correcting an old full-width-registered lab report with
   the ASCII month works, while a genuine cross-month correction conflicts.

Run from the repository root:

    python3 scripts/selftest_month_upgrade.py /tmp/tp-selftest.sqlite3
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import db, migrations, service  # noqa: E402
from app.domain import ReportContent  # noqa: E402

NOV = "2026-11"
NOV_FW = "２０２６-11"
DEC = "2026-12"


def _seed_legacy(path: str) -> None:
    db.create_schema(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute("DELETE FROM schema_migrations")
        # Full-width-year sample: ok interval [30, 40].
        conn.execute(
            "INSERT INTO samples(sample_no, sampling_month, created_at) "
            "VALUES ('S1', ?, '2026-11-01T00:00:00.000+00:00')",
            (NOV_FW,),
        )
        conn.execute(
            "INSERT INTO reports(report_no, sample_no, revision, kind, lower, upper, "
            "upper_inclusive, detection_limit, fingerprint, created_at) "
            "VALUES ('S1-A', 'S1', 1, 'measured', 30, 40, 1, NULL, 'fp1', 'x')"
        )
        conn.execute(
            "INSERT INTO sample_state(sample_no, status, lower, upper, "
            "upper_inclusive, updated_at) VALUES ('S1', 'ok', 30, 40, 1, 'x')"
        )
        # ASCII-month sample: disjoint reports -> retest, history retained.
        conn.execute(
            "INSERT INTO samples(sample_no, sampling_month, created_at) "
            "VALUES ('S2', ?, '2026-11-01T00:00:00.000+00:00')",
            (NOV,),
        )
        conn.execute(
            "INSERT INTO reports(report_no, sample_no, revision, kind, lower, upper, "
            "upper_inclusive, detection_limit, fingerprint, created_at) "
            "VALUES ('S2-A', 'S2', 1, 'measured', 10, 15, 1, NULL, 'fp2', 'x')"
        )
        conn.execute(
            "INSERT INTO reports(report_no, sample_no, revision, kind, lower, upper, "
            "upper_inclusive, detection_limit, fingerprint, created_at) "
            "VALUES ('S2-B', 'S2', 1, 'measured', 16, 20, 1, NULL, 'fp3', 'x')"
        )
        conn.execute(
            "INSERT INTO sample_state(sample_no, status, lower, upper, "
            "upper_inclusive, updated_at) VALUES ('S2', 'retest', NULL, NULL, NULL, 'x')"
        )
        conn.execute(
            "INSERT INTO monthly_summary(month, total_samples, denominator, "
            "retest_count, updated_at) VALUES (?, 1, 1, 0, 'x')",
            (NOV_FW,),
        )
        conn.execute(
            "INSERT INTO monthly_summary(month, total_samples, denominator, "
            "retest_count, updated_at) VALUES (?, 1, 0, 1, 'x')",
            (NOV,),
        )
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
        conn.commit()
    finally:
        conn.close()


def _check(label: str, condition: bool) -> None:
    if not condition:
        raise AssertionError(f"FAILED: {label}")
    print(f"  ok - {label}")


def main(db_path: str) -> int:
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(db_path + suffix):
            os.remove(db_path + suffix)

    print("1) seed legacy database with split month spellings")
    _seed_legacy(db_path)

    print("2) force a failing migration; legacy data must survive")
    original = migrations._verify_merged_state

    def boom(conn):
        raise RuntimeError("injected verification failure")

    migrations._verify_merged_state = boom
    try:
        try:
            db.initialize(db_path)
        except RuntimeError as exc:
            _check("failure propagated to caller", "injected" in str(exc))
        else:
            raise AssertionError("FAILED: expected migration failure")
    finally:
        migrations._verify_merged_state = original

    conn = sqlite3.connect(db_path)
    try:
        _check(
            "legacy rows untouched after rollback",
            conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 2,
        )
        _check(
            "no migration marker after failure",
            conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 0,
        )
        _check(
            "split summaries still present",
            conn.execute("SELECT COUNT(*) FROM monthly_summary").fetchone()[0] == 2,
        )
    finally:
        conn.close()

    print("3) restart: migration retries and merges, no double counting")
    db.initialize(db_path)
    conn = sqlite3.connect(db_path)
    try:
        _check(
            "samples share one ASCII month",
            dict(
                conn.execute("SELECT sample_no, sampling_month FROM samples")
            )
            == {"S1": NOV, "S2": NOV},
        )
        _check(
            "merged summary (total=2, denominator=1, retest=1)",
            conn.execute(
                "SELECT total_samples, denominator, retest_count "
                "FROM monthly_summary WHERE month = ?",
                (NOV,),
            ).fetchone()
            == (2, 1, 1),
        )
        _check(
            "lower histogram merged once",
            conn.execute(
                "SELECT sample_count FROM monthly_lower_hist "
                "WHERE month = ? AND value = 30",
                (NOV,),
            ).fetchone()[0]
            == 1,
        )
        _check(
            "max histogram merged once",
            conn.execute(
                "SELECT sample_count FROM monthly_max_hist "
                "WHERE month = ? AND value = 40",
                (NOV,),
            ).fetchone()[0]
            == 1,
        )
        _check(
            "all report history preserved (3 rows)",
            conn.execute("SELECT COUNT(*) FROM reports").fetchone()[0] == 3,
        )
        _check(
            "judgments preserved (S1 ok, S2 retest)",
            dict(conn.execute("SELECT sample_no, status FROM sample_state"))
            == {"S1": "ok", "S2": "retest"},
        )
    finally:
        conn.close()

    print("4) second startup is a no-op")
    db.initialize(db_path)
    conn = sqlite3.connect(db_path)
    try:
        _check(
            "still one marker and one merged summary",
            conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 1
            and conn.execute(
                "SELECT COUNT(*) FROM monthly_summary WHERE month = ?", (NOV,)
            ).fetchone()[0]
            == 1,
        )
    finally:
        conn.close()

    print("5) corrections after upgrade")
    outcome = service.submit_report(
        db_path, "S1", "S1-A", 2, ReportContent.measured(35, 50)
    )
    _check("same-month ASCII correction accepted", outcome["accepted"] is True)
    _check(
        "corrected interval is [35, 50]",
        outcome["sample"]["current_interval"]["notation"] == "[35, 50]",
    )
    doc = service.month_summary(db_path, NOV_FW, 20)
    _check("full-width query returns ASCII month", doc["month"] == NOV)
    _check(
        "bound counts still denominator=1, retest=1",
        (doc["denominator"], doc["retest_count"]) == (1, 1),
    )
    try:
        service.submit_report(
            db_path,
            "S1",
            "S1-A",
            3,
            ReportContent.measured(1, 2),
            sampling_month=DEC,
        )
    except Exception as exc:  # noqa: BLE001 - domain conflict expected
        _check(
            "genuine cross-month correction conflicts",
            "fixed to sampling month" in str(exc),
        )
    else:
        raise AssertionError("FAILED: expected cross-month conflict")

    print("\nALL SELF-TEST CHECKS PASSED")
    return 0


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "/tmp/tp-selftest.sqlite3"
    raise SystemExit(main(target))
