CREATE TABLE alembic_version (
    version_num VARCHAR(32) NOT NULL, 
    CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num)
);

-- Running upgrade  -> 0001_initial

CREATE TABLE admin_users (
    id INTEGER NOT NULL AUTO_INCREMENT, 
    email VARCHAR(255) NOT NULL, 
    password_hash VARCHAR(255) NOT NULL, 
    created_at DATETIME NOT NULL, 
    password_changed_at DATETIME NOT NULL, 
    last_login_at DATETIME, 
    PRIMARY KEY (id), 
    CONSTRAINT uq_admin_email UNIQUE (email)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE TABLE admin_sessions (
    id INTEGER NOT NULL AUTO_INCREMENT, 
    token_hash VARCHAR(64) NOT NULL, 
    admin_id INTEGER NOT NULL, 
    created_at DATETIME NOT NULL, 
    expires_at DATETIME NOT NULL, 
    ip_address VARCHAR(64), 
    user_agent VARCHAR(255), 
    PRIMARY KEY (id), 
    CONSTRAINT uq_session_token UNIQUE (token_hash), 
    FOREIGN KEY(admin_id) REFERENCES admin_users (id) ON DELETE CASCADE
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE INDEX ix_admin_sessions_admin_id ON admin_sessions (admin_id);

CREATE INDEX ix_admin_sessions_expires_at ON admin_sessions (expires_at);

CREATE TABLE tracker_settings (
    id SMALLINT NOT NULL, 
    idle_threshold_seconds INTEGER NOT NULL, 
    work_start VARCHAR(5) NOT NULL, 
    work_end VARCHAR(5) NOT NULL, 
    distraction_keywords JSON NOT NULL, 
    working_keywords JSON NOT NULL, 
    privacy_excluded_keywords JSON NOT NULL, 
    updated_at DATETIME NOT NULL, 
    updated_by INTEGER, 
    PRIMARY KEY (id), 
    FOREIGN KEY(updated_by) REFERENCES admin_users (id) ON DELETE SET NULL
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE TABLE employees (
    id INTEGER NOT NULL AUTO_INCREMENT, 
    name VARCHAR(120) NOT NULL, 
    created_at DATETIME NOT NULL, 
    current_status VARCHAR(16), 
    current_reason VARCHAR(255), 
    current_day DATE, 
    last_seen_at DATETIME, 
    last_ip VARCHAR(64), 
    last_capture_requested_at DATETIME, 
    PRIMARY KEY (id)
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE INDEX ix_employees_name ON employees (name);

CREATE TABLE devices (
    id INTEGER NOT NULL AUTO_INCREMENT, 
    device_uid VARCHAR(64) NOT NULL, 
    token_hash VARCHAR(64) NOT NULL, 
    reported_name VARCHAR(120) NOT NULL, 
    status VARCHAR(16) NOT NULL, 
    employee_id INTEGER, 
    client_version VARCHAR(32), 
    created_at DATETIME NOT NULL, 
    approved_at DATETIME, 
    revoked_at DATETIME, 
    last_seen_at DATETIME, 
    last_ip VARCHAR(64), 
    PRIMARY KEY (id), 
    CONSTRAINT uq_device_uid UNIQUE (device_uid), 
    CONSTRAINT uq_device_token UNIQUE (token_hash), 
    FOREIGN KEY(employee_id) REFERENCES employees (id) ON DELETE SET NULL
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE INDEX ix_devices_status ON devices (status);

CREATE INDEX ix_devices_employee_id ON devices (employee_id);

CREATE TABLE status_history (
    id BIGINT NOT NULL AUTO_INCREMENT, 
    employee_id INTEGER NOT NULL, 
    device_id INTEGER, 
    client_event_id BIGINT, 
    from_status VARCHAR(16), 
    to_status VARCHAR(16) NOT NULL, 
    reason VARCHAR(255), 
    occurred_at DATETIME NOT NULL, 
    ip_address VARCHAR(64), 
    PRIMARY KEY (id), 
    CONSTRAINT uq_history_device_event UNIQUE (device_id, client_event_id), 
    FOREIGN KEY(employee_id) REFERENCES employees (id) ON DELETE CASCADE, 
    FOREIGN KEY(device_id) REFERENCES devices (id) ON DELETE SET NULL
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE INDEX ix_history_employee_time ON status_history (employee_id, occurred_at);

CREATE TABLE daily_summary (
    id BIGINT NOT NULL AUTO_INCREMENT, 
    employee_id INTEGER NOT NULL, 
    device_id INTEGER, 
    day DATE NOT NULL, 
    active_seconds FLOAT NOT NULL DEFAULT '0', 
    idle_seconds FLOAT NOT NULL DEFAULT '0', 
    updated_at DATETIME NOT NULL, 
    PRIMARY KEY (id), 
    CONSTRAINT uq_daily_employee_device_day UNIQUE (employee_id, device_id, day), 
    FOREIGN KEY(employee_id) REFERENCES employees (id) ON DELETE CASCADE, 
    FOREIGN KEY(device_id) REFERENCES devices (id) ON DELETE SET NULL
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE INDEX ix_daily_day ON daily_summary (day);

CREATE TABLE screenshots (
    id INTEGER NOT NULL AUTO_INCREMENT, 
    employee_id INTEGER NOT NULL, 
    device_id INTEGER, 
    client_shot_id BIGINT NOT NULL, 
    capture_request_id INTEGER, 
    reason VARCHAR(255), 
    taken_at DATETIME NOT NULL, 
    cloudinary_public_id VARCHAR(255) NOT NULL, 
    cloudinary_url VARCHAR(512) NOT NULL, 
    width INTEGER, 
    height INTEGER, 
    bytes INTEGER, 
    created_at DATETIME NOT NULL, 
    PRIMARY KEY (id), 
    CONSTRAINT uq_screenshot_device_shot UNIQUE (device_id, client_shot_id), 
    FOREIGN KEY(employee_id) REFERENCES employees (id) ON DELETE CASCADE, 
    FOREIGN KEY(device_id) REFERENCES devices (id) ON DELETE SET NULL
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE INDEX ix_screenshot_employee_time ON screenshots (employee_id, taken_at);

CREATE INDEX ix_screenshot_taken ON screenshots (taken_at);

CREATE TABLE capture_requests (
    id INTEGER NOT NULL AUTO_INCREMENT, 
    employee_id INTEGER NOT NULL, 
    device_id INTEGER, 
    requested_by INTEGER, 
    status VARCHAR(20) NOT NULL, 
    detail VARCHAR(255), 
    requested_at DATETIME NOT NULL, 
    delivered_at DATETIME, 
    completed_at DATETIME, 
    screenshot_id INTEGER, 
    PRIMARY KEY (id), 
    FOREIGN KEY(employee_id) REFERENCES employees (id) ON DELETE CASCADE, 
    FOREIGN KEY(device_id) REFERENCES devices (id) ON DELETE SET NULL, 
    FOREIGN KEY(requested_by) REFERENCES admin_users (id) ON DELETE SET NULL, 
    CONSTRAINT fk_capture_screenshot FOREIGN KEY(screenshot_id) REFERENCES screenshots (id) ON DELETE SET NULL
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE INDEX ix_capture_employee_status ON capture_requests (employee_id, status);

CREATE TABLE client_sync_state (
    device_id INTEGER NOT NULL, 
    last_totals_day DATE, 
    last_sync_at DATETIME, 
    PRIMARY KEY (device_id), 
    FOREIGN KEY(device_id) REFERENCES devices (id) ON DELETE CASCADE
)ENGINE=InnoDB CHARSET=utf8mb4 COLLATE utf8mb4_unicode_ci;

INSERT INTO alembic_version (version_num) VALUES ('0001_initial');

