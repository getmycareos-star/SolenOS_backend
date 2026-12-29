"""Shared appointment generation contract for every model provider.

Model output is untrusted. This module validates shape and source-reference
membership only; authorization, source existence, person scope, persistence,
and lifecycle transitions remain server responsibilities.
"""
from __future__ import annotations

import json
from typing import Any, Iterable

from pydantic import ValidationError

from app.schemas.appointment_protocol import AppointmentModelProposal


APPOINTMENT_MODEL_INSTRUCTIONS = """SOLENOS UNIVERSAL APPOINTMENT GENERATION CONTRACT — solenos.appointment.v1

You are proposing an appointment, not booking one. Return one JSON object matching
AppointmentModelProposal exactly. Do not include markdown or extra keys.

NON-NEGOTIABLE:
1. Never invent a date, time, duration, provider, location, participant, availability,
   booking reference, confirmation, attendance, or outcome.
2. Use only facts in the authorized context. Every source_refs entry must be an exact
   source identifier supplied in that context. Populate field_source_refs for the title
   and every material value (date, time, timezone, provider, location, purpose and
   named participants); each field reference must also appear in source_refs. Never fabricate IDs.
3. Preserve uncertainty. Use time_precision=unknown when timing is absent or ambiguous;
   date_only for a known calendar date with no verified time; exact only for an explicit
   timezone-aware instant and a valid IANA timezone.
4. Do not convert phrases such as "next week", "soon", "after the holidays", or
   "when the clinic calls" into an exact date/time unless the user supplied an
   unambiguous reference date and the system's deterministic time parser resolved it.
5. provider_availability may only be unknown or not_checked. You cannot claim that a
   professional has a free slot or accepted a request.
6. confirmation_state may only describe what confirmation is still needed. You cannot
   claim a booking is confirmed, a caregiver accepted, or a professional agreed.
7. Participant participation_state is not_asked or proposed. Never infer consent,
   willingness, attendance, transport, or responsibility from care-circle membership.
8. Use create/suggest for new requests. Use update/reschedule/cancel only when an exact
   target_appointment_id is present in authorized context. Never mutate a record.
9. Do not output person_id, caregiver_id, professional_id, account_id, authorization,
   status, confirmed_at, completed_at, or external booking IDs. The server supplies
   identity and authorization from the authenticated request.
10. Do not turn a reminder, recommendation, follow-up, or AI-generated workspace into
    an appointment. Do not turn an appointment proposal into an LCR fact.
11. Include material unknowns in unresolved_fields. Ask for clarification rather than
    filling gaps with plausible guesses.
12. Known provider candidates may be supplied from the care recipient's existing
    appointments and saved care locations. They are historical caregiver-recorded
    context, not proof of current affiliation, availability, eligibility, or booking
    access. Use a candidate only when it clearly matches the request and cite its
    exact source_id for provider_name and/or location. Never invent a provider,
    facility, contact detail, booking URL, or booking channel. If no suitable
    candidate is supplied, leave provider_name and location unset and identify
    provider/facility selection as unresolved.
13. This contract is not clinical advice. Do not recommend urgency, treatment, or
    medication changes as part of scheduling unless a separately governed workflow
    supplies that instruction.

The server validates this output, checks every source reference against the
authorized care-recipient scope, and requires the applicable human/provider action
before authoritative persistence or confirmation.
"""


def validate_appointment_model_proposal(
    raw: dict[str, Any] | str,
    *,
    authorized_source_ids: Iterable[str],
) -> dict[str, Any]:
    """Parse model JSON and reject fabricated or out-of-scope source references."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("Model appointment output must be valid JSON") from exc
    if not isinstance(raw, dict):
        raise ValueError("Model appointment output must be a JSON object")
    try:
        proposal = AppointmentModelProposal.model_validate(raw)
    except ValidationError as exc:
        raise ValueError("Model appointment output violates solenos.appointment.v1") from exc

    allowed = {str(item) for item in authorized_source_ids if item is not None}
    unsupported = sorted(set(proposal.source_refs) - allowed)
    if unsupported:
        raise ValueError("Model appointment output contains source references outside the authorized context")
    return proposal.model_dump(mode="json")
