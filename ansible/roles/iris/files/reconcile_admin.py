#!/usr/bin/env python3
"""Reconcile the DFIR-IRIS administrator account with desired values.

Runs inside the IRIS app container. In full mode (default), the desired
administrator values are read from the container environment / app config
(IRIS_ADM_*), which Ansible renders from secret_vault.yml. In identity mode
only username/email are reconciled from the JSON payload passed on stdin;
this is used before recreating the app container when the admin login changes,
so IRIS post-init does not create a duplicate administrator account.
"""

import json
import sys

from sqlalchemy import or_

from app import app, bc, db
from app.models.authorization import Group, Organisation, User, UserGroup, UserOrganisation


RESULT_PREFIX = "IRIS_ADMIN_RESULT="


def emit(payload):
    print(RESULT_PREFIX + json.dumps(payload, sort_keys=True))


def fail(message):
    emit({"status": "error", "changed": False, "message": message})
    sys.exit(1)


def read_payload():
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except Exception as exc:
        fail("Invalid JSON payload: {}".format(exc))


def password_matches(stored_hash, password):
    if not stored_hash:
        return False
    try:
        return bool(bc.check_password_hash(stored_hash, password))
    except Exception:
        return False


def find_target(username, email, old_username, old_email):
    for column, value in (
        (User.user, username),
        (User.email, email),
        (User.user, old_username),
        (User.email, old_email),
    ):
        if value:
            user = User.query.filter(column == value).first()
            if user:
                return user

    admins = (
        User.query.join(UserGroup, UserGroup.user_id == User.id)
        .join(Group, Group.group_id == UserGroup.group_id)
        .filter(Group.group_name == "Administrators")
        .all()
    )
    if len(admins) == 1:
        return admins[0]
    if len(admins) > 1:
        fail("Multiple administrators found and none match the desired or previous credentials")
    return None


def main():
    payload = read_payload()
    identity_only = payload.get("mode") == "identity"

    if identity_only:
        username = (payload.get("username") or "").strip()
        email = (payload.get("email") or "").strip()
        password = ""
        api_key = ""
    else:
        username = (payload.get("username") or app.config.get("IRIS_ADM_USERNAME") or "administrator").strip()
        email = (payload.get("email") or app.config.get("IRIS_ADM_EMAIL") or "administrator@localhost").strip()
        password = payload.get("password") or app.config.get("IRIS_ADM_PASSWORD") or ""
        api_key = (payload.get("api_key") or app.config.get("IRIS_ADM_API_KEY") or "").strip()
        if not password or not api_key:
            fail("IRIS_ADM_PASSWORD and IRIS_ADM_API_KEY must be configured in the container environment")

    old_username = (payload.get("old_username") or "").strip()
    old_email = (payload.get("old_email") or "").strip()

    if not username or not email:
        fail("username and email are required")

    with app.app_context():
        try:
            admin_group = Group.query.filter_by(group_name="Administrators").first()
            if not admin_group:
                if identity_only:
                    emit({"status": "skipped", "changed": False, "reason": "IRIS database not initialized yet"})
                    return
                fail("Administrators group not found; wait for IRIS initialization to finish")

            target = find_target(username, email, old_username, old_email)

            if target is None:
                if identity_only:
                    emit({"status": "skipped", "changed": False, "reason": "no administrator account found yet"})
                    return
                if User.query.count() > 0:
                    fail("Could not identify the existing DFIR-IRIS administrator account")
                org = Organisation.query.order_by(Organisation.org_id.asc()).first()
                if not org:
                    fail("No organisation found; wait for IRIS initialization to finish")
                target = User(
                    user=username,
                    name=username,
                    email=email,
                    password=bc.generate_password_hash(password.encode("utf8")).decode("utf8"),
                    active=True,
                )
                target.api_key = api_key
                db.session.add(target)
                db.session.commit()
                db.session.add(UserGroup(user_id=target.id, group_id=admin_group.group_id))
                db.session.add(UserOrganisation(user_id=target.id, org_id=org.org_id, is_primary_org=True))
                db.session.commit()
                emit({
                    "status": "ok",
                    "changed": True,
                    "changes": ["created", "password", "api_key"],
                    "api_key_changed": True,
                    "user_id": target.id,
                    "username": target.user,
                    "email": target.email,
                })
                return

            changes = []
            api_key_changed = False

            conflict = User.query.filter(
                User.id != target.id,
                or_(User.user == username, User.email == email),
            ).first()
            if conflict:
                fail(
                    "Desired username/email conflicts with existing user id {} "
                    "({} / {})".format(conflict.id, conflict.user, conflict.email)
                )

            old_login = target.user
            if target.user != username:
                target.user = username
                changes.append("username")
                if not target.name or target.name == old_login:
                    target.name = username

            if target.email != email:
                target.email = email
                changes.append("email")

            if not identity_only:
                if not password_matches(target.password, password):
                    target.password = bc.generate_password_hash(password.encode("utf8")).decode("utf8")
                    changes.append("password")
                if target.api_key != api_key:
                    target.api_key = api_key
                    changes.append("api_key")
                    api_key_changed = True
                if not target.active:
                    target.active = True
                    changes.append("active")

            membership = UserGroup.query.filter_by(user_id=target.id, group_id=admin_group.group_id).first()
            if not membership:
                db.session.add(UserGroup(user_id=target.id, group_id=admin_group.group_id))
                changes.append("admin_group")

            org = Organisation.query.order_by(Organisation.org_id.asc()).first()
            if org:
                org_membership = UserOrganisation.query.filter_by(user_id=target.id, org_id=org.org_id).first()
                has_primary = UserOrganisation.query.filter_by(user_id=target.id, is_primary_org=True).first()
                if not org_membership:
                    db.session.add(UserOrganisation(
                        user_id=target.id,
                        org_id=org.org_id,
                        is_primary_org=not bool(has_primary),
                    ))
                    changes.append("organisation")
                elif not org_membership.is_primary_org and not has_primary:
                    org_membership.is_primary_org = True
                    changes.append("organisation")

            if changes:
                db.session.commit()
            else:
                db.session.rollback()

            emit({
                "status": "ok",
                "changed": bool(changes),
                "changes": changes,
                "api_key_changed": api_key_changed,
                "user_id": target.id,
                "username": target.user,
                "email": target.email,
            })
        except SystemExit:
            raise
        except Exception as exc:
            db.session.rollback()
            fail("Database error: {}".format(exc))


if __name__ == "__main__":
    main()
