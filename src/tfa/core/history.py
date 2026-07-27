"""SQLite history database for build analysis tracking.

Stores build results, test outcomes, and unclassified errors for
trending, flaky test detection, and regression correlation.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tfa.core.config import DB_FILE

_SCHEMA_VERSION = 2

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS builds (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    job_name      TEXT NOT NULL,
    build_number  INTEGER NOT NULL,
    build_url     TEXT NOT NULL UNIQUE,
    result        TEXT,
    duration_ms   INTEGER,
    total_tests   INTEGER DEFAULT 0,
    passed_tests  INTEGER DEFAULT 0,
    failed_tests  INTEGER DEFAULT 0,
    skipped_tests INTEGER DEFAULT 0,
    resource_id   TEXT,
    analyzed_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS test_results (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    build_id      INTEGER NOT NULL REFERENCES builds(id),
    test_name     TEXT NOT NULL,
    spec_file     TEXT,
    passed        INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
    error_hash    TEXT,
    signature_id  TEXT,
    category      TEXT,
    action        TEXT
);

CREATE TABLE IF NOT EXISTS unclassified_errors (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    build_id      INTEGER NOT NULL REFERENCES builds(id),
    error_text    TEXT NOT NULL,
    error_hash    TEXT NOT NULL,
    classified    INTEGER NOT NULL DEFAULT 0,
    signature_id  TEXT
);

CREATE INDEX IF NOT EXISTS idx_builds_job ON builds(job_name);
CREATE INDEX IF NOT EXISTS idx_builds_analyzed ON builds(analyzed_at);
CREATE INDEX IF NOT EXISTS idx_test_results_build ON test_results(build_id);
CREATE INDEX IF NOT EXISTS idx_test_results_name ON test_results(test_name);
CREATE INDEX IF NOT EXISTS idx_test_results_hash ON test_results(error_hash);
CREATE INDEX IF NOT EXISTS idx_unclassified_build ON unclassified_errors(build_id);
CREATE INDEX IF NOT EXISTS idx_unclassified_hash ON unclassified_errors(error_hash);

CREATE TABLE IF NOT EXISTS resolutions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    build_id    INTEGER NOT NULL REFERENCES builds(id),
    jira_key    TEXT NOT NULL,
    team        TEXT NOT NULL,
    solution    TEXT,
    resolved_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_resolutions_build ON resolutions(build_id);
CREATE INDEX IF NOT EXISTS idx_resolutions_jira ON resolutions(jira_key);
CREATE INDEX IF NOT EXISTS idx_resolutions_team ON resolutions(team);
"""

_MIGRATION_V2 = """
CREATE TABLE IF NOT EXISTS resolutions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    build_id    INTEGER NOT NULL REFERENCES builds(id),
    jira_key    TEXT NOT NULL,
    team        TEXT NOT NULL,
    solution    TEXT,
    resolved_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_resolutions_build ON resolutions(build_id);
CREATE INDEX IF NOT EXISTS idx_resolutions_jira ON resolutions(jira_key);
CREATE INDEX IF NOT EXISTS idx_resolutions_team ON resolutions(team);
"""


@dataclass
class AnalyzedTestResult:
    test_name: str
    spec_file: str
    passed: bool
    error_message: str
    error_hash: str
    signature_id: str | None
    category: str | None
    action: str | None


@dataclass
class UnclassifiedErrorRecord:
    error_text: str
    error_hash: str


@dataclass
class ResolutionRecord:
    jira_key: str
    team: str
    solution: str | None = None


def _extract_job_name(build_url: str) -> str:
    m = re.search(r"/job/([^/]+)/\d+", build_url)
    return m.group(1) if m else "unknown"


