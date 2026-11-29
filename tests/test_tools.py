"""Milestone 2 behavior and read-only safety checks."""

import sqlite3
import base64

import pytest

from agent import tools
from db.seed_db import CASES, seed_database


@pytest.fixture(scope="module")
def fixture_db(tmp_path_factory):
    return seed_database(tmp_path_factory.mktemp("rca") / "rca_mock.db")


def test_seed_has_all_twelve_cases_and_four_tables(fixture_db):
    with sqlite3.connect(fixture_db) as connection:
        names = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )}
        assert names == {"clients", "cases", "device_and_permissions", "app_event_logs"}
        assert connection.execute("SELECT COUNT(*) FROM cases").fetchone()[0] == 12
        assert len(CASES) == 12
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_get_case_overview_joins_client_config(fixture_db):
    result = tools.get_case_overview("CASE-1005", fixture_db)
    assert result["status"] == "FAILED"
    assert result["api_key_status"] == "EXPIRED"
    assert result["client_name"] == "Meridian Onboarding"
    assert result["failure_code"] == "ERR_API_KEY_EXPIRED"
    assert tools.get_case_overview("CASE-MISSING", fixture_db) is None


def test_get_device_and_permissions(fixture_db):
    result = tools.get_device_and_permissions("CASE-1002", fixture_db)
    assert result["location_permission"] == "GRANTED_APPROX"
    assert result["camera_permission"] == "GRANTED"
    assert result["os_platform"] == "Android 14"
    assert tools.get_device_and_permissions("CASE-MISSING", fixture_db) is None


def test_get_chronological_logs_and_level_filter(fixture_db):
    logs = tools.get_chronological_logs("CASE-1008", db_path=fixture_db)
    assert [row["timestamp"] for row in logs] == sorted(row["timestamp"] for row in logs)
    assert logs[-1]["http_status"] == 500
    assert logs[-1]["source_file_ref"] == "services/state_machine.py:88"
    errors = tools.get_chronological_logs("CASE-1008", "ERROR", fixture_db)
    assert len(errors) == 1 and errors[0]["log_id"] == logs[-1]["log_id"]
    assert tools.get_chronological_logs("CASE-MISSING", db_path=fixture_db) == []
    with pytest.raises(ValueError):
        tools.get_chronological_logs("CASE-1008", "DEBUG", fixture_db)


def test_search_cases_by_user(fixture_db):
    results = tools.search_cases_by_user("MAYA.PATEL@EXAMPLE.TEST", fixture_db)
    assert len(results) == 1
    assert results[0]["case_id"] == "CASE-1001"
    assert tools.search_cases_by_user("missing@example.test", fixture_db) == []


def test_guardrailed_sql_returns_rows_and_caps_at_fifty(fixture_db):
    result = tools.run_guardrailed_sql(
        "SELECT case_id, status FROM cases WHERE case_id = 'CASE-1009'", fixture_db
    )
    assert result == [{"case_id": "CASE-1009", "status": "PENDING"}]
    many = tools.run_guardrailed_sql(
        "SELECT a.log_id FROM app_event_logs AS a CROSS JOIN app_event_logs AS b", fixture_db
    )
    assert len(many) == 50


@pytest.mark.parametrize("query", [
    "INSERT INTO cases (case_id) VALUES ('BAD')",
    "UPDATE cases SET status = 'COMPLETED' WHERE case_id = 'CASE-1001'",
    "DELETE FROM cases WHERE case_id = 'CASE-1001'",
    "DROP TABLE cases",
    "CREATE TABLE bad (id INTEGER)",
    "ALTER TABLE cases ADD COLUMN bad TEXT",
    "PRAGMA writable_schema = ON",
    "ATTACH DATABASE 'other.db' AS other",
    "WITH x AS (DELETE FROM cases RETURNING *) SELECT * FROM x",
    "SELECT case_id FROM cases; DELETE FROM cases",
    "SELECT case_id FROM cases -- bypass",
    "SELECT load_extension('bad')",
    "SELECT * FROM cases /* comment */",
])
def test_guardrailed_sql_rejects_mutations_and_unsafe_syntax(query, fixture_db):
    with pytest.raises(ValueError, match="Only a single read-only SELECT"):
        tools.run_guardrailed_sql(query, fixture_db)


