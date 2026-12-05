"""Recover recording transcription claims after a worker stops.

Revision ID: 0079_recording_claim_expiry
Revises: 0078_private_note_draft_sources
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0079_recording_claim_expiry"
down_revision: str | None = "0078_private_note_draft_sources"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _replace_discovery(*, include_expired_claims: bool) -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    eligible = "recording.lifecycle_status = 'uploaded'"
    if include_expired_claims:
        eligible += """
              OR (recording.lifecycle_status = 'transcribing'
                  AND (recording.transcription_claim_expires_at IS NULL
                       OR recording.transcription_claim_expires_at <= CURRENT_TIMESTAMP))
        """
    # Preserve the owner and named grants while removing the legacy public grant.
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION public.revenueos_recording_worker_eligible_organisations(result_limit integer)
        RETURNS TABLE (organisation_id uuid)
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            SELECT DISTINCT recording.organisation_id
            FROM public.recording_sessions AS recording
            WHERE recording.deleted_at IS NULL
              AND ({eligible})
            ORDER BY recording.organisation_id
            LIMIT LEAST(GREATEST(result_limit, 1), 1000)
        $$
        """
    )
    op.execute("REVOKE ALL ON FUNCTION public.revenueos_recording_worker_eligible_organisations(integer) FROM PUBLIC")


def upgrade() -> None:
    op.add_column(
        "recording_sessions",
        sa.Column("transcription_claim_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    _replace_discovery(include_expired_claims=True)


def downgrade() -> None:
    unfinished_claim = (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM recording_sessions WHERE lifecycle_status = 'transcribing' LIMIT 1"))
        .first()
    )
    if unfinished_claim is not None:
        raise RuntimeError("Cannot downgrade while a transcription still needs recovery or completion.")
    _replace_discovery(include_expired_claims=False)
    op.drop_column("recording_sessions", "transcription_claim_expires_at")
