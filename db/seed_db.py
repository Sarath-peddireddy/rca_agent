"""Build a reproducible, 12-case SQLite fixture for RCA investigations."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

DB_DIR = Path(__file__).resolve().parent
DB_PATH = DB_DIR / "rca_mock.db"
SCHEMA_PATH = DB_DIR / "schema.sql"

CLIENTS = [
    ("CL-101", "Northstar Field Services", "https://northstar.example/webhook", "ACTIVE", '["CAMERA","LOCATION"]', "2.3.0"),
    ("CL-102", "Meridian Onboarding", "https://meridian.example/callback", "EXPIRED", '["CAMERA"]', "2.3.0"),
    ("CL-103", "Summit Verify", "https://summit.example/broken-webhook", "ACTIVE", '["CAMERA","LOCATION"]', "2.3.0"),
    ("CL-104", "Harbor Retail", "https://harbor.example/events", "ACTIVE", '["CAMERA"]', "2.3.0"),
]

# label, case id, client id, email, final status, failure code, OS, app version,
# camera, location, notifications, storage, network, start time, minutes to update
CASES = [
    ("camera_denied", "CASE-1001", "CL-101", "maya.patel@example.test", "DROPPED_OFF", "ERR_PERM_DENIED", "Android 14", "2.4.1", "DENIED", "GRANTED_PRECISE", "GRANTED", "GRANTED", "WIFI", "2026-11-03T09:10:00", 3),
    ("approx_location", "CASE-1002", "CL-101", "omar.khan@example.test", "FAILED", "ERR_LOCATION_PRECISION", "Android 14", "2.4.1", "GRANTED", "GRANTED_APPROX", "GRANTED", "GRANTED", "WIFI", "2026-11-04T10:20:00", 2),
    ("offline_upload", "CASE-1003", "CL-101", "lia.chen@example.test", "DROPPED_OFF", "ERR_NETWORK_OFFLINE", "Android 14", "2.4.1", "GRANTED", "GRANTED_PRECISE", "GRANTED", "GRANTED", "OFFLINE", "2026-11-05T11:30:00", 6),
    ("abandoned_capture", "CASE-1004", "CL-104", "noah.lee@example.test", "DROPPED_OFF", None, "iOS 17.5", "2.4.1", "GRANTED", "GRANTED_PRECISE", "GRANTED", "GRANTED", "WIFI", "2026-11-06T12:40:00", 8),
    ("expired_key", "CASE-1005", "CL-102", "ava.morgan@example.test", "FAILED", "ERR_API_KEY_EXPIRED", "Chrome Web", "2.4.1", "GRANTED", "GRANTED_PRECISE", "GRANTED", "GRANTED", "WIFI", "2026-11-07T13:50:00", 2),
    ("webhook_502", "CASE-1006", "CL-103", "eli.roberts@example.test", "PENDING", "ERR_WEBHOOK_502", "Android 14", "2.4.1", "GRANTED", "GRANTED_PRECISE", "GRANTED", "GRANTED", "WIFI", "2026-11-08T14:00:00", 4),
    ("outdated_app", "CASE-1007", "CL-104", "zoe.taylor@example.test", "FAILED", "ERR_UNSUPPORTED_VERSION", "Android 14", "1.9.0", "GRANTED", "GRANTED_PRECISE", "GRANTED", "GRANTED", "WIFI", "2026-11-09T15:10:00", 1),
    ("state_transition_bug", "CASE-1008", "CL-101", "ari.singh@example.test", "PENDING", "ERR_STATE_TRANSITION", "Android 14", "2.4.1", "GRANTED", "GRANTED_PRECISE", "GRANTED", "GRANTED", "WIFI", "2026-11-10T16:20:00", 3),
    ("webhook_race", "CASE-1009", "CL-104", "ben.carter@example.test", "PENDING", "ERR_WEBHOOK_DEADLOCK", "Android 14", "2.4.1", "GRANTED", "GRANTED_PRECISE", "GRANTED", "GRANTED", "WIFI", "2026-11-11T17:30:00", 3),
    ("ios_storage_crash", "CASE-1010", "CL-104", "ivy.wilson@example.test", "FAILED", "ERR_IOS_STORAGE_CRASH", "iOS 17.5", "2.4.1", "GRANTED", "GRANTED_PRECISE", "GRANTED", "GRANTED", "WIFI", "2026-11-12T08:40:00", 1),
    ("late_completion", "CASE-1011", "CL-101", "sam.rivera@example.test", "COMPLETED", None, "Android 14", "2.4.1", "GRANTED", "GRANTED_PRECISE", "GRANTED", "GRANTED", "WIFI", "2026-11-13T09:50:00", 12),
    ("retry_completion", "CASE-1012", "CL-103", "mia.brown@example.test", "COMPLETED", None, "Chrome Web", "2.4.1", "GRANTED", "GRANTED_PRECISE", "GRANTED", "GRANTED", "WIFI", "2026-11-14T11:00:00", 15),
]

# Step, level, message, optional HTTP status, optional source reference, offset seconds.
EVENTS = {
    "camera_denied": [
        ("SESSION_INIT", "INFO", "Session started on Android 14.", None, None, 0),
        ("PERMISSION_PROMPT", "WARN", "Camera permission denied on first request.", None, None, 30),
        ("PERMISSION_PROMPT", "WARN", "Camera permission denied on second request.", None, None, 75),
        ("MEDIA_CAPTURE", "WARN", "Capture blocked by denied camera permission; user closed app.", None, None, 180),
    ],
    "approx_location": [
        ("SESSION_INIT", "INFO", "Session started; precise location required by tenant.", None, None, 0),
        ("PERMISSION_PROMPT", "INFO", "User selected approximate location access.", None, None, 45),
        ("LOCATION_CHECK", "WARN", "GRANTED_APPROX cannot satisfy required GRANTED_PRECISE location.", None, None, 120),
    ],
    "offline_upload": [
        ("SESSION_INIT", "INFO", "Session started on Wi-Fi.", None, None, 0),
        ("MEDIA_CAPTURE", "INFO", "Media captured successfully.", None, None, 80),
        ("PAYLOAD_UPLOAD", "WARN", "Network changed to OFFLINE during upload; upload interrupted.", None, None, 160),
        ("PAYLOAD_UPLOAD", "WARN", "No retry observed before session timed out.", None, None, 360),
    ],
    "abandoned_capture": [
        ("SESSION_INIT", "INFO", "Session started normally.", None, None, 0),
        ("PERMISSION_PROMPT", "INFO", "Required permissions granted.", None, None, 30),
        ("MEDIA_CAPTURE", "INFO", "Media capture screen opened; no capture submitted.", None, None, 90),
        ("SESSION_TIMEOUT", "INFO", "Session idle timeout after user left capture screen; no system errors.", None, None, 480),
    ],
    "expired_key": [
        ("SESSION_INIT", "INFO", "Session started.", None, None, 0),
        ("MEDIA_CAPTURE", "INFO", "Media captured successfully.", None, None, 50),
        ("PAYLOAD_UPLOAD", "ERROR", "Upload rejected: tenant API key expired.", 401, "services/upload_client.py:73", 120),
    ],
    "webhook_502": [
        ("SESSION_INIT", "INFO", "Session started.", None, None, 0),
        ("PAYLOAD_UPLOAD", "INFO", "User completed workflow and payload was accepted.", 200, None, 90),
        ("WEBHOOK_DISPATCH", "ERROR", "Configured client webhook returned 502 Bad Gateway.", 502, "services/webhook_dispatcher.py:109", 180),
        ("STATE_TRANSITION", "WARN", "Case remains PENDING until webhook delivery succeeds.", None, None, 240),
    ],
    "outdated_app": [
        ("SESSION_INIT", "INFO", "Session started with app version 1.9.0.", None, None, 0),
        ("VERSION_CHECK", "ERROR", "Client minimum app version 2.3.0 exceeds installed 1.9.0.", 422, "handlers/version_gate.py:41", 60),
    ],
    "state_transition_bug": [
        ("SESSION_INIT", "INFO", "Session started; all required permissions granted.", None, None, 0),
        ("MEDIA_CAPTURE", "INFO", "Media captured successfully.", None, None, 70),
        ("PAYLOAD_UPLOAD", "INFO", "Payload accepted successfully.", 200, None, 140),
        ("STATE_TRANSITION", "ERROR", "KeyError: missing next_state after successful upload; case remains PENDING.", 500, "services/state_machine.py:88", 180),
    ],
    "webhook_race": [
        ("SESSION_INIT", "INFO", "Session started; all required permissions granted.", None, None, 0),
        ("PAYLOAD_UPLOAD", "INFO", "Payload accepted successfully.", 200, None, 90),
        ("WEBHOOK_DISPATCH", "INFO", "First dispatch queued after submit tap.", None, None, 110),
        ("WEBHOOK_DISPATCH", "WARN", "Second dispatch queued 20 ms later after double tap.", None, None, 111),
        ("WEBHOOK_DISPATCH", "ERROR", "Duplicate dispatch deadlocked on case lock; case remains PENDING.", 500, "services/webhook_dispatcher.py:142", 180),
    ],
    "ios_storage_crash": [
        ("SESSION_INIT", "INFO", "Session started on iOS 17.5.", None, None, 0),
        ("PERMISSION_PROMPT", "INFO", "Camera and location permissions granted.", None, None, 20),
        ("STORAGE_CHECK", "ERROR", "iOS 17.5 crash: unhandled storage permission enum during permission check.", 500, "handlers/permissions_ios.py:54", 60),
    ],
    "late_completion": [
        ("SESSION_INIT", "INFO", "Session started.", None, None, 0),
        ("PAYLOAD_UPLOAD", "INFO", "Payload accepted; processing queued.", 200, None, 60),
        ("STATUS_CHECK", "INFO", "Client escalation email sent while case was still PENDING.", None, None, 120),
        ("STATE_TRANSITION", "INFO", "Processing completed 10 minutes after escalation email.", 200, None, 720),
    ],
    "retry_completion": [
        ("SESSION_INIT", "INFO", "Session started.", None, None, 0),
        ("PAYLOAD_UPLOAD", "INFO", "Payload accepted.", 200, None, 50),
        ("WEBHOOK_DISPATCH", "WARN", "Transient client webhook timeout; retry scheduled.", 504, None, 120),
        ("STATUS_CHECK", "INFO", "Client escalation email sent while retry was pending.", None, None, 300),
        ("WEBHOOK_DISPATCH", "INFO", "Webhook retry succeeded.", 200, None, 840),
        ("STATE_TRANSITION", "INFO", "Case completed 10 minutes after escalation email.", 200, None, 900),
    ],
}


def seed_database(db_path: Path = DB_PATH) -> Path:
    """Rebuild the fixture atomically so reruns never duplicate or partially seed rows."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = db_path.with_suffix(".tmp.db")
    temp_path.unlink(missing_ok=True)
    try:
        with closing(sqlite3.connect(temp_path)) as connection, connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
            connection.executemany("INSERT INTO clients VALUES (?, ?, ?, ?, ?, ?)", CLIENTS)
            for row in CASES:
                (label, case_id, client_id, email, status, failure_code, os_name,
                 app_version, camera, location, notifications, storage, network,
                 start_text, update_minutes) = row
                start = datetime.fromisoformat(start_text).replace(tzinfo=timezone.utc)
                updated = start + timedelta(minutes=update_minutes)
                connection.execute(
                    "INSERT INTO cases VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (case_id, client_id, email, status, failure_code,
                     start.isoformat(timespec="milliseconds"), updated.isoformat(timespec="milliseconds")),
                )
                connection.execute(
                    """INSERT INTO device_and_permissions
                    (case_id, os_platform, app_version, camera_permission, location_permission,
                     notifications_permission, storage_permission, network_type)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (case_id, os_name, app_version, camera, location, notifications, storage, network),
                )
                for step, level, message, http_status, source_ref, offset in EVENTS[label]:
                    timestamp = (start + timedelta(seconds=offset)).isoformat(timespec="milliseconds")
                    connection.execute(
                        """INSERT INTO app_event_logs
                        (case_id, timestamp, step_name, log_level, event_message, http_status, source_file_ref)
                        VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (case_id, timestamp, step, level, message, http_status, source_ref),
                    )
            assert len(CASES) == len(EVENTS) == 12
        temp_path.replace(db_path)
    finally:
        temp_path.unlink(missing_ok=True)
    return db_path


if __name__ == "__main__":
    print(f"Seeded {seed_database()} with {len(CASES)} cases")
