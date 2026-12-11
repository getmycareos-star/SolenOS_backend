"""Caregiver-scoped plugin connection persistence; provider tokens are encrypted."""
import uuid
from sqlalchemy import Column, DateTime, ForeignKey, Index, JSON, String, UniqueConstraint
from sqlalchemy.sql import func
from app.core.database import Base

def _id():
    return str(uuid.uuid4())

class PluginConnection(Base):
    __tablename__ = "plugin_connections"
    __table_args__ = (
        UniqueConstraint("person_id", "caregiver_id", "integration", name="uq_plugin_connection_owner"),
        Index("ix_plugin_connections_owner_status", "person_id", "caregiver_id", "status"),
    )
    id = Column(String(36), primary_key=True, default=_id)
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    integration = Column(String(80), nullable=False)
    status = Column(String(32), nullable=False, default="connected")
    access_token_ciphertext = Column(String, nullable=True)
    refresh_token_ciphertext = Column(String, nullable=True)
    token_expires_at = Column(DateTime(timezone=True), nullable=True)
    granted_scopes = Column(JSON, nullable=False, default=list)
    connected_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_sync_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    last_error_code = Column(String(80), nullable=True)

class PluginOAuthState(Base):
    """Short-lived, single-use state hash; it stores no provider credentials or care text."""
    __tablename__ = "plugin_oauth_states"
    __table_args__ = (Index("ix_plugin_oauth_state_expiry", "expires_at"),)
    id = Column(String(36), primary_key=True, default=_id)
    state_sha256 = Column(String(64), nullable=False, unique=True)
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    integration = Column(String(80), nullable=False)
    redirect_uri = Column(String(1000), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    consumed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
