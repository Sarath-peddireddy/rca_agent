PRAGMA foreign_keys = ON;

CREATE TABLE clients (
    client_id TEXT PRIMARY KEY,
    client_name TEXT NOT NULL,
    webhook_url TEXT,
    api_key_status TEXT NOT NULL CHECK (api_key_status IN ('ACTIVE', 'EXPIRED', 'RATE_LIMITED')),
    required_permissions TEXT NOT NULL CHECK (json_valid(required_permissions)),
    min_app_version TEXT NOT NULL
);

CREATE TABLE cases (
    case_id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL REFERENCES clients(client_id),
    user_email TEXT,
    status TEXT NOT NULL CHECK (status IN ('COMPLETED', 'PENDING', 'FAILED', 'DROPPED_OFF')),
    failure_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE device_and_permissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL UNIQUE REFERENCES cases(case_id),
    os_platform TEXT,
    app_version TEXT,
    camera_permission TEXT,
    location_permission TEXT,
    notifications_permission TEXT,
    storage_permission TEXT,
    network_type TEXT
);

CREATE TABLE app_event_logs (
    log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL REFERENCES cases(case_id),
    timestamp TEXT NOT NULL,
    step_name TEXT NOT NULL,
    log_level TEXT NOT NULL CHECK (log_level IN ('INFO', 'WARN', 'ERROR')),
    event_message TEXT NOT NULL,
    http_status INTEGER,
    source_file_ref TEXT
);

CREATE INDEX idx_cases_user_email ON cases(user_email);
CREATE INDEX idx_logs_case_time ON app_event_logs(case_id, timestamp, log_id);
