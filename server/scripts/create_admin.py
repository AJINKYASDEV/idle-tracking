"""Create an admin account, or reset an existing admin's password.

    python -m server.scripts.create_admin --email you@company.com

The password is prompted for (never passed on the command line, so it
doesn't end up in shell history). Uses the same DB_* env vars as the server.
"""

from __future__ import annotations

import argparse
import getpass
import sys

from fastapi import HTTPException
from sqlalchemy import delete, select

from server.app.db import session_scope
from server.app.models import AdminSession, AdminUser
from server.app.security import hash_password, utcnow, validate_new_password


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--email", required=True)
    args = parser.parse_args()
    email = args.email.strip().lower()

    password = getpass.getpass("New password: ")
    if password != getpass.getpass("Confirm password: "):
        print("Passwords do not match.", file=sys.stderr)
        return 1
    try:
        validate_new_password(password)
    except HTTPException as exc:
        print(exc.detail, file=sys.stderr)
        return 1

    now = utcnow()
    with session_scope() as db:
        admin = db.scalar(select(AdminUser).where(AdminUser.email == email))
        if admin is None:
            db.add(AdminUser(email=email, password_hash=hash_password(password), created_at=now, password_changed_at=now))
            print(f"Created admin {email}.")
        else:
            admin.password_hash = hash_password(password)
            admin.password_changed_at = now
            db.execute(delete(AdminSession).where(AdminSession.admin_id == admin.id))
            print(f"Reset password for {email} and signed out its sessions.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
