"""Deterministic read-only access to the RCA fixture."""

from __future__ import annotations

import re
import sqlite3
import base64
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from urllib.parse import quote, urlparse

import requests

from agent.config import get_config

DEFAULT_DB_PATH = Path(__file__).resolve().parents[1] / "db" / "rca_mock.db"


@contextmanager
def _read_only_connection(db_path: Path = DEFAULT_DB_PATH) -> Iterator[sqlite3.Connection]:
    path = Path(db_path).resolve(strict=True)
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        yield connection
    finally:
        connection.close()


def _rows(cursor: sqlite3.Cursor) -> list[dict]:
    return [dict(row) for row in cursor.fetchall()]


def get_case_overview(case_id: str, db_path: Path = DEFAULT_DB_PATH) -> dict | None:
    """Return one case with tenant configuration, or None when absent."""
    with _read_only_connection(db_path) as connection:
        row = connection.execute(
            """SELECT c.case_id, c.client_id, c.user_email, c.status, c.failure_code,
                      c.created_at, c.updated_at, cl.client_name, cl.webhook_url,
                      cl.api_key_status, cl.required_permissions, cl.min_app_version
               FROM cases AS c JOIN clients AS cl ON cl.client_id = c.client_id
               WHERE c.case_id = ?""",
            (case_id,),
        ).fetchone()
        return dict(row) if row is not None else None


def get_device_and_permissions(case_id: str, db_path: Path = DEFAULT_DB_PATH) -> dict | None:
    """Return the device and permission snapshot for one case."""
    with _read_only_connection(db_path) as connection:
        row = connection.execute(
            """SELECT case_id, os_platform, app_version, camera_permission,
                      location_permission, notifications_permission, storage_permission,
                      network_type
               FROM device_and_permissions WHERE case_id = ?""",
            (case_id,),
        ).fetchone()
        return dict(row) if row is not None else None


def get_chronological_logs(
    case_id: str, log_level: str | None = None, db_path: Path = DEFAULT_DB_PATH
) -> list[dict]:
    """Return timestamp and log-ID ordered events, optionally by log level."""
    if log_level is not None and log_level not in {"INFO", "WARN", "ERROR"}:
        raise ValueError("log_level must be INFO, WARN, or ERROR")
    query = """SELECT log_id, case_id, timestamp, step_name, log_level,
                      event_message, http_status, source_file_ref
               FROM app_event_logs WHERE case_id = ?"""
    parameters: tuple[str, ...] = (case_id,)
    if log_level is not None:
        query += " AND log_level = ?"
        parameters = (case_id, log_level)
    query += " ORDER BY timestamp ASC, log_id ASC"
    with _read_only_connection(db_path) as connection:
        return _rows(connection.execute(query, parameters))


def search_cases_by_user(user_email: str, db_path: Path = DEFAULT_DB_PATH) -> list[dict]:
    """Find case identifiers for an exact, case-insensitive user email."""
    with _read_only_connection(db_path) as connection:
        return _rows(connection.execute(
            """SELECT case_id, client_id, user_email, status, failure_code,
                      created_at, updated_at
               FROM cases WHERE user_email = ? COLLATE NOCASE
               ORDER BY created_at DESC, case_id DESC""",
            (user_email,),
        ))


_FORBIDDEN_SQL = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|REPLACE|DROP|ALTER|CREATE|PRAGMA|ATTACH|DETACH|"
    r"VACUUM|REINDEX|ANALYZE|BEGIN|COMMIT|ROLLBACK|SAVEPOINT|RELEASE|"
    r"WITH|LOAD_EXTENSION)\b",
    re.IGNORECASE,
)


def run_guardrailed_sql(query: str, db_path: Path = DEFAULT_DB_PATH) -> list[dict]:
    """Run one SELECT with a hard 50-row result cap on a read-only connection.

    This deliberately rejects comments, multiple statements, CTEs, and mutation
    keywords even if they appear in a string literal. The fallback is intended
    for simple inspection queries, not arbitrary SQL compatibility.
    """
    if not isinstance(query, str):
        raise ValueError("query must be a SQL string")
    statement = query.strip()
    if (
        not re.match(r"^SELECT\b", statement, re.IGNORECASE)
        or ";" in statement
        or "--" in statement
        or "/*" in statement
        or "*/" in statement
        or _FORBIDDEN_SQL.search(statement)
    ):
        raise ValueError("Only a single read-only SELECT statement is allowed")
    with _read_only_connection(db_path) as connection:
        try:
            return _rows(connection.execute(
                f"SELECT * FROM ({statement}) AS guarded_result LIMIT 50"
            ))
        except sqlite3.Error as error:
            raise ValueError(f"Invalid read-only SELECT: {error}") from error


def normalize_github_repo(value: str) -> str:
    """Accept owner/repo or a github.com URL and return canonical owner/repo."""
    candidate = value.strip()
    if candidate.startswith("https://"):
        parsed = urlparse(candidate)
        if parsed.netloc.lower() != "github.com" or parsed.username or parsed.password:
            raise ValueError("GITHUB_REPO must be a github.com repository")
        candidate = parsed.path.strip("/")
    elif "://" in candidate:
        raise ValueError("GITHUB_REPO must use https://github.com or owner/repo")
    if candidate.endswith(".git"):
        candidate = candidate[:-4]
    parts = candidate.strip("/").split("/")
    if len(parts) != 2 or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", part) or part in {".", ".."} for part in parts):
        raise ValueError("GITHUB_REPO must contain exactly owner/repo")
    return "/".join(parts)


