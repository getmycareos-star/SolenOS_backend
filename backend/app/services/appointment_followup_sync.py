"""Sync explicit appointment follow-ups into the existing Open Loop record."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.care import Evidence

from app.models.open_loop import OpenLoopRecord, OpenLoopEvent, OpenLoopOccurrence, OpenLoopDependency
from app.services.task_context_engine import seed_task_context_contract, evidence_context_refs

SOURCE_TYPE = "appointment_workspace_follow_up"


def _healthcare_followups(payload: dict) -> list[dict]:
    """Derive actionable, source-linked follow-ups from structured healthcare notes.

    These are coordination prompts, not clinical conclusions. A caregiver-
    reported status never verifies that a test was interpreted or an action
    completed. Stable item IDs keep the same Open Loop across revisions.
    """
    interaction = payload.get("healthcareInteraction")
    if not isinstance(interaction, dict):
        return []

    derived: list[dict] = []
    source_context = {
        "healthcare_interaction_type": interaction.get("type"),
        "healthcare_provider": interaction.get("provider"),
        "healthcare_facility": interaction.get("facility"),
        "healthcare_interaction_occurred_at": interaction.get("occurred_at"),
    }
    definitions = (
        (
            "investigations",
            "name",
            {
                "recommended": "Confirm whether the investigation was ordered",
                "ordered": "Check whether the investigation has been scheduled",
                "scheduled": "Check whether the investigation took place",
                "collected": "Check whether the investigation result is available",
                "pending": "Check whether the investigation result is available",
                "result_available": "Review the available investigation result with the care team",
                "reviewed": "Confirm the documented next step for the investigation result",
                "action_documented": "Check whether the documented next action has been completed",
                "cancelled": "Clarify why the investigation was cancelled and what happens next",
                "unknown": "Clarify the investigation status",
            },
            set(),
        ),
        (
            "referrals",
            "specialty_or_provider",
            {
                "recommended": "Confirm whether the referral was issued",
                "issued": "Confirm whether the referral was sent",
                "sent": "Confirm that the receiving provider received the referral",
                "receipt_confirmed": "Arrange the referral appointment",
                "scheduled": "Confirm the referral appointment took place",
                "completed": "Review the reported referral outcome and check whether another step remains",
                "declined": "Clarify the next step after the referral was declined",
                "cancelled": "Clarify the next step after the referral was cancelled",
                "unknown": "Clarify the referral status",
            },
            set(),
        ),
    )

    for collection, label_key, action_by_status, terminal_statuses in definitions:
        items = interaction.get(collection)
        if not isinstance(items, list):
            continue
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            label = item.get(label_key)
            if not isinstance(label, str) or not label.strip():
                continue
            status_value = item.get("status", "unknown")
            status = status_value.strip().casefold() if isinstance(status_value, str) else "unknown"
            explicit_action = item.get("next_action")
            action = explicit_action.strip() if isinstance(explicit_action, str) and explicit_action.strip() else (
                action_by_status.get(status, f"Clarify the status of {label.strip()}")
            )
            # A reported referral completion is not verified resolution.
            # Investigation review is not the same as completing its next step.
            reported_status = (
                "completed"
                if collection == "referrals" and status == "completed"
                else "open"
            )
            if not (isinstance(explicit_action, str) and explicit_action.strip()):
                action = f"{action}: {label.strip()}"
            raw_id = item.get("id")
            if isinstance(raw_id, str) and raw_id.strip():
                stable_id = raw_id.strip()
            else:
                material = f"{collection}:{label.strip().casefold()}"
                stable_id = hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]
            evidence_ids = item.get("evidence_ids") or []
            if isinstance(evidence_ids, str):
                evidence_ids = [evidence_ids]
            if not isinstance(evidence_ids, list):
                evidence_ids = []
            derived.append({
                "id": f"healthcare-{collection}-{stable_id}",
                "action": action[:4000],
                "owner": item.get("owner"),
                "owner_role": item.get("owner_role"),
                "due": item.get("due_at"),
                "timezone": item.get("timezone"),
                "status": reported_status,
                "evidence_ids": evidence_ids,
                "healthcare_source_category": collection,
                "healthcare_source_status": status,
                **source_context,
            })

    # Narrative recommendations and discharge instructions do not become
    # actions by default. An explicit follow-up flag creates a continuity item;
    # if the concrete action is missing, preserve that gap as a clarification
    # action instead of silently dropping the required follow-up.
    for collection in ("recommendations", "discharge_instructions"):
        items = interaction.get(collection)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or item.get("follow_up_required") is not True:
                continue
            label = item.get("text") or item.get("label") or collection
            raw_action = item.get("next_action")
            action = (
                raw_action.strip()
                if isinstance(raw_action, str) and raw_action.strip()
                else f"Clarify the next step for: {str(label).strip()}"
            )
            raw_id = item.get("id")
            stable_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else hashlib.sha256(
                f"{collection}:{str(label).casefold()}".encode("utf-8")
            ).hexdigest()[:24]
            evidence_ids = item.get("evidence_ids") or []
            if isinstance(evidence_ids, str):
                evidence_ids = [evidence_ids]
            if not isinstance(evidence_ids, list):
                evidence_ids = []
            derived.append({
                "id": f"healthcare-{collection}-{stable_id}",
                "action": action.strip()[:4000],
                "owner": item.get("owner"),
                "owner_role": item.get("owner_role"),
                "due": item.get("due_at"),
                "timezone": item.get("timezone"),
                "status": "open",
                "evidence_ids": evidence_ids,
                "healthcare_source_category": collection,
                "healthcare_source_status": "follow_up_required",
                **source_context,
            })
    # Unanswered consultation questions are continuity work too. Preserve
    # who is expected to answer and do not mark a reported answer verified.
    question_actions = {
        "open": "Ask the recorded answerer about this question",
        "awaiting_response": "Follow up with the recorded answerer about this question",
        "answered": "Review the reported answer and confirm whether the question is resolved",
        "unable_to_confirm": "Record what remains unknown and agree the next step",
        "withdrawn": "Confirm whether this question is no longer relevant",
        "unknown": "Clarify whether this question still needs an answer",
    }
    questions = interaction.get("questions")
    if isinstance(questions, list):
        for question in questions:
            if not isinstance(question, dict):
                continue
            question_text = question.get("question")
            if not isinstance(question_text, str) or not question_text.strip():
                continue
            raw_status = question.get("status", "unknown")
            status = raw_status.strip().casefold() if isinstance(raw_status, str) else "unknown"
            explicit_action = question.get("next_action")
            action = explicit_action.strip() if isinstance(explicit_action, str) and explicit_action.strip() else (
                question_actions.get(status, "Clarify the status of this question")
            )
            if not (isinstance(explicit_action, str) and explicit_action.strip()):
                action = f"{action}: {question_text.strip()}"
            raw_id = question.get("id")
            stable_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else hashlib.sha256(
                f"questions:{question_text.strip().casefold()}".encode("utf-8")
            ).hexdigest()[:24]
            # "Answered" is only a caregiver-reported state. Keep a review
            # loop open until the answer and its consequence are reconciled.
            # "Withdrawn" is intentionally omitted: reconciliation cancels the
            # prior loop as no longer present, without recording it as resolved.
            if status == "withdrawn":
                continue
            evidence_ids = question.get("evidence_ids") or []
            if isinstance(evidence_ids, str):
                evidence_ids = [evidence_ids]
            if not isinstance(evidence_ids, list):
                evidence_ids = []
            derived.append({
                "id": f"healthcare-questions-{stable_id}",
                "action": action[:4000],
                "owner": question.get("owner"),
                "owner_role": question.get("owner_role"),
                "due": question.get("due_at"),
                "timezone": question.get("timezone"),
                "status": "completed" if status == "answered" else "open",
                "evidence_ids": evidence_ids,
                "healthcare_source_category": "questions",
                "healthcare_source_status": status,
                **source_context,
                "intended_answerer_role": question.get("intended_answerer_role"),
                "intended_answerer_label": question.get("intended_answerer_label"),
            })
    return derived


def _aware_due(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _timezone_label(value, explicit_timezone=None):
    """Persist an IANA zone when supplied; otherwise retain the source UTC offset."""
    if explicit_timezone is not None:
        if not isinstance(explicit_timezone, str) or not explicit_timezone.strip():
            raise HTTPException(status_code=422, detail="Follow-up timezone must be a valid IANA timezone")
        try:
            ZoneInfo(explicit_timezone.strip())
        except (ZoneInfoNotFoundError, ValueError):
            raise HTTPException(status_code=422, detail="Follow-up timezone must be a valid IANA timezone")
        return explicit_timezone.strip()
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return str(parsed.tzinfo)


def _snapshot(loop):
    return {
        "id": loop.id, "person_id": loop.person_id, "caregiver_id": loop.caregiver_id,
        "loop_type": loop.loop_type, "title": loop.title, "description": loop.description,
        "status": loop.status, "dependency_blocked": bool(loop.dependency_blocked), "owner_role": loop.owner_role, "owner_label": loop.owner_label,
        "source_type": loop.source_type, "source_id": loop.source_id,
        "deadline_at": loop.deadline_at.isoformat() if loop.deadline_at else None,
        "deadline_source": loop.deadline_source, "evidence": loop.evidence or [],
        "version": loop.version,
    }


def sync_appointment_followups(
    db: Session, *, person_id: str, caregiver_id: str, workspace_id: str, payload: dict,
    appointment_id: str | None = None, workspace_revision_id: str | None = None,
    workspace_revision_number: int | None = None,
) -> dict[str, int]:
    """Maintain source-linked Open Loops for explicit follow-ups in a saved workspace.

    The caller owns the transaction. Removal cancels, but never completes, a loop.
    A later reappearance reopens only a loop cancelled by this synchronizer.
    """
    # Serialize appointment-derived follow-up reconciliation with dependency
    # graph changes for this person. This uses the same PostgreSQL advisory key
    # as Open Loop create/close/reopen/dependency mutations.
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": f"open-loop-dependency-graph:{person_id}"},
        )
    raw = payload.get("followUps", payload.get("follow_ups", []))
    if not isinstance(raw, list):
        raw = []
    # Merge derived healthcare follow-through into the existing source-linked
    # Open Loop workflow. No second task store or direct LCR assertion is created.
    raw = list(raw) + _healthcare_followups(payload)
    current_source_ids: set[str] = set()
    seen_client_ids: set[str] = set()
    created = updated = cancelled = 0
    now = datetime.now(timezone.utc)

    for item in raw:
        if not isinstance(item, dict):
            raise HTTPException(status_code=422, detail="Each appointment follow-up must be an object")
        action = item.get("action")
        if not isinstance(action, str) or not action.strip():
            raise HTTPException(status_code=422, detail="Each appointment follow-up needs a non-empty action")
        raw_follow_up_id = item.get("id")
        if raw_follow_up_id is not None:
            if (
                not isinstance(raw_follow_up_id, str)
                or not raw_follow_up_id.strip()
                or len(raw_follow_up_id.strip()) > 200
            ):
                raise HTTPException(
                    status_code=422,
                    detail="Appointment follow-up IDs must be non-empty strings of at most 200 characters",
                )
            normalized_id = raw_follow_up_id.strip()
            if normalized_id in seen_client_ids:
                raise HTTPException(
                    status_code=422,
                    detail="Appointment follow-up IDs must be unique within a workspace revision",
                )
            seen_client_ids.add(normalized_id)
        title = " ".join(action.split())[:240]
        raw_follow_up_id = item.get("id")
        if raw_follow_up_id is not None:
            if (
                not isinstance(raw_follow_up_id, str)
                or not raw_follow_up_id.strip()
                or len(raw_follow_up_id.strip()) > 200
            ):
                raise HTTPException(
                    status_code=422,
                    detail="Appointment follow-up IDs must be non-empty strings of at most 200 characters",
                )
            # The client-generated item ID is stable across workspace revisions.
            # Hash it before embedding it in source_id; changing the action text
            # must update the same commitment, not cancel it and create another.
            identity_material = "follow-up-id:" + raw_follow_up_id.strip()
        else:
            # Preserve compatibility for older clients that did not send item IDs.
            identity_material = "legacy-title:" + title.casefold()
        stable_key = hashlib.sha256(identity_material.encode("utf-8")).hexdigest()[:24]
        source_id = f"{workspace_id}:{stable_key}"
        if source_id in current_source_ids:
            continue
        current_source_ids.add(source_id)
        owner = item.get("owner_label", item.get("owner"))
        owner_label = owner.strip()[:200] if isinstance(owner, str) and owner.strip() else None
        raw_owner_role = item.get("owner_role")
        # SolenOS owns tracking and reassessment; an absent action owner stays
        # explicitly unassigned rather than being silently pushed onto the
        # caregiver who entered the appointment note.
        owner_role = (
            raw_owner_role.strip()[:100]
            if isinstance(raw_owner_role, str) and raw_owner_role.strip()
            else "unassigned"
        )
        due_text = item.get("due") if isinstance(item.get("due"), str) else None
        due_at = _aware_due(due_text)
        source_status = item.get("status") if isinstance(item.get("status"), str) else "not_recorded"
        reported_complete = source_status.strip().casefold() in {"completed", "complete", "done"}
        needs_clarification = source_status.strip().casefold() in {"needs_clarification", "blocked"}
        clarification_question = item.get("clarification_question", item.get("question"))
        necessity_rationale = item.get("necessity_rationale")
        decision_dependency = item.get("decision_dependency")
        raw_evidence_ids = item.get("evidence_ids") or []
        if isinstance(raw_evidence_ids, str):
            raw_evidence_ids = [raw_evidence_ids]
        if not isinstance(raw_evidence_ids, list):
            raw_evidence_ids = []
        clarification_evidence_ids = list(dict.fromkeys(
            value.strip() for value in raw_evidence_ids
            if isinstance(value, str) and value.strip()
        ))
        if needs_clarification:
            if not (
                isinstance(clarification_question, str)
                and clarification_question.strip().endswith("?")
                and isinstance(necessity_rationale, str) and necessity_rationale.strip()
                and isinstance(decision_dependency, str) and decision_dependency.strip()
                and clarification_evidence_ids
            ):
                raise HTTPException(
                    status_code=422,
                    detail="A blocked appointment follow-up needs a specific question, reason, decision dependency, and same-record evidence IDs",
                )
        if clarification_evidence_ids:
            found_evidence_ids = {
                str(row[0]) for row in db.query(Evidence.id).filter(
                    Evidence.person_id == person_id,
                    Evidence.id.in_(clarification_evidence_ids),
                ).all()
            }
            if found_evidence_ids != set(clarification_evidence_ids):
                raise HTTPException(
                    status_code=422,
                    detail="Appointment follow-up evidence must belong to this care record",
                )
        evidence = [{
            "record_type": "appointment_workspace", "record_id": workspace_id,
            "workspace_revision_id": workspace_revision_id,
            "workspace_revision_number": workspace_revision_number,
            "appointment_id": appointment_id,
            "source_type": SOURCE_TYPE, "reported_owner": owner_label,
            "reported_owner_role": owner_role,
            "healthcare_source_category": item.get("healthcare_source_category"),
            "healthcare_source_status": item.get("healthcare_source_status"),
            "intended_answerer_role": item.get("intended_answerer_role"),
            "intended_answerer_label": item.get("intended_answerer_label"),
            "healthcare_interaction_type": item.get("healthcare_interaction_type"),
            "healthcare_provider": item.get("healthcare_provider"),
            "healthcare_facility": item.get("healthcare_facility"),
            "healthcare_interaction_occurred_at": item.get("healthcare_interaction_occurred_at"),
            "reported_due": due_text, "reported_status": source_status,
            "evidence_ids": clarification_evidence_ids,
            "clarification_assessment": ({
                "question": clarification_question.strip(),
                "necessity_rationale": necessity_rationale.strip(),
                "decision_dependency": decision_dependency.strip(),
                "intended_answerer_role": (
                    item.get("intended_answerer_role").strip()
                    if isinstance(item.get("intended_answerer_role"), str) and item.get("intended_answerer_role").strip()
                    else "not_known"
                ),
            } if needs_clarification else None),
            "epistemic_status": "caregiver_reported",
            "interpretation_limit": "A reported follow-up is not proof that the action was completed or that the reported owner accepted responsibility.",
        }]
        # The source fingerprint covers every field that changes the
        # meaning or evidentiary basis of this commitment. A stable ID alone
        # must not hide changed clarification requirements or source evidence.
        fingerprint_payload = {
            "title": title,
            "workspace_revision_id": workspace_revision_id,
            "workspace_revision_number": workspace_revision_number,
            "owner": owner_label,
            "owner_role": owner_role,
            "due": due_text,
            "timezone": item.get("timezone"),
            "status": source_status,
            "healthcare_source_category": item.get("healthcare_source_category"),
            "healthcare_source_status": item.get("healthcare_source_status"),
            "intended_answerer_role": item.get("intended_answerer_role"),
            "intended_answerer_label": item.get("intended_answerer_label"),
            "healthcare_interaction_type": item.get("healthcare_interaction_type"),
            "healthcare_provider": item.get("healthcare_provider"),
            "healthcare_facility": item.get("healthcare_facility"),
            "healthcare_interaction_occurred_at": item.get("healthcare_interaction_occurred_at"),
            "evidence_ids": sorted(clarification_evidence_ids),
            "clarification_assessment": evidence[0].get("clarification_assessment"),
        }
        fingerprint = hashlib.sha256(json.dumps(
            fingerprint_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")).hexdigest()

        loop = db.query(OpenLoopRecord).filter(
            OpenLoopRecord.person_id == person_id,
            OpenLoopRecord.loop_type == "follow_up",
            OpenLoopRecord.source_type == SOURCE_TYPE,
            OpenLoopRecord.source_id == source_id,
        ).with_for_update().first()

        if loop is None:
            loop = OpenLoopRecord(
                person_id=person_id, caregiver_id=caregiver_id, loop_type="follow_up",
                title=title, description=title, status="blocked" if needs_clarification else "open",
                dependency_blocked=False,
                outcome_status="outcome_reported" if reported_complete else "outcome_unknown",
                outcome_evidence=evidence if reported_complete else [],
                verification_rule=(
                    "Completion was reported in the appointment workspace; keep it reported until supported by completion evidence."
                    if reported_complete else None
                ),
                owner_role=owner_role, owner_label=owner_label, source_type=SOURCE_TYPE, source_id=source_id,
                source_fingerprint=fingerprint, evidence=evidence, uncertainty="reported",
                deadline_at=due_at, deadline_source="explicit_user" if due_at else None,
                deadline_timezone=_timezone_label(due_text, item.get("timezone")),
                priority="normal",
                priority_reasons=["Explicit follow-up recorded in an appointment workspace"],
                version=1, created_at=now, updated_at=now,
            )
            db.add(loop)
            db.flush()
            db.add(OpenLoopOccurrence(
                loop_id=loop.id, person_id=person_id, caregiver_id=caregiver_id,
                source_type=SOURCE_TYPE, source_id=source_id,
                source_fingerprint=fingerprint, evidence=evidence,
            ))
            db.add(OpenLoopEvent(
                loop_id=loop.id, person_id=person_id, caregiver_id=caregiver_id,
                event_type="created_from_appointment_follow_up", before_state=None,
                after_state=_snapshot(loop), evidence=evidence, actor="solenos_reconciliation",
            ))
            seed_task_context_contract(
                db, loop=loop, caregiver_id=caregiver_id,
                context_refs=[
                    {"type": "appointment_workspace", "id": workspace_id},
                    *([{"type": "appointment", "id": appointment_id}] if appointment_id else []),
                    *evidence_context_refs(evidence),
                ],
                context_note=(
                    "This responsibility was explicitly recorded in an appointment workspace. "
                    "The saved follow-up is not proof that an appointment was booked or that the action was completed."
                ),
                expectations=[{
                    "id": "follow-up-outcome",
                    "outcome": "The recorded follow-up is addressed and its actual outcome is saved.",
                    "acceptance_criteria": [
                        "The action taken and its outcome are recorded in the care record.",
                        "The outcome is supported by a saved source, or the caregiver records why the action no longer applies.",
                    ],
                }],
                change_reason="Initial task and outcome contract inherited from an explicitly saved appointment follow-up.",
                due_at=due_at,
                replace_system_default_expectations=True,
            )
            created += 1
            continue

        before = _snapshot(loop)
        if loop.status in {"closed", "cancelled"}:
            if not str(loop.cancellation_reason or "").startswith("source_removed_from_appointment_workspace"):
                continue
            loop.status = "open"
            loop.closed_at = None
            loop.cancellation_reason = None
            loop.closure_result = None
            loop.closure_actor = None
            loop.closure_evidence = []
        loop.title = title
        loop.description = title
        mandatory_edges = db.query(OpenLoopDependency).filter(
            OpenLoopDependency.person_id == person_id,
            OpenLoopDependency.dependent_id == loop.id,
            OpenLoopDependency.removed_at.is_(None),
            OpenLoopDependency.mandatory.is_(True),
        ).all()
        unresolved_prerequisite = False
        for edge in mandatory_edges:
            prerequisite = db.query(OpenLoopRecord).filter(
                OpenLoopRecord.person_id == person_id,
                OpenLoopRecord.id == edge.prerequisite_id,
            ).first()
            if prerequisite is None or prerequisite.status != "closed" or prerequisite.dependency_review_required:
                unresolved_prerequisite = True
                break
        if needs_clarification:
            loop.status = "blocked"
            # This block comes from the appointment source's unresolved
            # clarification, not from the dependency graph.
            loop.dependency_blocked = False
        elif unresolved_prerequisite:
            # A reappearing or revised follow-up cannot bypass prerequisites.
            loop.status = "blocked"
            loop.dependency_blocked = True
        elif loop.status == "blocked" and (
            loop.dependency_blocked or loop.source_type == SOURCE_TYPE
        ) and not loop.missing_information and loop.loop_type != "contradiction":
            loop.status = "open"
            loop.dependency_blocked = False
        loop.owner_role = owner_role
        loop.owner_label = owner_label
        loop.deadline_at = due_at
        loop.deadline_source = "explicit_user" if due_at else None
        loop.deadline_timezone = _timezone_label(due_text, item.get("timezone"))
        loop.source_fingerprint = fingerprint
        # A later workspace edit is not authority to erase an independently
        # verified outcome. Workspace completion remains a report only.
        if loop.outcome_status != "outcome_verified":
            loop.outcome_status = "outcome_reported" if reported_complete else "outcome_unknown"
            loop.outcome_evidence = (
                list(loop.outcome_evidence or []) + [item for item in evidence if item not in (loop.outcome_evidence or [])]
                if reported_complete else []
            )
            loop.verification_rule = (
                "Completion was reported in the appointment workspace; keep it reported until supported by completion evidence."
                if reported_complete else None
            )
        existing_evidence = list(loop.evidence or [])
        for evidence_item in evidence:
            if evidence_item not in existing_evidence:
                existing_evidence.append(evidence_item)
        loop.evidence = existing_evidence
        loop.updated_at = now
        loop.version = (loop.version or 0) + 1
        db.add(OpenLoopEvent(
            loop_id=loop.id, person_id=person_id, caregiver_id=caregiver_id,
            event_type="source_reconciled", before_state=before,
            after_state=_snapshot(loop), evidence=evidence, actor="solenos_reconciliation",
        ))
        seed_task_context_contract(
            db, loop=loop, caregiver_id=caregiver_id,
            context_refs=[
                {"type": "appointment_workspace", "id": workspace_id},
                *([{"type": "appointment", "id": appointment_id}] if appointment_id else []),
                *evidence_context_refs(evidence),
            ],
            context_note=(
                "This responsibility was explicitly recorded in an appointment workspace. "
                "The saved follow-up is not proof that an appointment was booked or that the action was completed."
            ),
            expectations=[{
                "id": "follow-up-outcome",
                "outcome": "The recorded follow-up is addressed and its actual outcome is saved.",
                "acceptance_criteria": [
                    "The action taken and its outcome are recorded in the care record.",
                    "The outcome is supported by a saved source, or the caregiver records why the action no longer applies.",
                ],
            }],
            change_reason="Initial task and outcome contract inherited from an explicitly saved appointment follow-up.",
            due_at=due_at,
            replace_system_default_expectations=True,
        )
        updated += 1

    prior_loops = db.query(OpenLoopRecord).filter(
        OpenLoopRecord.person_id == person_id,
        OpenLoopRecord.loop_type == "follow_up", OpenLoopRecord.source_type == SOURCE_TYPE,
        OpenLoopRecord.source_id.like(f"{workspace_id}:%"),
        OpenLoopRecord.status.notin_(["closed", "cancelled"]),
    ).with_for_update().all()
    for loop in prior_loops:
        if loop.source_id in current_source_ids:
            continue
        before = _snapshot(loop)
        loop.status = "cancelled"
        loop.cancellation_reason = "source_removed_from_appointment_workspace: removed from a later saved revision; not marked completed"
        loop.closure_result = "cancelled_not_resolved"
        loop.closure_actor = "solenos_reconciliation"
        loop.closed_at = now
        loop.updated_at = now
        loop.version = (loop.version or 0) + 1
        db.add(OpenLoopEvent(
            loop_id=loop.id, person_id=person_id, caregiver_id=caregiver_id,
            event_type="source_follow_up_removed", before_state=before,
            after_state=_snapshot(loop),
            evidence=[{"record_type": "appointment_workspace", "record_id": workspace_id,
                       "appointment_id": appointment_id,
                       "reason": "Absent from latest saved workspace revision",
                       "outcome": "cancelled_not_resolved"}],
            actor="solenos_reconciliation",
        ))
        cancelled += 1
    db.flush()
    return {"created": created, "updated": updated, "cancelled_not_completed": cancelled}
