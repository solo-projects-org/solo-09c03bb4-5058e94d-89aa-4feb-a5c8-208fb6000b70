"""Idempotent database migrations.

Each migration runs inside one ``BEGIN IMMEDIATE`` transaction. A failure
rolls the whole migration back, so the pre-upgrade database stays byte-for-byte
usable: restarting the process retries the migration from scratch and the
merge below can never count an old month twice.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from .domain import normalize_month

# Bump on every new migration; applied versions are recorded in
# ``schema_migrations`` and never executed a second time.
SAMPLING_MONTH_VERSION = "0002_normalize_sampling_month"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def run_migrations(path: str) -> None:
    """Apply every pending migration to the database at ``path``.

    A ``:memory:`` database always starts from the current schema and cannot
    hold legacy rows, so it has nothing to migrate.
    """
    if path == ":memory:":
        return

    conn = sqlite3.connect(path, timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 10000")
        # ``db.initialize`` always runs the current ``CREATE TABLE IF NOT
        # EXISTS`` schema first, so ``schema_migrations`` exists here.
        conn.execute("BEGIN IMMEDIATE")
        try:
            applied = {
                row["version"]
                for row in conn.execute("SELECT version FROM schema_migrations")
            }
            if SAMPLING_MONTH_VERSION not in applied:
                migrate_sampling_months(conn, _now())
                conn.execute(
                    "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (SAMPLING_MONTH_VERSION, _now()),
                )
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")
    finally:
        conn.close()


def migrate_sampling_months(conn: sqlite3.Connection, now: str) -> None:
    """Canonicalise every stored month and merge same-month split rows.

    Legacy databases could hold one logical month under several accepted
    spellings (ASCII ``2026-11`` next to full-width-year ``２０２６-11``).
    Sample rows keep their own lab-report history and judgments; only the
    month key is rewritten. Monthly aggregates are merged by summing: the
    denominator, both warning-line bound histograms and the retest list. No
    lab report is replayed or recomputed.
    """
    # 1. samples: rewrite the fixed month key in place. ---------------------
    sample_rows = conn.execute(
        "SELECT sample_no, sampling_month FROM samples"
    ).fetchall()
    for row in sample_rows:
        canonical = normalize_month(row["sampling_month"], "sampling_month")
        if canonical != row["sampling_month"]:
            conn.execute(
                "UPDATE samples SET sampling_month = ? WHERE sample_no = ?",
                (canonical, row["sample_no"]),
            )

    # 2. monthly_summary: merge split counters per canonical month. --------
    summary_rows = conn.execute(
        "SELECT month, total_samples, denominator, retest_count "
        "FROM monthly_summary"
    ).fetchall()
    summary_groups: dict[str, list[sqlite3.Row]] = {}
    for row in summary_rows:
        canonical = normalize_month(row["month"], "month")
        summary_groups.setdefault(canonical, []).append(row)
    for canonical, rows in summary_groups.items():
        if len(rows) == 1 and rows[0]["month"] == canonical:
            continue
        conn.execute("DELETE FROM monthly_summary WHERE month = ?", (canonical,))
        for row in rows:
            if row["month"] != canonical:
                conn.execute(
                    "DELETE FROM monthly_summary WHERE month = ?", (row["month"],)
                )
        conn.execute(
            "INSERT INTO monthly_summary(month, total_samples, denominator, "
            "retest_count, updated_at) VALUES (?, ?, ?, ?, ?)",
            (
                canonical,
                sum(r["total_samples"] for r in rows),
                sum(r["denominator"] for r in rows),
                sum(r["retest_count"] for r in rows),
                now,
            ),
        )

    # 3. Histograms: merge split bins per (canonical month, endpoint). -----
    for table in ("monthly_lower_hist", "monthly_max_hist"):
        hist_rows = conn.execute(
            f"SELECT month, value, sample_count FROM {table}"
        ).fetchall()
        groups: dict[tuple[str, int], list[sqlite3.Row]] = {}
        for row in hist_rows:
            key = (normalize_month(row["month"], "month"), row["value"])
            groups.setdefault(key, []).append(row)
        for (canonical, value), rows in groups.items():
            if len(rows) == 1 and rows[0]["month"] == canonical:
                continue
            conn.execute(
                f"DELETE FROM {table} WHERE month = ? AND value = ?",
                (canonical, value),
            )
            for row in rows:
                if row["month"] != canonical:
                    conn.execute(
                        f"DELETE FROM {table} WHERE month = ? AND value = ?",
                        (row["month"], value),
                    )
            conn.execute(
                f"INSERT INTO {table}(month, value, sample_count) "
                "VALUES (?, ?, ?)",
                (canonical, value, sum(r["sample_count"] for r in rows)),
            )

    _verify_merged_state(conn)


def _verify_merged_state(conn: sqlite3.Connection) -> None:
    """Fail the transaction (and the upgrade) if the merge would be unsound."""
    # No non-canonical month spelling may remain in any month-keyed table.
    month_sources = (
        ("samples", "sampling_month"),
        ("monthly_summary", "month"),
        ("monthly_lower_hist", "month"),
        ("monthly_max_hist", "month"),
    )
    for table, column in month_sources:
        for (stored,) in conn.execute(f"SELECT DISTINCT {column} FROM {table}"):
            if normalize_month(stored, column) != stored:
                raise RuntimeError(
                    f"migration left non-canonical month {stored!r} in {table}"
                )

    # Per-month state counts must equal the merged summary counters.
    state_counts = {
        row["month"]: row
        for row in conn.execute(
            "SELECT s.sampling_month AS month, COUNT(st.sample_no) AS total, "
            "COALESCE(SUM(CASE WHEN st.status = 'ok' THEN 1 ELSE 0 END), 0) "
            "  AS ok_count, "
            "COALESCE(SUM(CASE WHEN st.status = 'retest' THEN 1 ELSE 0 END), 0) "
            "  AS retest_count "
            "FROM samples AS s "
            "LEFT JOIN sample_state AS st ON st.sample_no = s.sample_no "
            "GROUP BY s.sampling_month"
        )
    }
    summaries = {
        row["month"]: row for row in conn.execute("SELECT * FROM monthly_summary")
    }
    if set(state_counts) != set(summaries):
        raise RuntimeError("migration produced month sets that disagree")
    for month, counts in state_counts.items():
        summary = summaries[month]
        if counts["total"] == 0:
            # Samples without reports never contributed to a summary.
            has_any_count = (
                summary["total_samples"]
                or summary["denominator"]
                or summary["retest_count"]
            )
            if has_any_count:
                raise RuntimeError(
                    f"migration left an empty summary for month {month!r}"
                )
            continue
        if summary["total_samples"] != counts["total"]:
            raise RuntimeError(
                f"migration merged wrong total for month {month!r}"
            )
        if summary["retest_count"] != counts["retest_count"]:
            raise RuntimeError(
                f"migration merged wrong retest count for month {month!r}"
            )
        if summary["denominator"] != counts["ok_count"]:
            raise RuntimeError(
                f"migration merged wrong denominator for month {month!r}"
            )

    # Each histogram's bin total must equal the merged denominator.
    for table in ("monthly_lower_hist", "monthly_max_hist"):
        totals = dict(
            conn.execute(
                f"SELECT month, COALESCE(SUM(sample_count), 0) AS n "
                f"FROM {table} GROUP BY month"
            ).fetchall()
        )
        for month, summary in summaries.items():
            if totals.get(month, 0) != summary["denominator"]:
                raise RuntimeError(
                    f"migration produced inconsistent histogram {table} "
                    f"for month {month!r}"
                )