def _github_config() -> tuple[str, str] | tuple[None, str]:
    token = get_config("RCA_AGENT_GITHUB_PAT")
    raw_repo = get_config("GITHUB_REPO")
    if not token:
        return None, "RCA_AGENT_GITHUB_PAT is not configured"
    if not raw_repo:
        return None, "GITHUB_REPO is not configured"
    try:
        return token, normalize_github_repo(raw_repo)
    except ValueError as exc:
        return None, str(exc)


def _github_headers(token: str, *, text_matches: bool = False) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github.text-match+json" if text_matches else "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def search_github_code(query: str) -> dict:
    """Search only the configured repository using GitHub's GET code search."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("A nonempty code search query is required")
    if re.search(r"\brepo\s*:", query, re.IGNORECASE):
        raise ValueError("Do not include a repo qualifier; the configured repository is enforced")
    token, repo_or_reason = _github_config()
    if token is None:
        return {"found": False, "reason": repo_or_reason, "matches": []}
    repo = repo_or_reason
    try:
        response = requests.get(
            "https://api.github.com/search/code",
            headers=_github_headers(token, text_matches=True),
            params={"q": f"{query.strip()} repo:{repo}", "per_page": 20},
            timeout=10,
        )
    except requests.RequestException as exc:
        return {"found": False, "reason": f"GitHub request failed: {type(exc).__name__}", "matches": [], "repository": repo}
    if response.status_code in {404, 422}:
        return {"found": False, "reason": "Repository has no searchable code or search returned no usable result", "matches": [], "repository": repo, "http_status": response.status_code}
    if response.status_code != 200:
        return {"found": False, "reason": f"GitHub code search returned HTTP {response.status_code}", "matches": [], "repository": repo, "http_status": response.status_code}
    try:
        payload = response.json()
    except ValueError:
        return {"found": False, "reason": "GitHub returned invalid JSON", "matches": [], "repository": repo}
    matches = []
    for item in (payload.get("items") or [])[:20]:
        matches.append({
            "path": item.get("path"),
            "html_url": item.get("html_url"),
            "text_matches": [match.get("fragment", "") for match in item.get("text_matches", [])],
        })
    return {"found": bool(matches), "reason": None if matches else "No code matches in the configured repository",
            "repository": repo, "total_count": payload.get("total_count", 0), "matches": matches}


def read_github_file(file_path: str, start_line: int = 1, end_line: int = 120) -> dict:
    """Read a numbered file slice through GitHub's GET contents endpoint."""
    if not isinstance(file_path, str) or not file_path.strip():
        raise ValueError("file_path must be a nonempty repository-relative path")
    path = file_path.replace("\\", "/").strip("/")
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts) or "://" in file_path or file_path.startswith(("/", "\\")):
        raise ValueError("file_path must stay within the configured repository")
    if not isinstance(start_line, int) or not isinstance(end_line, int) or start_line < 1 or end_line < start_line or end_line - start_line > 199:
        raise ValueError("Choose a valid line range of at most 200 lines")
    token, repo_or_reason = _github_config()
    if token is None:
        return {"found": False, "reason": repo_or_reason, "file_path": path}
    repo = repo_or_reason
    encoded_path = "/".join(quote(part, safe="") for part in parts)
    try:
        response = requests.get(
            f"https://api.github.com/repos/{repo}/contents/{encoded_path}",
            headers=_github_headers(token), timeout=10,
        )
    except requests.RequestException as exc:
        return {"found": False, "reason": f"GitHub request failed: {type(exc).__name__}", "file_path": path, "repository": repo}
    if response.status_code in {404, 422}:
        return {"found": False, "reason": "File is not present in the configured repository", "file_path": path, "repository": repo, "http_status": response.status_code}
    if response.status_code != 200:
        return {"found": False, "reason": f"GitHub file request returned HTTP {response.status_code}", "file_path": path, "repository": repo, "http_status": response.status_code}
    try:
        payload = response.json()
    except ValueError:
        return {"found": False, "reason": "GitHub returned invalid JSON", "file_path": path, "repository": repo}
    if not isinstance(payload, dict) or payload.get("type") != "file" or payload.get("encoding") != "base64":
        return {"found": False, "reason": "Path is not a base64 encoded file", "file_path": path, "repository": repo}
    try:
        decoded = base64.b64decode(payload.get("content", ""), validate=False).decode("utf-8", errors="replace")
    except (ValueError, TypeError):
        return {"found": False, "reason": "File content could not be decoded", "file_path": path, "repository": repo}
    lines = decoded.splitlines()
    selected = [{"line": index, "text": lines[index - 1]} for index in range(start_line, min(end_line, len(lines)) + 1)]
    return {"found": True, "repository": repo, "file_path": path, "html_url": payload.get("html_url"),
            "start_line": start_line, "end_line": min(end_line, len(lines)), "total_lines": len(lines), "lines": selected}
