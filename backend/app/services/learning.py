from datetime import datetime
from typing import Any
from sqlalchemy.orm import Session
from app.models.memory import (
    ReasoningMemory as ReasoningMemoryModel,
    Observation as ObservationModel,
    LearningEvent as LearningEventModel,
)
from app.models.collaboration import ConsentRecord
from app.models.care import CareEvent as CareEventModel, Insight as InsightModel
from app.models.care_continuity import CareAssertion, CareRecordRelationship
from app.schemas.care_continuity import CareAssertionCreate
from app.services.care_continuity import create_assertion
from app.services.cuaf import record_caregiver_authored_operation
from app.services.caregiver_permissions import require_caregiver_permission


class CorrectionTargetChangedError(ValueError):
    """A correction was prepared against a source version that is no longer current."""


class SavePipelineEvent:
    def __init__(self, step: str, person_id: str, caregiver_id: str | None = None, detail: str = ""):
        self.step = step
        self.person_id = person_id
        self.caregiver_id = caregiver_id
        self.detail = detail
        self.timestamp = datetime.utcnow().isoformat()


class LearningEngine:
    def __init__(self, db: Session):
        self.db = db

    def log_pipeline_event(self, event: SavePipelineEvent):
        """Persist a low-detail product workflow event in the caller's transaction.

        Do not persist event.detail here: callers may pass caregiver or care-recipient
        text. The stable step name is sufficient for operational learning.
        """
        consent = self.db.query(ConsentRecord).filter_by(
            person_id=event.person_id, caregiver_id=event.caregiver_id
        ).first() if event.caregiver_id else None
        if not (consent and consent.revoked_at is None and consent.data_improvement_consent is True):
            return None
        row = LearningEventModel(
            person_id=event.person_id,
            event_type=f"product_pipeline:{event.step}"[:120],
            detail=f"Workflow event: {event.step}"[:500],
            source_type="product_usage",
            source_id=None,
            caregiver_id=event.caregiver_id,
        )
        self.db.add(row)
        self.db.flush()
        return row

    def record_learning_event(
        self,
        person_id: str,
        event_type: str,
        detail: str,
        source_type: str,
        source_id: str = None,
        caregiver_id: str = None,
        *,
        commit: bool = True,
    ):
        event = LearningEventModel(
            person_id=person_id,
            event_type=event_type,
            detail=detail,
            source_type=source_type,
            source_id=source_id,
            caregiver_id=caregiver_id,
        )
        self.db.add(event)
        if commit:
            self.db.commit()

    def after_save(self, person_id: str):
        self.evaluate_understanding(person_id)

    def evaluate_understanding(self, person_id: str):
        """Return a bounded operational learning snapshot; never infer care facts.

        This intentionally performs no LCR writes and does not call an AI model.
        Product-level event ingestion and recurrence scoring live in the separate
        continuous-learning subsystem.
        """
        from datetime import timedelta, timezone
        cutoff = datetime.now(timezone.utc) - timedelta(days=30)
        rows = (
            self.db.query(LearningEventModel.event_type)
            .filter(
                LearningEventModel.person_id == person_id,
                LearningEventModel.source_type == "product_usage",
                LearningEventModel.created_at >= cutoff,
            )
            .order_by(LearningEventModel.created_at.desc())
            .limit(500)
            .all()
        )
        counts = {}
        for (event_type,) in rows:
            counts[event_type] = counts.get(event_type, 0) + 1
        return {"window_days": 30, "event_counts": counts, "care_record_modified": False}

    def apply_correction(
        self, correction, *, commit: bool = True, reconcile: bool = True,
    ):
        """Apply an append-only correction; optionally leave shared reconciliation to the caller.

        API correction processing owns one transaction boundary and invokes the
        shared coordinator once after source mutation and follow-up invalidation.
        Direct service callers retain the historical self-contained behavior.
        """
        target_type = correction.target_type
        target_id = correction.target_id
        corrected_text = correction.corrected_text
        reason = correction.reason
        person_id = correction.person_id

        if target_type == "care_event":
            original = self.db.query(CareEventModel).filter(
                CareEventModel.id == target_id,
                CareEventModel.person_id == person_id,
            ).with_for_update().first()
            if original is None:
                raise ValueError("Correction target event was not found for this care recipient")
            if str(original.description or "") != str(correction.original_text or ""):
                raise CorrectionTargetChangedError(
                    "The original care entry changed after it was opened. Refresh it before correcting."
                )
            require_caregiver_permission(
                self.db, person_id, str(correction.caregiver_id), "correct_records",
            )
            existing_link = self.db.query(CareRecordRelationship).filter(
                CareRecordRelationship.person_id == person_id,
                CareRecordRelationship.source_type == "correction",
                CareRecordRelationship.source_id == correction.id,
                CareRecordRelationship.relationship_type == "corrects",
                CareRecordRelationship.target_type == "care_event",
                CareRecordRelationship.target_id == target_id,
            ).first()
            if existing_link is None and str(original.status or "").casefold() in {
                "superseded", "withdrawn", "retracted", "invalidated", "deleted",
            }:
                raise CorrectionTargetChangedError(
                    "This care entry has already been replaced or withdrawn. Open the latest entry before correcting it."
                )
            cuaf_event_correction_payload = {
                "correction_id": str(correction.id),
                "target_event_id": str(original.id),
                "original_description_sha256": hashlib.sha256(str(original.description or "").encode("utf-8")).hexdigest(),
                "corrected_text_sha256": hashlib.sha256(str(corrected_text).encode("utf-8")).hexdigest(),
                "reason_sha256": hashlib.sha256(str(reason or "").encode("utf-8")).hexdigest(),
            }
            cuaf_event_correction_key = "care-event-correction:" + str(correction.id)
            record_caregiver_authored_operation(
                self.db, person_id=person_id, caregiver_id=str(correction.caregiver_id),
                channel="corrections", intent="correct_existing_care_event",
                operation="care_event.correct",
                source_text="Caregiver submitted a correction to an existing Daily Care source event.",
                payload=cuaf_event_correction_payload,
                idempotency_key=cuaf_event_correction_key,
                context_status="retrieved_partial", execute_now=False,
            )

            # The correction is an append-only relationship. Never rewrite or
            # delete the original caregiver event.
            if existing_link is None:
                self.db.add(CareRecordRelationship(
                    person_id=person_id,
                    source_type="correction",
                    source_id=correction.id,
                    relationship_type="corrects",
                    target_type="care_event",
                    target_id=target_id,
                    provenance=(
                        "Caregiver-submitted correction. The original event remains "
                        "unchanged as history; it is no longer used in current "
                        "assessments until the corrected information is reviewed."
                    ),
                    created_by_caregiver_id=correction.caregiver_id,
                ))
            # A free-text correction is not yet a reviewed replacement event.
            # Retire the old event from current calculations and reassess its
            # dependent findings in the same caller-owned transaction.
            original.status = "superseded"
            self.db.flush()
            persisted_correction_link = self.db.query(CareRecordRelationship.id).filter(
                CareRecordRelationship.person_id == person_id,
                CareRecordRelationship.source_type == "correction",
                CareRecordRelationship.source_id == correction.id,
                CareRecordRelationship.relationship_type == "corrects",
                CareRecordRelationship.target_type == "care_event",
                CareRecordRelationship.target_id == target_id,
            ).first()
            if original.status != "superseded" or persisted_correction_link is None:
                raise RuntimeError("The caregiver source-event correction could not be verified")
            governed_event_correction = record_caregiver_authored_operation(
                self.db, person_id=person_id, caregiver_id=str(correction.caregiver_id),
                channel="corrections", intent="correct_existing_care_event",
                operation="care_event.correct",
                source_text="Caregiver submitted a correction to an existing Daily Care source event.",
                payload=cuaf_event_correction_payload,
                idempotency_key=cuaf_event_correction_key,
                result={"target_event_id": str(target_id), "correction_id": str(correction.id)},
                context_status="retrieved_partial", execute_now=True,
            )
            if not governed_event_correction.get("execution") or governed_event_correction["execution"].status != "verified":
                raise RuntimeError("CUAF could not verify the caregiver source-event correction")
            if reconcile:
                from app.services.care_continuity_execution import execute_care_continuity_reconciliation
                execute_care_continuity_reconciliation(
                    self.db,
                    person_id,
                    workflow="caregiver_correction_applied",
                    correction_id=str(correction.id),
                    source_event_id=str(target_id),
                )
            if commit:
                self.db.commit()
            return

        if target_type == "care_assertion":
            original = self.db.query(CareAssertion).filter(
                CareAssertion.id == target_id,
                CareAssertion.person_id == person_id,
            ).with_for_update().first()
            if original is None:
                raise ValueError("Correction target assertion was not found for this care recipient")
            if str(original.asserted_value or "") != str(correction.original_text or ""):
                raise CorrectionTargetChangedError(
                    "The care detail changed after it was opened. Refresh it before correcting."
                )
            require_caregiver_permission(
                self.db, person_id, str(correction.caregiver_id), "correct_records",
            )
            existing_link = self.db.query(CareRecordRelationship).filter(
                CareRecordRelationship.person_id == person_id,
                CareRecordRelationship.source_type == "correction",
                CareRecordRelationship.source_id == correction.id,
                CareRecordRelationship.relationship_type == "corrects",
                CareRecordRelationship.target_type == "care_assertion",
            ).first()
            if existing_link is None and str(original.assertion_status or "").casefold() in {
                "superseded", "withdrawn", "retracted", "rejected",
            }:
                raise CorrectionTargetChangedError(
                    "This care detail has already been replaced or withdrawn. Open the latest entry before correcting it."
                )
            cuaf_correction_payload = {
                "correction_id": str(correction.id),
                "target_assertion_id": str(original.id),
                # PostgreSQL's assertion trigger independently binds both
                # halves of a correction to this exact approval. Hash-only
                # metadata is not sufficient to authorize a row mutation.
                "previous_assertion_id": str(original.id),
                "expected_asserted_value": str(original.asserted_value),
                "expected_assertion_status": str(original.assertion_status),
                "asserted_value": str(corrected_text),
                "subject_id": str(original.subject_id),
                "subject_type": str(original.subject_type),
                "field": str(original.field),
                "assertion_kind": str(original.assertion_kind),
                "original_value_sha256": hashlib.sha256(str(original.asserted_value).encode("utf-8")).hexdigest(),
                "corrected_value_sha256": hashlib.sha256(str(corrected_text).encode("utf-8")).hexdigest(),
                "reason_sha256": hashlib.sha256(str(reason or "").encode("utf-8")).hexdigest(),
            }
            cuaf_correction_key = "care-assertion-correction:" + str(correction.id)
            governed_correction = record_caregiver_authored_operation(
                self.db, person_id=person_id, caregiver_id=str(correction.caregiver_id),
                channel="corrections", intent="correct_existing_care_assertion",
                operation="lcr.assertion.correct",
                source_text="Caregiver submitted a correction to an existing Care Record assertion.",
                payload=cuaf_correction_payload,
                idempotency_key=cuaf_correction_key,
                context_status="retrieved_partial", execute_now=False,
            )

            # Idempotency: one correction can produce at most one replacement assertion.
            if existing_link is not None:
                # A retry must also recover any incomplete downstream work.
                original.assertion_status = "superseded"
                self.db.flush()
                if reconcile:
                    from app.services.care_continuity_execution import execute_care_continuity_reconciliation
                    execute_care_continuity_reconciliation(
                        self.db,
                        person_id,
                        workflow="caregiver_correction_applied",
                        correction_id=str(correction.id),
                        source_assertion_id=str(existing_link.target_id),
                    )
                replacement = self.db.query(CareAssertion).filter(
                    CareAssertion.id == existing_link.target_id,
                    CareAssertion.person_id == person_id,
                ).first()
                if replacement is None:
                    raise RuntimeError("The existing correction replacement could not be verified")
                governed_retry = record_caregiver_authored_operation(
                    self.db, person_id=person_id, caregiver_id=str(correction.caregiver_id),
                    channel="corrections", intent="correct_existing_care_assertion",
                    operation="lcr.assertion.correct",
                    source_text="Caregiver submitted a correction to an existing Care Record assertion.",
                    payload=cuaf_correction_payload,
                    idempotency_key=cuaf_correction_key,
                    result={"original_assertion_id": str(original.id), "replacement_assertion_id": str(replacement.id)},
                    context_status="retrieved_partial", execute_now=True,
                )
                if not governed_retry.get("execution") or governed_retry["execution"].status != "verified":
                    raise RuntimeError("CUAF could not verify the existing correction replacement")
                db.info["cuaf_authorized_actions"] = [
                    item for item in (db.info.get("cuaf_authorized_actions") or [])
                    if item.get("proposal_id") != governed_retry["proposal"].id
                ]
                if commit:
                    self.db.commit()
                return

            original.assertion_status = "superseded"
            replacement = create_assertion(
                self.db,
                CareAssertionCreate(
                    person_id=person_id,
                    subject_type=original.subject_type,
                    subject_id=original.subject_id,
                    field=original.field,
                    assertion_kind=original.assertion_kind,
                    epistemic_state="reported",
                    asserted_value=corrected_text,
                    source_event_id=None,
                    source_label="Caregiver correction (not independently verified)",
                    source_text=(
                        f"Correction ID: {correction.id}; target assertion: {original.id}; "
                        f"original value: {original.asserted_value}; corrected value: {corrected_text}; "
                        f"reason: {reason or 'Not supplied'}"
                    ),
                    evidence_ids=[],
                    created_by_caregiver_id=correction.caregiver_id,
                    updated_by_caregiver_id=correction.caregiver_id,
                ),
                commit=False,
            )
            self.db.add_all([
                CareRecordRelationship(
                    person_id=person_id,
                    source_type="correction",
                    source_id=correction.id,
                    relationship_type="corrects",
                    target_type="care_assertion",
                    target_id=replacement.id,
                    provenance="Caregiver-submitted correction; replacement remains reported and unverified.",
                    created_by_caregiver_id=correction.caregiver_id,
                ),
                CareRecordRelationship(
                    person_id=person_id,
                    source_type="care_assertion",
                    source_id=original.id,
                    relationship_type="superseded_by",
                    target_type="care_assertion",
                    target_id=replacement.id,
                    provenance=f"Superseded by caregiver correction {correction.id}; original assertion retained.",
                    created_by_caregiver_id=correction.caregiver_id,
                ),
            ])
            self.db.flush()
            persisted_replacement = self.db.query(CareAssertion.id).filter(
                CareAssertion.id == replacement.id,
                CareAssertion.person_id == person_id,
            ).first()
            if persisted_replacement is None:
                raise RuntimeError("The caregiver correction replacement was not retained")
            governed_correction = record_caregiver_authored_operation(
                self.db, person_id=person_id, caregiver_id=str(correction.caregiver_id),
                channel="corrections", intent="correct_existing_care_assertion",
                operation="lcr.assertion.correct",
                source_text="Caregiver submitted a correction to an existing Care Record assertion.",
                payload=cuaf_correction_payload,
                idempotency_key=cuaf_correction_key,
                result={"original_assertion_id": str(original.id), "replacement_assertion_id": str(replacement.id)},
                context_status="retrieved_partial", execute_now=True,
            )
            if not governed_correction.get("execution") or governed_correction["execution"].status != "verified":
                raise RuntimeError("CUAF could not verify the caregiver correction replacement")
            if reconcile:
                from app.services.care_continuity_execution import execute_care_continuity_reconciliation
                execute_care_continuity_reconciliation(
                    self.db,
                    person_id,
                    workflow="caregiver_correction_applied",
                    correction_id=str(correction.id),
                    source_assertion_id=str(replacement.id),
                )
            if commit:
                self.db.commit()
            return

        if target_type == "insight":
            insight = self.db.query(InsightModel).filter(
                InsightModel.id == target_id,
                InsightModel.person_id == person_id,
            ).with_for_update().first()
            if insight is None:
                raise ValueError("Correction target insight was not found for this care recipient")
            if str(insight.description or "") != str(correction.original_text or ""):
                raise CorrectionTargetChangedError(
                    "The saved care summary changed after it was opened. Refresh it before correcting."
                )

            existing_link = self.db.query(CareRecordRelationship).filter(
                CareRecordRelationship.person_id == person_id,
                CareRecordRelationship.source_type == "correction",
                CareRecordRelationship.source_id == correction.id,
                CareRecordRelationship.relationship_type == "corrects",
                CareRecordRelationship.target_type == "insight",
                CareRecordRelationship.target_id == target_id,
            ).first()
            if existing_link is None and (
                getattr(insight, "is_active", True) is False
                or str(getattr(insight, "status", "") or "").casefold() in {
                    "superseded", "withdrawn", "retracted", "rejected", "deleted",
                }
            ):
                raise CorrectionTargetChangedError(
                    "This saved care summary is no longer current. Open the latest entry before correcting it."
                )
            if existing_link is not None:
                if commit:
                    self.db.commit()
                return

            # Insights are also append-only: retain the original wording, remove
            # the stale interpretation from active views, and preserve the
            # caregiver correction as its own attributed lifecycle record.
            old_description = insight.description
            insight.is_active = False
            insight.updated_at = datetime.utcnow()
            self.db.add(CareRecordRelationship(
                person_id=person_id,
                source_type="correction",
                source_id=correction.id,
                relationship_type="corrects",
                target_type="insight",
                target_id=target_id,
                provenance="Caregiver correction; original insight retained unchanged and deactivated from current views.",
                created_by_caregiver_id=correction.caregiver_id,
            ))
            self.db.add(ReasoningMemoryModel(
                person_id=person_id,
                memory_type="correction_history",
                key=f"insight_{target_id}",
                value=[{
                    "original": old_description,
                    "corrected": corrected_text,
                    "reason": reason,
                    "caregiver_id": correction.caregiver_id,
                    "correction_id": correction.id,
                    "corrected_at": datetime.utcnow().isoformat(),
                    "information_status": "caregiver_reported_correction",
                    "interpretation_limit": "The correction is caregiver-attributed and is not independently verified.",
                }],
                confidence=None,
                source_evidence_ids=[],
            ))
            if commit:
                self.db.commit()
            else:
                self.db.flush()

    def record_feedback(
        self,
        person_id: str,
        category: str,
        detail: str,
        caregiver_id: str,
        *,
        commit: bool = True,
    ):
        """Record scoped caregiver feedback; callers may include it in a larger transaction."""
        memory = ReasoningMemoryModel(
            person_id=person_id,
            memory_type="feedback",
            key=category,
            value=[
                {
                    "detail": detail,
                    "caregiver_id": caregiver_id,
                    "recorded_at": datetime.utcnow().isoformat(),
                }
            ],
            confidence=None,
            source_evidence_ids=[],
        )
        self.db.add(memory)
        if commit:
            self.db.commit()
        else:
            self.db.flush()
        return memory

    def get_reasoning_summary(self, person_id: str) -> dict[str, Any]:
        memories = (
            self.db.query(ReasoningMemoryModel)
            .filter(
                ReasoningMemoryModel.person_id == person_id,
                ReasoningMemoryModel.superseded_by_memory_id.is_(None),
            )
            .all()
        )

        confirmed_facts = []
        open_questions = []
        preferences = []
        rejected_assumptions = []
        care_patterns = []
        coordination_decisions = []

        for m in memories:
            entry = {
                "key": m.key,
                "value": m.value,
                "confidence": m.confidence,
                "updated_at": m.updated_at.isoformat()
                if m.updated_at
                else m.created_at.isoformat(),
            }
            if m.memory_type == "confirmed_fact":
                confirmed_facts.append(entry)
            elif m.memory_type == "open_question":
                open_questions.append(entry)
            elif m.memory_type == "preference":
                preferences.append(entry)
            elif m.memory_type == "rejected_assumption":
                rejected_assumptions.append(entry)
            elif m.memory_type == "care_pattern":
                care_patterns.append(entry)
            elif m.memory_type == "coordination_decision":
                coordination_decisions.append(entry)

        return {
            "confirmed_facts": confirmed_facts,
            "open_questions": open_questions,
            "preferences": preferences,
            "rejected_assumptions": rejected_assumptions,
            "care_patterns": care_patterns,
            "coordination_decisions": coordination_decisions,
        }

    def get_observation_trends(self, person_id: str) -> list[dict[str, Any]]:
        observations = (
            self.db.query(ObservationModel)
            .filter(ObservationModel.person_id == person_id)
            .order_by(ObservationModel.observed_at.asc())
            .all()
        )

        tag_observations: dict[str, list[ObservationModel]] = {}
        for obs in observations:
            tags = obs.tags or []
            for tag in tags:
                tag_observations.setdefault(tag, []).append(obs)

        trends = []
        for tag, obs_list in tag_observations.items():
            if len(obs_list) < 2:
                continue
            first = obs_list[0].observed_at
            last = obs_list[-1].observed_at
            count = len(obs_list)
            if count >= 5:
                trend = "Strong pattern"
            elif count >= 3:
                trend = "Emerging pattern"
            else:
                trend = "Observed"
            trends.append(
                {
                    "tag": tag,
                    "count": count,
                    "first_observed": first.isoformat(),
                    "last_observed": last.isoformat(),
                    "trend": trend,
                }
            )

        return sorted(trends, key=lambda x: x["count"], reverse=True)
