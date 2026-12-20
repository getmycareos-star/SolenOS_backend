"""Shared SQL predicates for recognizing document-backed evidence.

Keep this classification in one place so evidence APIs and retrieval surfaces
cannot drift into different definitions of document-derived source material.
"""
from sqlalchemy import Text, cast, false, func, or_


def document_evidence_predicate(source):
    """Return a SQL expression matching document evidence across legacy fields.

    Accepts either an ORM model class or a reflected SQLAlchemy Table. Missing
    optional columns are ignored; callers should use this predicate only on
    evidence-shaped resources and fail closed if the schema is incomplete.
    """
    columns = getattr(source, "c", None)
    if columns is None:
        table = getattr(source, "__table__", None)
        columns = getattr(table, "c", None)

    def column(name):
        if columns is not None:
            return columns.get(name)
        return getattr(source, name, None)

    conditions = []
    for name in ("type", "source_type"):
        value = column(name)
        if value is not None:
            conditions.append(
                func.lower(func.coalesce(cast(value, Text), "")) == "document"
            )

    evidence_kind = column("evidence_kind")
    if evidence_kind is not None:
        conditions.append(
            func.lower(func.coalesce(cast(evidence_kind, Text), "")).in_(
                ("uploaded_document", "document_extraction")
            )
        )

    return or_(*conditions) if conditions else false()