def _hash_error(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


class HistoryDB:
    def __init__(self, db_path: Path | None = None) -> None:
        self._path = db_path or DB_FILE
        self._conn: sqlite3.Connection | None = None

    def __enter__(self) -> HistoryDB:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._ensure_schema()
        return self

    def __exit__(self, *exc: object) -> None:
        if self._conn:
            self._conn.close()
            self._conn = None

    def _ensure_schema(self) -> None:
        if self._conn is None:
            raise RuntimeError("HistoryDB must be used as a context manager")
        cur = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
        )
        if cur.fetchone() is None:
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.execute(
                "INSERT INTO schema_version (version) VALUES (?)", (_SCHEMA_VERSION,)
            )
            self._conn.commit()
            return

        row = self._conn.execute("SELECT version FROM schema_version").fetchone()
        current_version = row["version"] if row else 0

        if current_version < 2:
            self._conn.executescript(_MIGRATION_V2)
            self._conn.execute(
                "UPDATE schema_version SET version = ?", (_SCHEMA_VERSION,)
            )
            self._conn.commit()

    def record_build(
        self,
        job_name: str,
        build_number: int,
        build_url: str,
        result: str | None = None,
        duration_ms: int = 0,
        total_tests: int = 0,
        passed_tests: int = 0,
        failed_tests: int = 0,
        skipped_tests: int = 0,
        resource_id: str | None = None,
    ) -> int:
        if self._conn is None:
            raise RuntimeError("HistoryDB must be used as a context manager")
        now = datetime.now(UTC).isoformat()
        cur = self._conn.execute(
            """INSERT OR IGNORE INTO builds
               (job_name, build_number, build_url, result, duration_ms,
                total_tests, passed_tests, failed_tests, skipped_tests,
                resource_id, analyzed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (job_name, build_number, build_url, result, duration_ms,
             total_tests, passed_tests, failed_tests, skipped_tests,
             resource_id, now),
        )
        self._conn.commit()
        if cur.lastrowid and cur.rowcount > 0:
            return cur.lastrowid
        row = self._conn.execute(
            "SELECT id FROM builds WHERE build_url = ?", (build_url,)
        ).fetchone()
        return row["id"] if row else 0

    def record_test_results(
        self, build_id: int, results: list[AnalyzedTestResult],
    ) -> None:
        if self._conn is None:
            raise RuntimeError("HistoryDB must be used as a context manager")
        self._conn.execute(
            "DELETE FROM test_results WHERE build_id = ?", (build_id,),
        )
        self._conn.executemany(
            """INSERT INTO test_results
               (build_id, test_name, spec_file, passed, error_message,
                error_hash, signature_id, category, action)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (build_id, r.test_name, r.spec_file, int(r.passed),
                 r.error_message, r.error_hash, r.signature_id,
                 r.category, r.action)
                for r in results
            ],
        )
        self._conn.commit()

    def record_unclassified_errors(
        self, build_id: int, errors: list[UnclassifiedErrorRecord],
    ) -> None:
        if self._conn is None:
            raise RuntimeError("HistoryDB must be used as a context manager")
        self._conn.execute(
            "DELETE FROM unclassified_errors WHERE build_id = ?", (build_id,),
        )
        self._conn.executemany(
            """INSERT INTO unclassified_errors
               (build_id, error_text, error_hash)
               VALUES (?, ?, ?)""",
            [(build_id, e.error_text[:2000], e.error_hash) for e in errors],
        )
        self._conn.commit()

    def get_build_history(
        self,
        job_name: str | None = None,
        days: int = 7,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        if self._conn is None:
            raise RuntimeError("HistoryDB must be used as a context manager")
        query = """
            SELECT id, job_name, build_number, build_url, result,
                   total_tests, passed_tests, failed_tests, analyzed_at
            FROM builds
            WHERE analyzed_at >= datetime('now', ?)
        """
        params: list[Any] = [f"-{days} days"]
        if job_name:
            query += " AND job_name = ?"
            params.append(job_name)
        query += " ORDER BY analyzed_at DESC LIMIT ?"
        params.append(limit)
        return [dict(row) for row in self._conn.execute(query, params).fetchall()]

    def get_top_failures(
        self,
        job_name: str | None = None,
        days: int = 30,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        if self._conn is None:
            raise RuntimeError("HistoryDB must be used as a context manager")
        query = """
            SELECT tr.test_name, COUNT(*) as failure_count,
                   tr.signature_id, tr.category, tr.action
            FROM test_results tr
            JOIN builds b ON tr.build_id = b.id
            WHERE tr.passed = 0
              AND b.analyzed_at >= datetime('now', ?)
        """
        params: list[Any] = [f"-{days} days"]
        if job_name:
            query += " AND b.job_name = ?"
            params.append(job_name)
        query += " GROUP BY tr.test_name ORDER BY failure_count DESC LIMIT ?"
        params.append(limit)
        return [dict(row) for row in self._conn.execute(query, params).fetchall()]

    def get_flaky_tests(
        self,
        job_name: str | None = None,
        days: int = 30,
        min_runs: int = 3,
    ) -> list[dict[str, Any]]:
        if self._conn is None:
            raise RuntimeError("HistoryDB must be used as a context manager")
        query = """
            SELECT tr.test_name,
                   COUNT(*) as total_runs,
                   SUM(tr.passed) as pass_count,
                   COUNT(*) - SUM(tr.passed) as fail_count,
                   ROUND(CAST(SUM(tr.passed) AS FLOAT) / COUNT(*) * 100, 1) as pass_rate
            FROM test_results tr
            JOIN builds b ON tr.build_id = b.id
            WHERE b.analyzed_at >= datetime('now', ?)
        """
        params: list[Any] = [f"-{days} days"]
        if job_name:
            query += " AND b.job_name = ?"
            params.append(job_name)
        query += """
            GROUP BY tr.test_name
            HAVING total_runs >= ? AND pass_rate > 0 AND pass_rate < 100
            ORDER BY pass_rate ASC
        """
        params.append(min_runs)
        return [dict(row) for row in self._conn.execute(query, params).fetchall()]

    def get_failure_trends(
        self,
        job_name: str | None = None,
        days: int = 30,
    ) -> list[dict[str, Any]]:
        if self._conn is None:
            raise RuntimeError("HistoryDB must be used as a context manager")
        query = """
            SELECT DATE(analyzed_at) as date,
                   COUNT(*) as total_builds,
                   SUM(CASE WHEN result = 'SUCCESS' THEN 1 ELSE 0 END) as success,
                   SUM(CASE WHEN result = 'FAILURE' THEN 1 ELSE 0 END) as failure,
                   SUM(CASE WHEN result = 'UNSTABLE' THEN 1 ELSE 0 END) as unstable
            FROM builds
            WHERE analyzed_at >= datetime('now', ?)
        """
        params: list[Any] = [f"-{days} days"]
        if job_name:
            query += " AND job_name = ?"
            params.append(job_name)
        query += " GROUP BY date ORDER BY date"
        return [dict(row) for row in self._conn.execute(query, params).fetchall()]

    def get_test_history(
        self, test_name: str, limit: int = 20,
    ) -> list[dict[str, Any]]:
        if self._conn is None:
            raise RuntimeError("HistoryDB must be used as a context manager")
        return [
            dict(row)
            for row in self._conn.execute(
                """SELECT b.build_number, b.job_name, b.result as build_result,
                          tr.passed, tr.signature_id, b.analyzed_at
                   FROM test_results tr
                   JOIN builds b ON tr.build_id = b.id
                   WHERE tr.test_name = ?
                   ORDER BY b.analyzed_at DESC
                   LIMIT ?""",
                (test_name, limit),
            ).fetchall()
        ]

    def get_first_failure(self, test_name: str) -> dict[str, Any] | None:
        if self._conn is None:
            raise RuntimeError("HistoryDB must be used as a context manager")
        row = self._conn.execute(
            """SELECT b.build_number, b.build_url, b.job_name, b.analyzed_at,
                      tr.error_message, tr.signature_id
               FROM test_results tr
               JOIN builds b ON tr.build_id = b.id
               WHERE tr.test_name = ? AND tr.passed = 0
               ORDER BY b.analyzed_at ASC
               LIMIT 1""",
            (test_name,),
        ).fetchone()
        return dict(row) if row else None

    def get_build_count(
        self, job_name: str | None = None, days: int = 30,
    ) -> dict[str, int]:
        if self._conn is None:
            raise RuntimeError("HistoryDB must be used as a context manager")
        query = "SELECT COUNT(*) as total FROM builds WHERE analyzed_at >= datetime('now', ?)"
        params: list[Any] = [f"-{days} days"]
        if job_name:
            query += " AND job_name = ?"
            params.append(job_name)
        row = self._conn.execute(query, params).fetchone()
        return {"total": row["total"] if row else 0}

    def record_resolution(
        self,
        build_id: int,
        jira_key: str,
        team: str,
        solution: str | None = None,
    ) -> int:
        if self._conn is None:
            raise RuntimeError("HistoryDB must be used as a context manager")
        now = datetime.now(UTC).isoformat()
        cur = self._conn.execute(
            """INSERT INTO resolutions
               (build_id, jira_key, team, solution, resolved_at)
               VALUES (?, ?, ?, ?, ?)""",
            (build_id, jira_key, team, solution, now),
        )
        self._conn.commit()
        return cur.lastrowid or 0

    def get_resolutions(
        self,
        job_name: str | None = None,
        days: int = 30,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        if self._conn is None:
            raise RuntimeError("HistoryDB must be used as a context manager")
        query = """
            SELECT r.jira_key, r.team, r.solution, r.resolved_at,
                   b.job_name, b.build_number, b.build_url, b.result
            FROM resolutions r
            JOIN builds b ON r.build_id = b.id
            WHERE r.resolved_at >= datetime('now', ?)
        """
        params: list[Any] = [f"-{days} days"]
        if job_name:
            query += " AND b.job_name = ?"
            params.append(job_name)
        query += " ORDER BY r.resolved_at DESC LIMIT ?"
        params.append(limit)
        return [dict(row) for row in self._conn.execute(query, params).fetchall()]

    def get_team_stats(
        self, days: int = 30,
    ) -> list[dict[str, Any]]:
        if self._conn is None:
            raise RuntimeError("HistoryDB must be used as a context manager")
        return [
            dict(row)
            for row in self._conn.execute(
                """SELECT r.team,
                          COUNT(*) as total_resolutions,
                          COUNT(DISTINCT r.jira_key) as unique_tickets
                   FROM resolutions r
                   WHERE r.resolved_at >= datetime('now', ?)
                   GROUP BY r.team
                   ORDER BY total_resolutions DESC""",
                (f"-{days} days",),
            ).fetchall()
        ]

    def get_resolution_by_jira(
        self, jira_key: str,
    ) -> dict[str, Any] | None:
        if self._conn is None:
            raise RuntimeError("HistoryDB must be used as a context manager")
        row = self._conn.execute(
            """SELECT r.jira_key, r.team, r.solution, r.resolved_at,
                      b.job_name, b.build_number, b.build_url, b.result
               FROM resolutions r
               JOIN builds b ON r.build_id = b.id
               WHERE r.jira_key = ?
               ORDER BY r.resolved_at DESC
               LIMIT 1""",
            (jira_key,),
        ).fetchone()
        return dict(row) if row else None

    def get_build_id_by_url(self, build_url: str) -> int | None:
        if self._conn is None:
            raise RuntimeError("HistoryDB must be used as a context manager")
        row = self._conn.execute(
            "SELECT id FROM builds WHERE build_url = ?", (build_url,),
        ).fetchone()
        return row["id"] if row else None

    def prune(self, retention_days: int = 90) -> int:
        """Delete builds and associated data older than retention_days."""
        if self._conn is None:
            raise RuntimeError("HistoryDB must be used as a context manager")
        cutoff = f"-{retention_days} days"
        old_ids = self._conn.execute(
            "SELECT id FROM builds WHERE analyzed_at < datetime('now', ?)",
            (cutoff,),
        ).fetchall()
        if not old_ids:
            return 0
        id_list = [row["id"] for row in old_ids]
        placeholders = ",".join("?" * len(id_list))
        self._conn.execute(
            f"DELETE FROM test_results WHERE build_id IN ({placeholders})",
            id_list,
        )
        self._conn.execute(
            f"DELETE FROM unclassified_errors WHERE build_id IN ({placeholders})",
            id_list,
        )
        self._conn.execute(
            f"DELETE FROM resolutions WHERE build_id IN ({placeholders})",
            id_list,
        )
        self._conn.execute(
            f"DELETE FROM builds WHERE id IN ({placeholders})",
            id_list,
        )
        self._conn.commit()
        return len(id_list)


def record_analysis(
    build_url: str,
    build_info: Any,
    mochawesome: Any | None,
    classification: Any | None,
    resource_id: str | None = None,
    db_path: Path | None = None,
) -> int:
    """Record a complete analysis to the history database."""
    job_name = _extract_job_name(build_url)

    with HistoryDB(db_path) as db:
        build_id = db.record_build(
            job_name=job_name,
            build_number=build_info.number,
            build_url=build_url,
            result=build_info.result,
            duration_ms=build_info.duration_ms,
            total_tests=mochawesome.total if mochawesome else 0,
            passed_tests=mochawesome.passed if mochawesome else 0,
            failed_tests=mochawesome.failed if mochawesome else 0,
            skipped_tests=mochawesome.skipped if mochawesome else 0,
            resource_id=resource_id,
        )

        if mochawesome and classification:
            matched_ids = {
                cf.error: cf.signature
                for cf in classification.matched
            }
            records: list[AnalyzedTestResult] = []
            for f in mochawesome.failures:
                sig = matched_ids.get(f.error_message)
                records.append(AnalyzedTestResult(
                    test_name=f.full_title,
                    spec_file=f.spec_file,
                    passed=False,
                    error_message=f.error_message[:2000],
                    error_hash=_hash_error(f.error_message),
                    signature_id=sig.id if sig else None,
                    category=sig.category if sig else None,
                    action=sig.action if sig else None,
                ))
            if records:
                db.record_test_results(build_id, records)

        if classification and classification.unmatched:
            db.record_unclassified_errors(
                build_id,
                [
                    UnclassifiedErrorRecord(
                        error_text=e[:2000],
                        error_hash=_hash_error(e),
                    )
                    for e in classification.unmatched
                ],
            )

    return build_id
