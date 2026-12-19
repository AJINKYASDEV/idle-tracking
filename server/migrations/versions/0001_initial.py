"""Initial MySQL schema.

Revision ID: 0001_initial
Revises:
Create Date: 2026-10-19
"""
from alembic import op
import sqlalchemy as sa

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None

TABLE_OPTS = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"}


def upgrade() -> None:
    op.create_table(
        "admin_users",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("password_changed_at", sa.DateTime, nullable=False),
        sa.Column("last_login_at", sa.DateTime),
        sa.UniqueConstraint("email", name="uq_admin_email"),
        **TABLE_OPTS,
    )
    op.create_table(
        "admin_sessions",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("admin_id", sa.Integer, sa.ForeignKey("admin_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("expires_at", sa.DateTime, nullable=False),
        sa.Column("ip_address", sa.String(64)),
        sa.Column("user_agent", sa.String(255)),
        sa.UniqueConstraint("token_hash", name="uq_session_token"),
        sa.Index("ix_admin_sessions_admin_id", "admin_id"),
        sa.Index("ix_admin_sessions_expires_at", "expires_at"),
        **TABLE_OPTS,
    )
    op.create_table(
        "tracker_settings",
        sa.Column("id", sa.SmallInteger, primary_key=True, autoincrement=False),
        sa.Column("idle_threshold_seconds", sa.Integer, nullable=False),
        sa.Column("work_start", sa.String(5), nullable=False),
        sa.Column("work_end", sa.String(5), nullable=False),
        sa.Column("distraction_keywords", sa.JSON, nullable=False),
        sa.Column("working_keywords", sa.JSON, nullable=False),
        sa.Column("privacy_excluded_keywords", sa.JSON, nullable=False),
        sa.Column("updated_at", sa.DateTime, nullable=False),
        sa.Column("updated_by", sa.Integer, sa.ForeignKey("admin_users.id", ondelete="SET NULL")),
        **TABLE_OPTS,
    )
    op.create_table(
        "employees",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("current_status", sa.String(16)),
        sa.Column("current_reason", sa.String(255)),
        sa.Column("current_day", sa.Date),
        sa.Column("last_seen_at", sa.DateTime),
        sa.Column("last_ip", sa.String(64)),
        sa.Column("last_capture_requested_at", sa.DateTime),
        sa.Index("ix_employees_name", "name"),
        **TABLE_OPTS,
    )
    op.create_table(
        "devices",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("device_uid", sa.String(64), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("reported_name", sa.String(120), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="SET NULL")),
        sa.Column("client_version", sa.String(32)),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("approved_at", sa.DateTime),
        sa.Column("revoked_at", sa.DateTime),
        sa.Column("last_seen_at", sa.DateTime),
        sa.Column("last_ip", sa.String(64)),
        sa.UniqueConstraint("device_uid", name="uq_device_uid"),
        sa.UniqueConstraint("token_hash", name="uq_device_token"),
        sa.Index("ix_devices_status", "status"),
        sa.Index("ix_devices_employee_id", "employee_id"),
        **TABLE_OPTS,
    )
    op.create_table(
        "status_history",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False),
        sa.Column("device_id", sa.Integer, sa.ForeignKey("devices.id", ondelete="SET NULL")),
        sa.Column("client_event_id", sa.BigInteger),
        sa.Column("from_status", sa.String(16)),
        sa.Column("to_status", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(255)),
        sa.Column("occurred_at", sa.DateTime, nullable=False),
        sa.Column("ip_address", sa.String(64)),
        sa.UniqueConstraint("device_id", "client_event_id", name="uq_history_device_event"),
        sa.Index("ix_history_employee_time", "employee_id", "occurred_at"),
        **TABLE_OPTS,
    )
    op.create_table(
        "daily_summary",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False),
        sa.Column("device_id", sa.Integer, sa.ForeignKey("devices.id", ondelete="SET NULL")),
        sa.Column("day", sa.Date, nullable=False),
        sa.Column("active_seconds", sa.Float, nullable=False, server_default="0"),
        sa.Column("idle_seconds", sa.Float, nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint("employee_id", "device_id", "day", name="uq_daily_employee_device_day"),
        sa.Index("ix_daily_day", "day"),
        **TABLE_OPTS,
    )
    op.create_table(
        "screenshots",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False),
        sa.Column("device_id", sa.Integer, sa.ForeignKey("devices.id", ondelete="SET NULL")),
        sa.Column("client_shot_id", sa.BigInteger, nullable=False),
        sa.Column("capture_request_id", sa.Integer),
        sa.Column("reason", sa.String(255)),
        sa.Column("taken_at", sa.DateTime, nullable=False),
        sa.Column("cloudinary_public_id", sa.String(255), nullable=False),
        sa.Column("cloudinary_url", sa.String(512), nullable=False),
        sa.Column("width", sa.Integer),
        sa.Column("height", sa.Integer),
        sa.Column("bytes", sa.Integer),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint("device_id", "client_shot_id", name="uq_screenshot_device_shot"),
        sa.Index("ix_screenshot_employee_time", "employee_id", "taken_at"),
        sa.Index("ix_screenshot_taken", "taken_at"),
        **TABLE_OPTS,
    )
    op.create_table(
        "capture_requests",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False),
        sa.Column("device_id", sa.Integer, sa.ForeignKey("devices.id", ondelete="SET NULL")),
        sa.Column("requested_by", sa.Integer, sa.ForeignKey("admin_users.id", ondelete="SET NULL")),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("detail", sa.String(255)),
        sa.Column("requested_at", sa.DateTime, nullable=False),
        sa.Column("delivered_at", sa.DateTime),
        sa.Column("completed_at", sa.DateTime),
        sa.Column("screenshot_id", sa.Integer, sa.ForeignKey("screenshots.id", ondelete="SET NULL", name="fk_capture_screenshot")),
        sa.Index("ix_capture_employee_status", "employee_id", "status"),
        **TABLE_OPTS,
    )
    op.create_table(
        "client_sync_state",
        sa.Column("device_id", sa.Integer, sa.ForeignKey("devices.id", ondelete="CASCADE"), primary_key=True,
                  autoincrement=False),
        sa.Column("last_totals_day", sa.Date),
        sa.Column("last_sync_at", sa.DateTime),
        **TABLE_OPTS,
    )


def downgrade() -> None:
    for table in ("client_sync_state", "capture_requests", "screenshots", "daily_summary", "status_history",
                  "devices", "employees", "tracker_settings", "admin_sessions", "admin_users"):
        op.drop_table(table)
