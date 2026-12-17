"""Authenticated Companion turn scope and access checks."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException

from app.models.care import Caregiver, Person
from app.models.caregiver_access import CaregiverAccessGrant
from app.services.caregiver_permissions import require_caregiver_permission


@dataclass(frozen=True)
class CompanionAccessScope:
    person_id: str
    caregiver_id: str
    person: Person
    caregiver: Caregiver
    access_grant: CaregiverAccessGrant
    can_view_documents: bool


def authorize_companion_scope(
    db: Any,
    *,
    person_id: str,
    caregiver_id: str,
    requested_person_id: str,
) -> CompanionAccessScope:
    """Resolve the exact person/caregiver pair and permissions before any retrieval."""
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    can_view_documents = True
    try:
        require_caregiver_permission(db, person_id, caregiver_id, "view_documents")
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
        can_view_documents = False
    if requested_person_id != person_id:
        raise HTTPException(
            status_code=403,
            detail="This session is not authorised for that care record",
        )

    person = db.query(Person).filter_by(id=person_id).first()
    caregiver = db.query(Caregiver).filter_by(
        id=caregiver_id, person_id=person_id
    ).first()
    access_grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id == caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).first()
    if person is None or caregiver is None or access_grant is None:
        raise HTTPException(status_code=403, detail="Care record session is invalid")
    return CompanionAccessScope(
        person_id=str(person_id),
        caregiver_id=str(caregiver_id),
        person=person,
        caregiver=caregiver,
        access_grant=access_grant,
        can_view_documents=can_view_documents,
    )
