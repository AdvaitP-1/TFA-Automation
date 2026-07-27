"""Tests for Jira ticket resolution tracking."""

from tfa.core.history import AnalyzedTestResult, HistoryDB


def _seed_build(db, build_number=230, url_suffix="230"):
    return db.record_build(
        job_name="grc-ui-tests",
        build_number=build_number,
        build_url=f"https://jenkins.example.com/job/grc-ui-tests/{url_suffix}/",
        result="FAILURE",
        total_tests=50,
        failed_tests=5,
    )


def test_record_resolution(tmp_path):
    with HistoryDB(tmp_path / "test.db") as db:
        build_id = _seed_build(db)
        res_id = db.record_resolution(build_id, "GRC-456", "qe-infra", "Cleaned stale configmaps")
        assert res_id > 0


def test_get_resolutions(tmp_path):
    with HistoryDB(tmp_path / "test.db") as db:
        bid1 = _seed_build(db, 230, "230")
        bid2 = _seed_build(db, 231, "231")
        db.record_resolution(bid1, "GRC-100", "qe-infra", "env fix")
        db.record_resolution(bid2, "GRC-101", "dev", "code fix")

        results = db.get_resolutions()
        assert len(results) == 2
        assert results[0]["jira_key"] == "GRC-101"
        assert results[1]["jira_key"] == "GRC-100"


def test_get_team_stats(tmp_path):
    with HistoryDB(tmp_path / "test.db") as db:
        bid1 = _seed_build(db, 230, "230")
        bid2 = _seed_build(db, 231, "231")
        bid3 = _seed_build(db, 232, "232")
        db.record_resolution(bid1, "GRC-100", "qe-infra")
        db.record_resolution(bid2, "GRC-101", "qe-infra")
        db.record_resolution(bid3, "GRC-102", "dev")

        stats = db.get_team_stats()
        assert len(stats) == 2
        infra = next(s for s in stats if s["team"] == "qe-infra")
        assert infra["total_resolutions"] == 2
        assert infra["unique_tickets"] == 2
        dev = next(s for s in stats if s["team"] == "dev")
        assert dev["total_resolutions"] == 1


def test_get_resolution_by_jira(tmp_path):
    with HistoryDB(tmp_path / "test.db") as db:
        build_id = _seed_build(db)
        db.record_resolution(build_id, "GRC-456", "qe-infra", "stale cleanup")

        result = db.get_resolution_by_jira("GRC-456")
        assert result is not None
        assert result["team"] == "qe-infra"
        assert result["solution"] == "stale cleanup"
        assert result["build_number"] == 230

        assert db.get_resolution_by_jira("NONEXISTENT-999") is None


def test_auto_team_from_category(tmp_path):
    from tfa.core.config import TFAConfig

    config = TFAConfig()

    with HistoryDB(tmp_path / "test.db") as db:
        build_id = _seed_build(db)
        db.record_test_results(build_id, [
            AnalyzedTestResult(
                test_name="Suite > test A",
                spec_file="test_a.cy.js",
                passed=False,
                error_message="configmaps found but not as specified",
                error_hash="abc123",
                signature_id="stale-configmaps",
                category="environment",
                action="cleanup",
            ),
        ])

        row = db._conn.execute(
            """SELECT category, COUNT(*) as cnt
               FROM test_results
               WHERE build_id = ? AND passed = 0 AND category IS NOT NULL
               GROUP BY category ORDER BY cnt DESC LIMIT 1""",
            (build_id,),
        ).fetchone()

        team = config.team_map.get(row["category"], row["category"])
        assert team == "qe-infra"


def test_manual_team_override(tmp_path):
    with HistoryDB(tmp_path / "test.db") as db:
        build_id = _seed_build(db)
        db.record_resolution(build_id, "GRC-789", "custom-team", "manual override")

        result = db.get_resolution_by_jira("GRC-789")
        assert result["team"] == "custom-team"


def test_schema_migration_v1_to_v2(tmp_path):
    import sqlite3

    db_path = tmp_path / "v1.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript("""
        CREATE TABLE schema_version (version INTEGER NOT NULL);
        INSERT INTO schema_version (version) VALUES (1);

        CREATE TABLE builds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_name TEXT NOT NULL,
            build_number INTEGER NOT NULL,
            build_url TEXT NOT NULL UNIQUE,
            result TEXT,
            duration_ms INTEGER,
            total_tests INTEGER DEFAULT 0,
            passed_tests INTEGER DEFAULT 0,
            failed_tests INTEGER DEFAULT 0,
            skipped_tests INTEGER DEFAULT 0,
            resource_id TEXT,
            analyzed_at TEXT NOT NULL
        );

        CREATE TABLE test_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            build_id INTEGER NOT NULL REFERENCES builds(id),
            test_name TEXT NOT NULL,
            spec_file TEXT,
            passed INTEGER NOT NULL DEFAULT 0,
            error_message TEXT,
            error_hash TEXT,
            signature_id TEXT,
            category TEXT,
            action TEXT
        );

        CREATE TABLE unclassified_errors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            build_id INTEGER NOT NULL REFERENCES builds(id),
            error_text TEXT NOT NULL,
            error_hash TEXT NOT NULL,
            classified INTEGER NOT NULL DEFAULT 0,
            signature_id TEXT
        );
    """)
    conn.close()

    with HistoryDB(db_path) as db:
        row = db._conn.execute("SELECT version FROM schema_version").fetchone()
        assert row["version"] == 2

        tables = [
            r[0] for r in db._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        ]
        assert "resolutions" in tables


def test_resolution_links_to_build(tmp_path):
    with HistoryDB(tmp_path / "test.db") as db:
        build_id = _seed_build(db)
        db.record_resolution(build_id, "GRC-999", "dev", "linked fix")

        result = db.get_resolution_by_jira("GRC-999")
        assert result["build_url"] == "https://jenkins.example.com/job/grc-ui-tests/230/"
        assert result["job_name"] == "grc-ui-tests"


def test_get_build_id_by_url(tmp_path):
    with HistoryDB(tmp_path / "test.db") as db:
        url = "https://jenkins.example.com/job/grc-ui-tests/230/"
        build_id = _seed_build(db)

        found = db.get_build_id_by_url(url)
        assert found == build_id

        assert db.get_build_id_by_url("https://nonexistent/job/x/1/") is None


def test_prune_deletes_resolutions(tmp_path):
    with HistoryDB(tmp_path / "test.db") as db:
        build_id = _seed_build(db)
        db.record_resolution(build_id, "GRC-OLD", "dev")

        db._conn.execute(
            "UPDATE builds SET analyzed_at = datetime('now', '-100 days') WHERE id = ?",
            (build_id,),
        )
        db._conn.commit()

        count = db.prune(retention_days=90)
        assert count == 1

        assert db.get_resolution_by_jira("GRC-OLD") is None
