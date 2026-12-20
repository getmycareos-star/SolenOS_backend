"""Authorization must be revalidated before and after document worker inference."""
import asyncio
import json
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.qwen_background_job import QwenBackgroundJob, QwenJobEvent
from app.models.qwen_model_output import QwenModelOutput
from app.models.qwen_safety_evaluation import QwenSafetyEvaluation
from app.services import qwen_background_worker as worker


def _job_store(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'document-worker-auth.sqlite'}")
    QwenBackgroundJob.__table__.create(bind=engine)
    QwenJobEvent.__table__.create(bind=engine)
    QwenModelOutput.__table__.create(bind=engine)
    QwenSafetyEvaluation.__table__.create(bind=engine)
    sessions = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr(worker, "SessionLocal", sessions)
    return sessions, engine


@pytest.mark.parametrize("revoke_on_permission_check", [1, 3])
def test_document_intake_job_is_cancelled_when_view_documents_is_revoked(
    tmp_path, monkeypatch, revoke_on_permission_check
):
    sessions, engine = _job_store(tmp_path, monkeypatch)
    db = sessions()
    job = QwenBackgroundJob(
        person_id="worker-person",
        caregiver_id="worker-caregiver",
        task_text="Process saved document.",
        context_text=json.dumps({"originating_request_id": "upload-request-123"}),
        evidence_ids_json=json.dumps(["document-evidence-1"]),
        workflow="document_intake",
        status="queued",
        available_at=datetime.now(timezone.utc),
    )
    db.add(job)
    db.commit()
    job_id = job.id
    db.close()

    permission_calls = []
    def require_permission(db, person_id, caregiver_id, permission, **kwargs):
        permission_calls.append({
            "person_id": person_id,
            "caregiver_id": caregiver_id,
            "permission": permission,
            "request_id": kwargs.get("request_id"),
        })
        if len(permission_calls) == revoke_on_permission_check:
            raise HTTPException(status_code=403, detail="permission revoked")
        return object()

    processed = []
    def process_document(evidence_id, person_id, caregiver_id):
        processed.append((evidence_id, person_id, caregiver_id))
        return (
            {"analysis_id": "analysis-worker-test"},
            {"analysis_id": "analysis-worker-test", "intelligence_status": "available", "observations": []},
        )

    monkeypatch.setattr(worker, "require_caregiver_permission", require_permission)
    monkeypatch.setattr(worker, "_process_document_evidence", process_document)

    assert asyncio.run(worker.process_one_qwen_job()) is True

    db = sessions()
    cancelled = db.query(QwenBackgroundJob).filter_by(id=job_id).one()
    assert cancelled.status == "cancelled"
    assert cancelled.error_code == "caregiver_access_revoked"
    assert len(permission_calls) == revoke_on_permission_check
    assert all(call["permission"] == "view_documents" for call in permission_calls)
    assert all(call["request_id"] == "upload-request-123" for call in permission_calls)
    if revoke_on_permission_check == 1:
        assert processed == []
    else:
        assert processed == [("document-evidence-1", "worker-person", "worker-caregiver")]
    event = db.query(QwenJobEvent).filter_by(
        job_id=job_id, event_type="job_cancelled"
    ).one()
    assert event.error_code == "caregiver_access_revoked"
    assert event.metadata_json["required_permission"] == "view_documents"
    assert event.metadata_json["written_to_lcr"] is False
    assert db.query(QwenModelOutput).filter_by(job_id=job_id).count() == 0
    db.close()
    engine.dispose()
