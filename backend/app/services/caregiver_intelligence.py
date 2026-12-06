from datetime import datetime, timezone
from typing import List, Optional, Dict, Any
from sqlalchemy.orm import Session
from app.models.caregiver_access import CaregiverResponsibilityTransfer
from app.models.caregiver_intelligence import (
    CaregiverProfile,
    CaregiverRole,
    CaregiverResponsibility,
    CaregiverObservation,
    CaregiverPerspective,
    CaregiverHandoff,
    CaregiverActivity,
    CaregiverCommunication,
    CareNetworkRelationship,
    ResponsibilityGap,
    PerspectiveConflict,
    DuplicateAction,
    CaregiverContext,
)
from app.schemas.caregiver_intelligence import (
    CaregiverProfileCreate,
    CaregiverRoleCreate,
    CaregiverResponsibilityCreate,
    CaregiverObservationCreate,
    CaregiverPerspectiveCreate,
    CaregiverHandoffCreate,
    CaregiverActivityCreate,
    CaregiverCommunicationCreate,
    CareNetworkRelationshipCreate,
    ResponsibilityGapCreate,
    PerspectiveConflictCreate,
    DuplicateActionCreate,
    CaregiverContextCreate,
    CaregiverSummary,
    MultiCaregiverSummary,
)
from app.core.caregiver_enums import (
    CaregiverInvolvementStatus,
    ResponsibilityStatus,
    ResponsibilityAcceptanceStatus,
    CaregiverAvailabilityStatus,
    HandoffAcceptanceStatus,
    InformationVisibility,
    PerspectiveConflictStatus,
    CaregiverActivityType,
    CoverageGapStatus,
    DuplicateActionStatus,
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


class CaregiverIntelligenceService:

    def __init__(self, db: Session):
        self.db = db

    def create_caregiver_profile(self, profile: CaregiverProfileCreate) -> CaregiverProfile:
        db_profile = CaregiverProfile(**profile.model_dump())
        self.db.add(db_profile)
        self.db.commit()
        self.db.refresh(db_profile)
        return db_profile

    def get_caregiver_profile(self, caregiver_id: str) -> Optional[CaregiverProfile]:
        return self.db.query(CaregiverProfile).filter(CaregiverProfile.id == caregiver_id).first()

    def list_caregiver_profiles(self, person_id: str) -> List[CaregiverProfile]:
        return self.db.query(CaregiverProfile).filter(CaregiverProfile.person_id == person_id).all()

    def update_caregiver_involvement(self, caregiver_id: str, status: CaregiverInvolvementStatus) -> Optional[CaregiverProfile]:
        profile = self.get_caregiver_profile(caregiver_id)
        if not profile:
            return None
        profile.involvement_status = status
        profile.updated_at = _utc_now()
        self.db.commit()
        self.db.refresh(profile)
        return profile

    def create_caregiver_role(self, role: CaregiverRoleCreate) -> CaregiverRole:
        db_role = CaregiverRole(**role.model_dump())
        self.db.add(db_role)
        self.db.commit()
        self.db.refresh(db_role)
        return db_role

    def get_current_roles(self, caregiver_id: str, person_id: str) -> List[CaregiverRole]:
        return (
            self.db.query(CaregiverRole)
            .filter(
                CaregiverRole.caregiver_id == caregiver_id,
                CaregiverRole.person_id == person_id,
                CaregiverRole.is_current,
            )
            .all()
        )

    def assign_responsibility(self, responsibility: CaregiverResponsibilityCreate) -> CaregiverResponsibility:
        db_resp = CaregiverResponsibility(**responsibility.model_dump())
        self.db.add(db_resp)
        self.db.commit()
        self.db.refresh(db_resp)
        self._detect_responsibility_gaps(db_resp.person_id)
        return db_resp

    def get_active_responsibilities(self, person_id: str, caregiver_id: Optional[str] = None) -> List[CaregiverResponsibility]:
        query = self.db.query(CaregiverResponsibility).filter(
            CaregiverResponsibility.person_id == person_id,
            CaregiverResponsibility.status != ResponsibilityStatus.HISTORICAL,
            CaregiverResponsibility.status != ResponsibilityStatus.GAP,
        )
        if caregiver_id:
            query = query.filter(CaregiverResponsibility.caregiver_id == caregiver_id)
        return query.all()

    def get_responsibility_history(self, person_id: str, caregiver_id: str) -> List[CaregiverResponsibility]:
        return (
            self.db.query(CaregiverResponsibility)
            .filter(
                CaregiverResponsibility.person_id == person_id,
                CaregiverResponsibility.caregiver_id == caregiver_id,
            )
            .order_by(CaregiverResponsibility.effective_start.desc())
            .all()
        )

    def record_observation(self, observation: CaregiverObservationCreate) -> CaregiverObservation:
        db_obs = CaregiverObservation(**observation.model_dump())
        self.db.add(db_obs)
        self.db.commit()
        self.db.refresh(db_obs)
        return db_obs

    def get_observations_for_caregiver(self, person_id: str, caregiver_id: str, limit: int = 50) -> List[CaregiverObservation]:
        return (
            self.db.query(CaregiverObservation)
            .filter(
                CaregiverObservation.person_id == person_id,
                CaregiverObservation.caregiver_id == caregiver_id,
            )
            .order_by(CaregiverObservation.report_time.desc())
            .limit(limit)
            .all()
        )

    def get_shared_observations(self, person_id: str, limit: int = 50) -> List[CaregiverObservation]:
        return (
            self.db.query(CaregiverObservation)
            .filter(
                CaregiverObservation.person_id == person_id,
                CaregiverObservation.is_promoted_to_shared,
            )
            .order_by(CaregiverObservation.report_time.desc())
            .limit(limit)
            .all()
        )

    def record_perspective(self, perspective: CaregiverPerspectiveCreate) -> CaregiverPerspective:
        db_persp = CaregiverPerspective(**perspective.model_dump())
        self.db.add(db_persp)
        self.db.commit()
        self.db.refresh(db_persp)
        self._detect_perspective_conflicts(db_persp.person_id)
        return db_persp

    def get_perspectives_for_caregiver(self, person_id: str, caregiver_id: str) -> List[CaregiverPerspective]:
        return (
            self.db.query(CaregiverPerspective)
            .filter(
                CaregiverPerspective.person_id == person_id,
                CaregiverPerspective.caregiver_id == caregiver_id,
            )
            .order_by(CaregiverPerspective.timestamp.desc())
            .all()
        )

    def record_handoff(self, handoff: CaregiverHandoffCreate) -> CaregiverHandoff:
        db_handoff = CaregiverHandoff(**handoff.model_dump())
        self.db.add(db_handoff)
        self.db.commit()
        self.db.refresh(db_handoff)
        return db_handoff

    def accept_handoff(
        self,
        handoff_id: str,
        acceptance_evidence: Optional[str] = None,
        *,
        person_id: Optional[str] = None,
        accepting_caregiver_id: Optional[str] = None,
    ) -> Optional[CaregiverHandoff]:
        query = self.db.query(CaregiverHandoff).filter(CaregiverHandoff.id == handoff_id)
        if person_id is not None:
            query = query.filter(CaregiverHandoff.person_id == person_id)
        if accepting_caregiver_id is not None:
            query = query.filter(CaregiverHandoff.to_caregiver_id == accepting_caregiver_id)
        handoff = query.first()
        if not handoff:
            return None
        if handoff.acceptance_status in {
            HandoffAcceptanceStatus.ACCEPTED,
            HandoffAcceptanceStatus.EXECUTED,
        }:
            return handoff
        if handoff.acceptance_status != HandoffAcceptanceStatus.UNCONFIRMED:
            raise ValueError("This handoff is no longer available for acceptance")
        # Acceptance transfers awareness/ownership; it does not prove that the
        # assigned responsibility was carried out.
        handoff.acceptance_status = HandoffAcceptanceStatus.ACCEPTED
        handoff.acceptance_evidence = acceptance_evidence
        handoff.accepted_by_caregiver_id = accepting_caregiver_id
        handoff.accepted_at = _utc_now()
        handoff.updated_by_caregiver_id = accepting_caregiver_id
        self.db.commit()
        self.db.refresh(handoff)
        return handoff

    def reject_handoff(
        self,
        handoff_id: str,
        rejection_reason: str,
        *,
        person_id: str,
        rejecting_caregiver_id: str,
    ) -> Optional[CaregiverHandoff]:
        reason = str(rejection_reason or "").strip()
        if not reason:
            raise ValueError("A reason is required when declining a responsibility handoff")
        if len(reason) > 2000:
            raise ValueError("Rejection reason must be 2,000 characters or fewer")
        handoff = self.db.query(CaregiverHandoff).filter(
            CaregiverHandoff.id == handoff_id,
            CaregiverHandoff.person_id == person_id,
            CaregiverHandoff.to_caregiver_id == rejecting_caregiver_id,
        ).with_for_update().first()
        if handoff is None:
            return None
        if handoff.acceptance_status == HandoffAcceptanceStatus.REJECTED:
            if (
                handoff.rejection_reason == reason
                and str(handoff.rejected_by_caregiver_id or "") == str(rejecting_caregiver_id)
            ):
                return handoff
            raise ValueError("This handoff has already been declined")
        if handoff.acceptance_status != HandoffAcceptanceStatus.UNCONFIRMED:
            raise ValueError("Only an unconfirmed responsibility handoff can be declined")
        handoff.acceptance_status = HandoffAcceptanceStatus.REJECTED
        handoff.rejection_reason = reason
        handoff.rejected_by_caregiver_id = rejecting_caregiver_id
        handoff.rejected_at = _utc_now()
        handoff.updated_by_caregiver_id = rejecting_caregiver_id
        self.db.commit()
        self.db.refresh(handoff)
        return handoff

    def complete_handoff(
        self,
        handoff_id: str,
        completion_evidence: str,
        *,
        person_id: str,
        completing_caregiver_id: str,
        completing_session_caregiver_id: Optional[str] = None,
    ) -> Optional[CaregiverHandoff]:
        evidence = str(completion_evidence or "").strip()
        if not evidence:
            raise ValueError("Record what was completed before closing this handoff")
        if len(evidence) > 2000:
            raise ValueError("Completion notes must be 2,000 characters or fewer")
        query = self.db.query(CaregiverHandoff).filter(
            CaregiverHandoff.id == handoff_id,
            CaregiverHandoff.person_id == person_id,
            CaregiverHandoff.to_caregiver_id == completing_caregiver_id,
        )
        handoff = query.first()
        if handoff is None:
            return None
        if handoff.is_completed:
            if (
                handoff.completion_evidence == evidence
                and str(handoff.completed_by_caregiver_id or "") == str(completing_caregiver_id)
            ):
                return handoff
            raise ValueError("This handoff has already been completed; submit a correction instead")
        if handoff.acceptance_status != HandoffAcceptanceStatus.ACCEPTED:
            raise ValueError("Accept this handoff before recording its completion")
        completed_at = _utc_now()
        transfer_id_prefix = "caregiver_access.responsibility_transfer:"
        if str(getattr(handoff, "provenance", None) or "").startswith(transfer_id_prefix):
            from app.models.caregiver_access import CaregiverResponsibilityTransfer
            transfer_id = str(handoff.provenance)[len(transfer_id_prefix):]
            transfer = self.db.query(CaregiverResponsibilityTransfer).filter(
                CaregiverResponsibilityTransfer.id == transfer_id,
                CaregiverResponsibilityTransfer.person_id == person_id,
                CaregiverResponsibilityTransfer.to_caregiver_profile_id == completing_caregiver_id,
            ).with_for_update().first()
            if transfer is None or transfer.status != "accepted":
                raise ValueError("The linked family transfer is no longer awaiting completion")
            transfer.status = "completed"
            transfer.completed_at = completed_at
            transfer.completed_by_caregiver_id = completing_session_caregiver_id
            transfer.completion_evidence = evidence
        handoff.acceptance_status = HandoffAcceptanceStatus.EXECUTED
        handoff.completion_evidence = evidence
        handoff.completed_by_caregiver_id = completing_caregiver_id
        handoff.completed_at = completed_at
        handoff.updated_by_caregiver_id = completing_caregiver_id
        handoff.is_completed = True
        self.db.commit()
        self.db.refresh(handoff)
        return handoff

    def get_pending_handoffs(self, person_id: str, caregiver_id: Optional[str] = None) -> List[CaregiverHandoff]:
        query = self.db.query(CaregiverHandoff).filter(
            CaregiverHandoff.person_id == person_id,
            CaregiverHandoff.acceptance_status.in_((
                HandoffAcceptanceStatus.UNCONFIRMED,
                HandoffAcceptanceStatus.ACCEPTED,
            )),
            CaregiverHandoff.is_completed.is_(False),
        )
        if caregiver_id:
            query = query.filter(CaregiverHandoff.to_caregiver_id == caregiver_id)
        return query.all()

    def record_activity(self, activity: CaregiverActivityCreate) -> CaregiverActivity:
        db_activity = CaregiverActivity(**activity.model_dump())
        self.db.add(db_activity)
        self.db.commit()
        self.db.refresh(db_activity)
        return db_activity

    def get_activity_history(self, person_id: str, caregiver_id: Optional[str] = None, limit: int = 100) -> List[CaregiverActivity]:
        query = self.db.query(CaregiverActivity).filter(CaregiverActivity.person_id == person_id)
        if caregiver_id:
            query = query.filter(CaregiverActivity.caregiver_id == caregiver_id)
        return query.order_by(CaregiverActivity.occurred_at.desc()).limit(limit).all()

    def record_communication(self, communication: CaregiverCommunicationCreate) -> CaregiverCommunication:
        db_comm = CaregiverCommunication(**communication.model_dump())
        self.db.add(db_comm)
        self.db.commit()
        self.db.refresh(db_comm)
        return db_comm

    def get_communications_for_caregiver(self, person_id: str, caregiver_id: str, limit: int = 50) -> List[CaregiverCommunication]:
        return (
            self.db.query(CaregiverCommunication)
            .filter(
                CaregiverCommunication.person_id == person_id,
                CaregiverCommunication.from_caregiver_id == caregiver_id,
            )
            .order_by(CaregiverCommunication.communication_time.desc())
            .limit(limit)
            .all()
        )

    def create_care_network_relationship(self, relationship: CareNetworkRelationshipCreate) -> CareNetworkRelationship:
        db_rel = CareNetworkRelationship(**relationship.model_dump())
        self.db.add(db_rel)
        self.db.commit()
        self.db.refresh(db_rel)
        return db_rel

    def get_care_network(self, person_id: str) -> List[CareNetworkRelationship]:
        return (
            self.db.query(CareNetworkRelationship)
            .filter(
                CareNetworkRelationship.person_id == person_id,
                CareNetworkRelationship.is_active,
            )
            .all()
        )

    def create_context(
        self,
        context: CaregiverContextCreate,
        reported_by_caregiver_id: Optional[str] = None,
    ) -> CaregiverContext:
        values = context.model_dump()
        if reported_by_caregiver_id:
            values["reported_by_caregiver_id"] = reported_by_caregiver_id
        db_context = CaregiverContext(**values)
        self.db.add(db_context)
        self.db.commit()
        self.db.refresh(db_context)
        return db_context

    def get_contexts(self, person_id: str) -> List[CaregiverContext]:
        return (
            self.db.query(CaregiverContext)
            .filter(CaregiverContext.person_id == person_id)
            .order_by(CaregiverContext.effective_start.desc())
            .all()
        )

    def create_responsibility_gap(self, gap: ResponsibilityGapCreate) -> ResponsibilityGap:
        db_gap = ResponsibilityGap(**gap.model_dump())
        self.db.add(db_gap)
        self.db.commit()
        self.db.refresh(db_gap)
        return db_gap

    def get_open_gaps(self, person_id: str) -> List[ResponsibilityGap]:
        return (
            self.db.query(ResponsibilityGap)
            .filter(
                ResponsibilityGap.person_id == person_id,
                ResponsibilityGap.status.in_([
                    CoverageGapStatus.OPEN,
                    CoverageGapStatus.PARTIALLY_COVERED,
                ]),
            )
            .order_by(ResponsibilityGap.detected_at.desc())
            .all()
        )

    def assess_responsibility_coverage(self, person_id: str) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Assess only explicitly recorded responsibilities; never invent missing care duties."""
        now = _utc_now()
        profiles = {
            str(profile.id): profile
            for profile in self.list_caregiver_profiles(person_id)
        }
        responsibilities = self.get_active_responsibilities(person_id)
        responsibility_ids = [str(item.id) for item in responsibilities]
        pending_transfers = (
            self.db.query(CaregiverResponsibilityTransfer)
            .filter(
                CaregiverResponsibilityTransfer.person_id == person_id,
                CaregiverResponsibilityTransfer.source_responsibility_id.in_(responsibility_ids),
                CaregiverResponsibilityTransfer.status == "pending",
            ).all()
            if responsibility_ids else []
        )
        pending_transfer_by_source = {
            str(item.source_responsibility_id): item for item in pending_transfers
        }
        assessments: List[Dict[str, Any]] = []
        gaps: List[Dict[str, Any]] = []

        active_involvement = {
            CaregiverInvolvementStatus.ACTIVE,
            CaregiverInvolvementStatus.SECONDARY,
            CaregiverInvolvementStatus.OCCASIONAL,
            CaregiverInvolvementStatus.TEMPORARY,
        }

        for responsibility in responsibilities:
            profile = profiles.get(str(responsibility.caregiver_id))
            status = responsibility.status
            acceptance = responsibility.acceptance_status
            availability = profile.availability_status if profile else CaregiverAvailabilityStatus.UNKNOWN
            involvement = profile.involvement_status if profile else None
            start = _ensure_utc(responsibility.effective_start)
            end = _ensure_utc(responsibility.effective_end)
            reasons: List[str] = []
            coverage_status = "covered"
            explanation = "A caregiver is recorded as responsible for this care task."

            if start and start > now:
                coverage_status = "scheduled"
                explanation = "This responsibility is recorded to start later."
            else:
                if status in {ResponsibilityStatus.UNASSIGNED, ResponsibilityStatus.GAP}:
                    reasons.append("no_confirmed_owner")
                elif status in {ResponsibilityStatus.AMBIGUOUS, ResponsibilityStatus.CONFLICTING}:
                    reasons.append("owner_needs_clarification")

                if end and end <= now:
                    reasons.append("responsibility_period_ended")
                if profile is None:
                    reasons.append("caregiver_profile_missing")
                elif involvement not in active_involvement:
                    reasons.append("caregiver_not_currently_involved")

                if acceptance == ResponsibilityAcceptanceStatus.REJECTED:
                    reasons.append("responsibility_declined")
                elif acceptance != ResponsibilityAcceptanceStatus.EXPLICIT:
                    reasons.append("responsibility_not_explicitly_accepted")

                if availability == CaregiverAvailabilityStatus.UNAVAILABLE:
                    reasons.append("caregiver_reported_unavailable")
                elif availability == CaregiverAvailabilityStatus.LIMITED:
                    reasons.append("caregiver_reported_limited_availability")
                elif availability == CaregiverAvailabilityStatus.UNKNOWN:
                    reasons.append("caregiver_availability_unknown")

                if responsibility.is_joint:
                    joint_profile = profiles.get(str(responsibility.joint_with_caregiver_id or ""))
                    if joint_profile is None or joint_profile.involvement_status not in active_involvement:
                        reasons.append("joint_caregiver_not_confirmed")
                    elif joint_profile.availability_status == CaregiverAvailabilityStatus.UNAVAILABLE:
                        reasons.append("joint_caregiver_unavailable")
                    elif joint_profile.availability_status in {
                        CaregiverAvailabilityStatus.LIMITED,
                        CaregiverAvailabilityStatus.UNKNOWN,
                    }:
                        reasons.append("joint_caregiver_availability_uncertain")

                hard_gaps = {
                    "no_confirmed_owner",
                    "responsibility_period_ended",
                    "caregiver_profile_missing",
                    "caregiver_not_currently_involved",
                    "responsibility_declined",
                    "caregiver_reported_unavailable",
                }
                partial_gaps = {
                    "caregiver_reported_limited_availability",
                    "joint_caregiver_not_confirmed",
                    "joint_caregiver_unavailable",
                }
                if "owner_needs_clarification" in reasons:
                    coverage_status = "needs_resolution"
                    explanation = "The recorded caregiver or responsibility is unclear and needs to be resolved."
                elif any(reason in hard_gaps for reason in reasons):
                    coverage_status = "open"
                    explanation = "This care task may not have a caregiver who can currently take responsibility."
                elif any(reason in partial_gaps for reason in reasons):
                    coverage_status = "partially_covered"
                    explanation = "A caregiver is recorded, but the available support may not cover the full responsibility."
                elif reasons:
                    coverage_status = "needs_confirmation"
                    explanation = "The responsibility is recorded, but the owner or their availability still needs confirmation."

            pending_transfer = pending_transfer_by_source.get(str(responsibility.id))
            pending_target = profiles.get(str(pending_transfer.to_caregiver_profile_id)) if pending_transfer else None
            if pending_transfer:
                transfer_note = "A transfer request is waiting for acceptance. It has not changed who is recorded as responsible."
                explanation = transfer_note if coverage_status == "covered" else explanation + " " + transfer_note
            assessment = {
                "responsibility_id": str(responsibility.id),
                "pending_transfer": pending_transfer is not None,
                "pending_transfer_target_name": pending_target.name if pending_target else None,
                "responsibility_type": responsibility.responsibility_type,
                "scope": responsibility.scope,
                "caregiver_id": str(responsibility.caregiver_id),
                "caregiver_name": profile.name if profile else None,
                "responsibility_status": status.value if hasattr(status, "value") else str(status),
                "acceptance_status": acceptance.value if hasattr(acceptance, "value") else str(acceptance),
                "availability_status": availability.value if hasattr(availability, "value") else str(availability),
                "effective_start": start.isoformat() if start else None,
                "effective_end": end.isoformat() if end else None,
                "coverage_status": coverage_status,
                "reason_codes": reasons,
                "explanation": explanation,
                "assessed_at": now.isoformat(),
            }
            assessments.append(assessment)
            if coverage_status in {"open", "partially_covered", "needs_resolution"}:
                gaps.append(assessment)

        return assessments, gaps

    def create_perspective_conflict(self, conflict: PerspectiveConflictCreate) -> PerspectiveConflict:
        db_conflict = PerspectiveConflict(**conflict.model_dump())
        self.db.add(db_conflict)
        self.db.commit()
        self.db.refresh(db_conflict)
        return db_conflict

    def get_conflicts(self, person_id: str) -> List[PerspectiveConflict]:
        active_statuses = {
            PerspectiveConflictStatus.UNRESOLVED,
            PerspectiveConflictStatus.CONFLICTING,
            PerspectiveConflictStatus.CONTEXTUALLY_DIVERGENT,
        }
        conflicts = (
            self.db.query(PerspectiveConflict)
            .filter(
                PerspectiveConflict.person_id == person_id,
                PerspectiveConflict.status.in_(active_statuses),
            )
            .order_by(PerspectiveConflict.created_at.desc())
            .all()
        )
        shared_perspectives = (
            self.db.query(CaregiverPerspective)
            .filter(
                CaregiverPerspective.person_id == person_id,
                CaregiverPerspective.is_promoted_to_shared.is_(True),
                CaregiverPerspective.information_visibility == InformationVisibility.SHARED,
            )
            .all()
        )
        shared_sources = {
            (str(item.caregiver_id), str(item.claim_type.value), item.claim_content)
            for item in shared_perspectives
        }
        visible = []
        for conflict in conflicts:
            # An explicit conflict submission is itself a deliberate shared
            # action. Auto-detected conflicts must still resolve to two
            # currently shared source perspectives before they are returned.
            if conflict.evidence_ref == "caregiver_shared_conflict_submission":
                visible.append(conflict)
                continue
            claim_type = str(conflict.conflict_type or "").removesuffix("_conflict")
            source_a = (str(conflict.caregiver_a_id), claim_type, conflict.claim_a)
            source_b = (str(conflict.caregiver_b_id), claim_type, conflict.claim_b)
            if source_a in shared_sources and source_b in shared_sources:
                visible.append(conflict)
        return visible

    def create_duplicate_action(self, duplicate: DuplicateActionCreate) -> DuplicateAction:
        db_dup = DuplicateAction(**duplicate.model_dump())
        self.db.add(db_dup)
        self.db.commit()
        self.db.refresh(db_dup)
        return db_dup

    def get_duplicate_actions(self, person_id: str) -> List[DuplicateAction]:
        return (
            self.db.query(DuplicateAction)
            .filter(DuplicateAction.person_id == person_id)
            .order_by(DuplicateAction.created_at.desc())
            .all()
        )

    def promote_observation_to_shared(
        self,
        observation_id: str,
        promoting_caregiver_id: str,
        *,
        person_id: Optional[str] = None,
    ) -> Optional[CaregiverObservation]:
        query = self.db.query(CaregiverObservation).filter(
            CaregiverObservation.id == observation_id,
            CaregiverObservation.caregiver_id == promoting_caregiver_id,
        )
        if person_id is not None:
            query = query.filter(CaregiverObservation.person_id == person_id)
        observation = query.first()
        if not observation:
            return None
        if observation.information_visibility == InformationVisibility.PRIVATE:
            observation.information_visibility = InformationVisibility.SHARED
        observation.is_promoted_to_shared = True
        observation.promoted_at = _utc_now()
        observation.promoted_by_caregiver_id = promoting_caregiver_id
        self.db.commit()
        self.db.refresh(observation)
        return observation

    def promote_perspective_to_shared(
        self,
        perspective_id: str,
        promoting_caregiver_id: str,
        *,
        person_id: Optional[str] = None,
    ) -> Optional[CaregiverPerspective]:
        query = self.db.query(CaregiverPerspective).filter(
            CaregiverPerspective.id == perspective_id,
            CaregiverPerspective.caregiver_id == promoting_caregiver_id,
        )
        if person_id is not None:
            query = query.filter(CaregiverPerspective.person_id == person_id)
        perspective = query.first()
        if not perspective:
            return None
        if perspective.information_visibility == InformationVisibility.PRIVATE:
            perspective.information_visibility = InformationVisibility.SHARED
        perspective.is_promoted_to_shared = True
        perspective.promoted_at = _utc_now()
        perspective.promoted_by_caregiver_id = promoting_caregiver_id
        self.db.commit()
        self.db.refresh(perspective)
        self._detect_perspective_conflicts(perspective.person_id)
        return perspective

    def get_caregiver_summary(
        self,
        person_id: str,
        caregiver_id: str,
        *,
        include_private: bool = True,
    ) -> CaregiverSummary:
        profile = self.get_caregiver_profile(caregiver_id)
        if not profile or str(profile.person_id) != str(person_id):
            raise ValueError(f"Caregiver {caregiver_id} not found for this care record")
        roles = self.get_current_roles(caregiver_id, person_id)
        responsibilities = self.get_active_responsibilities(person_id, caregiver_id)
        if include_private:
            observations = self.get_observations_for_caregiver(person_id, caregiver_id, limit=10)
            perspectives = self.get_perspectives_for_caregiver(person_id, caregiver_id)
        else:
            observations = (
                self.db.query(CaregiverObservation)
                .filter(
                    CaregiverObservation.person_id == person_id,
                    CaregiverObservation.caregiver_id == caregiver_id,
                    CaregiverObservation.is_promoted_to_shared.is_(True),
                    CaregiverObservation.information_visibility == InformationVisibility.SHARED,
                )
                .order_by(CaregiverObservation.report_time.desc())
                .limit(10)
                .all()
            )
            perspectives = (
                self.db.query(CaregiverPerspective)
                .filter(
                    CaregiverPerspective.person_id == person_id,
                    CaregiverPerspective.caregiver_id == caregiver_id,
                    CaregiverPerspective.is_promoted_to_shared.is_(True),
                    CaregiverPerspective.information_visibility == InformationVisibility.SHARED,
                )
                .order_by(CaregiverPerspective.timestamp.desc())
                .all()
            )
        activities = self.get_activity_history(person_id, caregiver_id, limit=10)
        return CaregiverSummary(
            caregiver_id=caregiver_id,
            name=profile.name,
            relationship=profile.relationship,
            participation_category=profile.participation_category,
            involvement_status=profile.involvement_status,
            proximity_category=profile.proximity_category,
            roles=[{"id": r.id, "role_type": r.role_type.value, "scope": r.scope, "effective_start": r.effective_start.isoformat(), "effective_end": r.effective_end.isoformat() if r.effective_end else None} for r in roles],
            responsibilities=[{"id": r.id, "type": r.responsibility_type, "scope": r.scope, "status": r.status.value, "effective_start": r.effective_start.isoformat(), "effective_end": r.effective_end.isoformat() if r.effective_end else None} for r in responsibilities],
            recent_observations=[{"id": o.id, "content": o.observation_content, "report_time": o.report_time.isoformat(), "observation_type": o.observation_type.value, "is_shared": o.is_promoted_to_shared} for o in observations],
            recent_perspectives=[{"id": p.id, "claim_type": p.claim_type.value, "claim_content": p.claim_content, "timestamp": p.timestamp.isoformat()} for p in perspectives],
            recent_activities=[{"id": a.id, "activity_type": a.activity_type.value, "description": a.description, "occurred_at": a.occurred_at.isoformat()} for a in activities],
        )

    def get_multi_caregiver_summary(self, person_id: str) -> MultiCaregiverSummary:
        profiles = self.list_caregiver_profiles(person_id)
        active_responsibilities = self.get_active_responsibilities(person_id)
        active_handoffs = self.get_pending_handoffs(person_id)
        gaps = self.get_open_gaps(person_id)
        conflicts = self.get_conflicts(person_id)
        duplicates = [item for item in self.get_duplicate_actions(person_id) if item.status == DuplicateActionStatus.POTENTIAL_DUPLICATE]
        caregivers = [self.get_caregiver_summary(person_id, p.id, include_private=False) for p in profiles]
        coverage_assessments, coverage_gaps = self.assess_responsibility_coverage(person_id)
        return MultiCaregiverSummary(
            person_id=person_id,
            caregivers=caregivers,
            active_responsibilities=[{"id": r.id, "caregiver_id": r.caregiver_id, "type": r.responsibility_type, "status": r.status.value} for r in active_responsibilities],
            active_handoffs=[{"id": h.id, "from": h.from_caregiver_id, "to": h.to_caregiver_id, "type": h.responsibility_type, "acceptance": h.acceptance_status.value} for h in active_handoffs],
            responsibility_gaps=[{
                "id": g.id, "type": g.responsibility_type, "scope": g.scope,
                "status": g.status.value, "provenance": g.provenance,
            } for g in gaps],
            perspective_conflicts=[{
                "id": c.id, "caregiver_a": c.caregiver_a_id, "caregiver_b": c.caregiver_b_id,
                "claim_a": c.claim_a, "claim_b": c.claim_b, "context_a": c.context_a,
                "context_b": c.context_b, "status": c.status.value,
            } for c in conflicts],
            duplicate_actions=[{
                "id": d.id, "caregiver_a": d.caregiver_a_id, "caregiver_b": d.caregiver_b_id,
                "action_type": d.action_type, "action_description_a": d.action_description_a,
                "action_description_b": d.action_description_b,
                "time_a": d.time_a.isoformat() if d.time_a else None,
                "time_b": d.time_b.isoformat() if d.time_b else None,
                "status": d.status.value, "resolution": d.resolution,
            } for d in duplicates],
            coverage_gaps=coverage_gaps,
            coverage_assessments=coverage_assessments,
        )

    def get_care_network_state(self, person_id: str) -> Dict[str, Any]:
        profiles = self.list_caregiver_profiles(person_id)
        active_caregiver_ids = [p.id for p in profiles if p.involvement_status == CaregiverInvolvementStatus.ACTIVE]
        responsibilities = self.get_active_responsibilities(person_id)
        handoffs = self.get_pending_handoffs(person_id)
        gaps = self.get_open_gaps(person_id)
        conflicts = self.get_conflicts(person_id)
        network = self.get_care_network(person_id)
        coverage_assessments, coverage_gaps = self.assess_responsibility_coverage(person_id)
        return {
            "person_id": person_id,
            "active_caregiver_ids": active_caregiver_ids,
            "active_caregiver_count": len(active_caregiver_ids),
            "responsibility_summary": [{"id": r.id, "caregiver_id": r.caregiver_id, "type": r.responsibility_type, "status": r.status.value} for r in responsibilities],
            "active_handoffs": [{"id": h.id, "from": h.from_caregiver_id, "to": h.to_caregiver_id, "type": h.responsibility_type, "acceptance": h.acceptance_status.value} for h in handoffs],
            "responsibility_gaps": [{"id": g.id, "type": g.responsibility_type, "status": g.status.value} for g in gaps],
            "coverage_assessments": coverage_assessments,
            "coverage_gaps": coverage_gaps,
            "perspective_conflicts": [{"id": c.id, "caregiver_a": c.caregiver_a_id, "caregiver_b": c.caregiver_b_id, "claim_a": c.claim_a, "claim_b": c.claim_b, "status": c.status.value} for c in conflicts],
            "communication_relationships": [{"id": r.id, "from": r.from_caregiver_id, "to": r.to_caregiver_id, "type": r.relationship_type.value, "is_active": r.is_active} for r in network],
            "unresolved_handoff_count": len([h for h in handoffs if h.acceptance_status == HandoffAcceptanceStatus.UNCONFIRMED]),
            "gap_count": len(gaps),
            "conflict_count": len(conflicts),
        }

    def _detect_responsibility_gaps(self, person_id: str) -> List[ResponsibilityGap]:
        all_active = self.get_active_responsibilities(person_id)
        assigned_types = {r.responsibility_type for r in all_active}
        gaps = []
        known_types = {"medication", "appointment", "transportation", "overnight", "financial"}
        for rtype in known_types:
            if rtype not in assigned_types:
                existing_gap = (
                    self.db.query(ResponsibilityGap)
                    .filter(
                        ResponsibilityGap.person_id == person_id,
                        ResponsibilityGap.responsibility_type == rtype,
                        ResponsibilityGap.status == CoverageGapStatus.OPEN,
                    )
                    .first()
                )
                if not existing_gap:
                    gap = ResponsibilityGapCreate(
                        person_id=person_id,
                        responsibility_type=rtype,
                        status=CoverageGapStatus.OPEN,
                        provenance="Auto-detected: no active responsibility for this type",
                    )
                    gaps.append(self.create_responsibility_gap(gap))
        return gaps

    def _detect_perspective_conflicts(self, person_id: str) -> List[PerspectiveConflict]:
        # Private and conditionally shared perspectives are never inputs to
        # care-network conflict detection. Only explicit, completed sharing
        # consent permits cross-caregiver comparison.
        perspectives = (
            self.db.query(CaregiverPerspective)
            .filter(
                CaregiverPerspective.person_id == person_id,
                CaregiverPerspective.is_promoted_to_shared.is_(True),
                CaregiverPerspective.information_visibility == InformationVisibility.SHARED,
            )
            .order_by(CaregiverPerspective.timestamp.desc())
            .all()
        )
        existing = self.db.query(PerspectiveConflict).filter(
            PerspectiveConflict.person_id == person_id
        ).all()
        def conflict_key(caregiver_a: str, caregiver_b: str, claim_a: str, claim_b: str, conflict_type: str):
            sources = tuple(sorted([
                (str(caregiver_a), str(claim_a)),
                (str(caregiver_b), str(claim_b)),
            ]))
            return conflict_type, sources
        seen_keys = {
            conflict_key(
                item.caregiver_a_id, item.caregiver_b_id,
                item.claim_a, item.claim_b, item.conflict_type,
            )
            for item in existing
        }
        conflicts = []
        for i, p_a in enumerate(perspectives):
            for p_b in perspectives[i + 1:]:
                if p_a.caregiver_id == p_b.caregiver_id:
                    continue
                if p_a.claim_type != p_b.claim_type or p_a.claim_content == p_b.claim_content:
                    continue
                conflict_type = f"{p_a.claim_type.value}_conflict"
                key = conflict_key(
                    p_a.caregiver_id, p_b.caregiver_id,
                    p_a.claim_content, p_b.claim_content, conflict_type,
                )
                if key in seen_keys:
                    continue
                ctx_a = (
                    self.db.query(CaregiverContext)
                    .filter(
                        CaregiverContext.caregiver_id == p_a.caregiver_id,
                        CaregiverContext.person_id == person_id,
                    )
                    .order_by(CaregiverContext.effective_start.desc())
                    .first()
                )
                ctx_b = (
                    self.db.query(CaregiverContext)
                    .filter(
                        CaregiverContext.caregiver_id == p_b.caregiver_id,
                        CaregiverContext.person_id == person_id,
                    )
                    .order_by(CaregiverContext.effective_start.desc())
                    .first()
                )
                context_a = (
                    ctx_a.observation_window_start + " to " + ctx_a.observation_window_end
                    if ctx_a and ctx_a.observation_window_start and ctx_a.observation_window_end else None
                )
                context_b = (
                    ctx_b.observation_window_start + " to " + ctx_b.observation_window_end
                    if ctx_b and ctx_b.observation_window_start and ctx_b.observation_window_end else None
                )
                status = (
                    PerspectiveConflictStatus.CONTEXTUALLY_DIVERGENT
                    if context_a and context_b and context_a != context_b
                    else PerspectiveConflictStatus.CONFLICTING
                )
                conflict = PerspectiveConflictCreate(
                    person_id=person_id,
                    caregiver_a_id=p_a.caregiver_id,
                    caregiver_b_id=p_b.caregiver_id,
                    conflict_type=conflict_type,
                    claim_a=p_a.claim_content,
                    claim_b=p_b.claim_content,
                    context_a=context_a,
                    context_b=context_b,
                    status=status,
                    evidence_ref="shared_perspective_detection_v1",
                )
                db_conflict = self.create_perspective_conflict(conflict)
                conflicts.append(db_conflict)
                seen_keys.add(key)
        return conflicts

    def detect_duplicate_actions(self, person_id: str, caregiver_a_id: str, caregiver_b_id: str, action_type: str, desc_a: str, desc_b: str) -> DuplicateAction:
        existing = (
            self.db.query(DuplicateAction)
            .filter(
                DuplicateAction.person_id == person_id,
                DuplicateAction.caregiver_a_id == caregiver_a_id,
                DuplicateAction.caregiver_b_id == caregiver_b_id,
                DuplicateAction.action_type == action_type,
                DuplicateAction.status == DuplicateActionStatus.POTENTIAL_DUPLICATE,
            )
            .first()
        )
        if existing:
            return existing
        duplicate = DuplicateActionCreate(
            person_id=person_id,
            caregiver_a_id=caregiver_a_id,
            caregiver_b_id=caregiver_b_id,
            action_type=action_type,
            action_description_a=desc_a,
            action_description_b=desc_b,
            status=DuplicateActionStatus.POTENTIAL_DUPLICATE,
        )
        return self.create_duplicate_action(duplicate)

    def record_unknown_actor_activity(self, person_id: str, activity_type: CaregiverActivityType, description: str, occurred_at: datetime, shared_account_id: Optional[str] = None) -> CaregiverActivity:
        unknown_caregiver_id = "unknown"
        activity = CaregiverActivityCreate(
            caregiver_id=unknown_caregiver_id,
            person_id=person_id,
            activity_type=activity_type,
            description=description,
            occurred_at=occurred_at,
            is_anonymous=True,
            shared_account_id=shared_account_id,
        )
        return self.record_activity(activity)

    def get_caregiver_by_email(self, email: str, person_id: Optional[str] = None) -> Optional[CaregiverProfile]:
        query = self.db.query(CaregiverProfile).filter(CaregiverProfile.email == email)
        if person_id is not None:
            query = query.filter(CaregiverProfile.person_id == person_id)
        return query.first()

    def get_caregiver_by_name(self, person_id: str, name: str) -> List[CaregiverProfile]:
        return (
            self.db.query(CaregiverProfile)
            .filter(CaregiverProfile.person_id == person_id, CaregiverProfile.name == name)
            .all()
        )
