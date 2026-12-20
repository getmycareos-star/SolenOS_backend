"""Shared SQL predicates for recognizing document-backed evidence.

Keep this classification in one place so evidence APIs and retrieval surfaces
cannot drift into different definitions of document-derived source material.
"""
from sqlalchemy import Text, cast, func, or_, true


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

    marker_columns = {
        name: column(name)
        for name in ("type", "source_type", "evidence_kind")
    }
    if any(value is None for value in marker_columns.values()):
        # Missing classification metadata must never widen access. The caller
        # will exclude all evidence rows until the schema can classify them.
        return true()

    conditions = [
        func.lower(func.coalesce(cast(marker_columns["type"], Text), "")) == "document",
        func.lower(func.coalesce(cast(marker_columns["source_type"], Text), "")) == "document",
        func.lower(func.coalesce(cast(marker_columns["evidence_kind"], Text), "")).in_(
            ("uploaded_document", "document_extraction")
        ),
    ]
    return or_(*conditions)
