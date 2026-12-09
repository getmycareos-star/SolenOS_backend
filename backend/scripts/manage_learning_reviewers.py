"""Provision and revoke individual learning reviewer credentials.

Run only from a trusted operator shell with the intended DATABASE_URL:
  python scripts/manage_learning_reviewers.py create --reviewer-id alice --role reviewer --expires-days 90 --confirm-database solenos --operator-id ops-owner
  python scripts/manage_learning_reviewers.py revoke --credential-id <id> --confirm-database solenos --operator-id ops-owner
  python scripts/manage_learning_reviewers.py revoke --reviewer-id alice --confirm-database solenos --operator-id ops-owner

The raw token is printed once and is never stored. Only its SHA-256 hash is persisted.
"""
import argparse
import hashlib
import json
import re
import secrets
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from sqlalchemy import text, or_

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.database import SessionLocal, engine  # noqa: E402
from app.models.learning_system import LearningReviewerCredential  # noqa: E402
from app.models.privacy_delivery import AuditLogEvent  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage individual SolenOS learning reviewer credentials")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create")
    create.add_argument("--reviewer-id", required=True)
    create.add_argument("--confirm-database", required=True, help="Exact PostgreSQL database name returned by current_database()")
    create.add_argument("--operator-id", required=True, help="Audited human operator identity")
    create.add_argument("--role", choices=("admin", "reviewer", "read_only"), default="reviewer")
    create.add_argument("--expires-days", type=int, default=90)
    revoke = sub.add_parser("revoke")
    group = revoke.add_mutually_exclusive_group(required=True)
    group.add_argument("--credential-id")
    group.add_argument("--reviewer-id")
    revoke.add_argument("--confirm-database", required=True, help="Exact PostgreSQL database name returned by current_database()")
    revoke.add_argument("--operator-id", required=True, help="Audited human operator identity")
    args = parser.parse_args()
    operator_id = args.operator_id.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,79}", operator_id):
        raise SystemExit("operator-id must be a non-PII audit slug (2-80 letters, digits, dots, underscores or hyphens).")

    if engine.dialect.name != "postgresql":
        raise SystemExit("Reviewer credential administration requires PostgreSQL.")
    if args.command == "create":
        reviewer_id = args.reviewer_id.strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{1,79}", reviewer_id):
            raise SystemExit("reviewer-id must be a lowercase non-PII slug (2-80 letters, digits, dots, underscores or hyphens).")
        if args.expires_days < 1 or args.expires_days > 365:
            raise SystemExit("expires-days must be between 1 and 365.")
        token = secrets.token_urlsafe(48)
        row = LearningReviewerCredential(
            id=str(uuid.uuid4()),
            reviewer_id=reviewer_id,
            token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
            role=args.role,
            expires_at=datetime.now(timezone.utc) + timedelta(days=args.expires_days),
        )
        with SessionLocal() as db:
            actual_database = db.execute(text("SELECT current_database()")).scalar_one()
            if actual_database != args.confirm_database:
                raise SystemExit(f"Database confirmation mismatch: connected to {actual_database!r}. No credential was created.")
            # Serialize provisioning for this identity and reject a second live
            # credential. One stable reviewer ID must represent one operator.
            lock_key = int.from_bytes(hashlib.sha256(reviewer_id.encode("utf-8")).digest()[:8], "big", signed=True)
            db.execute(text("SELECT pg_advisory_xact_lock(:lock_key)"), {"lock_key": lock_key})
            active_identity = db.query(LearningReviewerCredential.id).filter(
                LearningReviewerCredential.reviewer_id == reviewer_id,
                LearningReviewerCredential.revoked_at.is_(None),
                or_(
                    LearningReviewerCredential.expires_at.is_(None),
                    LearningReviewerCredential.expires_at > datetime.now(timezone.utc),
                ),
            ).first()
            if active_identity is not None:
                raise SystemExit("This reviewer ID already has an active credential. Revoke the existing credential before reissuing.")
            db.add(row)
            db.add(AuditLogEvent(
                actor_id=operator_id,
                subject_id=None, person_id=None, caregiver_id=None,
                action="learning.reviewer_credential.created",
                target_type="learning_reviewer_credential", target_id=row.id,
                occurred_at=datetime.now(timezone.utc), outcome="success",
                policy_version="continuous-learning-reviewer-credentials-v1",
                record_metadata={"reviewer_id": reviewer_id, "role": row.role, "expires_at": row.expires_at.isoformat()},
            ))
            db.commit()
        print(json.dumps({
            "credential_id": row.id,
            "reviewer_id": row.reviewer_id,
            "role": row.role,
            "expires_at": row.expires_at.isoformat(),
            "token": token,
            "warning": "Copy this token now. It cannot be retrieved later.",
        }, sort_keys=True))
        return 0

    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        actual_database = db.execute(text("SELECT current_database()")).scalar_one()
        if actual_database != args.confirm_database:
            raise SystemExit(f"Database confirmation mismatch: connected to {actual_database!r}. No credential was revoked.")
        query = db.query(LearningReviewerCredential).filter(LearningReviewerCredential.revoked_at.is_(None))
        if args.credential_id:
            query = query.filter(LearningReviewerCredential.id == args.credential_id)
        else:
            query = query.filter(LearningReviewerCredential.reviewer_id == args.reviewer_id.strip())
        rows = query.with_for_update().all()
        for row in rows:
            row.revoked_at = now
            db.add(AuditLogEvent(
                actor_id=args.operator_id.strip()[:120],
                subject_id=None, person_id=None, caregiver_id=None,
                action="learning.reviewer_credential.revoked",
                target_type="learning_reviewer_credential", target_id=row.id,
                occurred_at=now, outcome="success",
                policy_version="continuous-learning-reviewer-credentials-v1",
                record_metadata={"reviewer_id": row.reviewer_id, "role": row.role},
            ))
        affected = len(rows)
        db.commit()
    print(json.dumps({"revoked_credentials": affected, "revoked_at": now.isoformat()}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