def test_database_connection_is_physically_read_only(fixture_db):
    with tools._read_only_connection(fixture_db) as connection:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("UPDATE cases SET status = 'COMPLETED'")
    assert tools.get_case_overview("CASE-1001", fixture_db)["status"] == "DROPPED_OFF"


@pytest.mark.parametrize("raw,expected", [
    ("owner/repo", "owner/repo"),
    ("https://github.com/owner/repo", "owner/repo"),
    ("https://github.com/owner/repo.git/", "owner/repo"),
])
def test_github_repo_normalization(raw, expected):
    assert tools.normalize_github_repo(raw) == expected


@pytest.mark.parametrize("raw", ["https://evil.example/owner/repo", "owner/repo/extra", "../repo", "http://github.com/owner/repo"])
def test_github_repo_normalization_rejects_invalid(raw):
    with pytest.raises(ValueError):
        tools.normalize_github_repo(raw)


def test_github_search_get_only_and_handles_empty_or_422(monkeypatch):
    monkeypatch.setattr(tools, "get_config", lambda key: {"RCA_AGENT_GITHUB_PAT": "secret-pat", "GITHUB_REPO": "https://github.com/acme/project"}.get(key, ""))
    calls = []

    class Response:
        def __init__(self, status, payload):
            self.status_code = status
            self.payload = payload

        def json(self):
            return self.payload

    responses = [Response(200, {"total_count": 0, "items": []}), Response(422, {"message": "empty repository"}),
                 Response(200, {"total_count": 1, "items": [{"path": "services/worker.py", "html_url": "https://github.com/acme/project/blob/main/services/worker.py", "text_matches": [{"fragment": "ERR_EXAMPLE raised here"}]}]})]

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return responses.pop(0)

    monkeypatch.setattr(tools.requests, "get", fake_get)
    assert tools.search_github_code("ERR_EXAMPLE")["found"] is False
    assert tools.search_github_code("ERR_EXAMPLE")["http_status"] == 422
    result = tools.search_github_code("ERR_EXAMPLE")
    assert result["matches"][0]["text_matches"] == ["ERR_EXAMPLE raised here"]
    assert all(url == "https://api.github.com/search/code" for url, _ in calls)
    assert all(kwargs["params"]["q"] == "ERR_EXAMPLE repo:acme/project" for _, kwargs in calls)
    assert all(kwargs["headers"]["Authorization"] == "Bearer secret-pat" for _, kwargs in calls)
    with pytest.raises(ValueError):
        tools.search_github_code("ERR_EXAMPLE repo:other/repo")


def test_read_github_file_get_only_404_and_numbered_lines(monkeypatch):
    monkeypatch.setattr(tools, "get_config", lambda key: {"RCA_AGENT_GITHUB_PAT": "secret-pat", "GITHUB_REPO": "acme/project"}.get(key, ""))
    calls = []

    class Response:
        def __init__(self, status, payload):
            self.status_code = status
            self.payload = payload

        def json(self):
            return self.payload

    responses = [Response(404, {"message": "Not Found"}), Response(200, {
        "type": "file", "encoding": "base64", "content": base64.b64encode(b"first\nsecond\nthird\n").decode(),
        "html_url": "https://github.com/acme/project/blob/main/services/worker.py",
    })]

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return responses.pop(0)

    monkeypatch.setattr(tools.requests, "get", fake_get)
    assert tools.read_github_file("services/worker.py", 2, 3)["found"] is False
    result = tools.read_github_file("services/worker.py", 2, 3)
    assert result["lines"] == [{"line": 2, "text": "second"}, {"line": 3, "text": "third"}]
    assert all(url == "https://api.github.com/repos/acme/project/contents/services/worker.py" for url, _ in calls)
    assert all(kwargs["headers"]["Authorization"] == "Bearer secret-pat" for _, kwargs in calls)
    with pytest.raises(ValueError):
        tools.read_github_file("../.env")
