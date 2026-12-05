import ast
import asyncio
import hashlib
import json
import os
import re
import uuid
from pathlib import Path
from sqlite3 import IntegrityError, connect

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

MIGRATION_HEAD = "0079_recording_claim_expiry"
MIGRATION_HEAD_ROW = (MIGRATION_HEAD,)
POSTGRES_IDENTIFIER_MAX_BYTES = 63
MIGRATION_NAMED_OBJECT_ARGUMENTS = {
    "CheckConstraint": (None, ("name",)),
    "Column": (0, ("name",)),
    "Enum": (None, ("name",)),
    "ForeignKeyConstraint": (None, ("name",)),
    "Index": (0, ("name",)),
    "PrimaryKeyConstraint": (None, ("name",)),
    "Sequence": (0, ("name",)),
    "UniqueConstraint": (None, ("name",)),
    "create_check_constraint": (0, ("constraint_name",)),
    "create_exclude_constraint": (0, ("constraint_name",)),
    "create_foreign_key": (0, ("constraint_name",)),
    "create_index": (0, ("index_name",)),
    "create_primary_key": (0, ("constraint_name",)),
    "create_table": (0, ("table_name",)),
    "create_unique_constraint": (0, ("constraint_name",)),
}
POSTGRES_RAW_DDL_IDENTIFIER_PATTERN = re.compile(
    r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:UNIQUE\s+)?"
    r"(?:INDEX|TRIGGER|POLICY|FUNCTION|TABLE|VIEW|TYPE|SEQUENCE)\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?[\"']?([A-Za-z_][A-Za-z0-9_$]*)",
    flags=re.IGNORECASE,
)
POSTGRES_RAW_CONSTRAINT_IDENTIFIER_PATTERN = re.compile(
    r"\bADD\s+CONSTRAINT\s+[\"']?([A-Za-z_][A-Za-z0-9_$]*)",
    flags=re.IGNORECASE,
)


def test_spin_methodology_migration_constraint_and_cycle(tmp_path: Path, monkeypatch: object) -> None:
    database_path = tmp_path / "spin-methodology.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())

    command.upgrade(configuration, "0076_briefing_source_observation")
    with connect(database_path) as connection:
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'SPIN migration', ?)",
            (organisation_id, f"spin-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Owner')",
            (user_id, f"user-{user_id}", f"{user_id[:8]}@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        with pytest.raises(IntegrityError):
            connection.execute(
                "INSERT INTO organisation_methodology_settings "
                "(organisation_id, selection, updated_by_user_id) VALUES (?, 'spin', ?)",
                (organisation_id, user_id),
            )

    command.upgrade(configuration, "0077_spin_methodology")
    with connect(database_path) as connection:
        connection.execute(
            "INSERT INTO organisation_methodology_settings "
            "(organisation_id, selection, updated_by_user_id) VALUES (?, 'spin', ?)",
            (organisation_id, user_id),
        )
        connection.commit()
        assert connection.execute(
            "SELECT selection FROM organisation_methodology_settings WHERE organisation_id = ?",
            (organisation_id,),
        ).fetchone() == ("spin",)

    command.downgrade(configuration, "0076_briefing_source_observation")
    with connect(database_path) as connection:
        assert connection.execute(
            "SELECT selection FROM organisation_methodology_settings WHERE organisation_id = ?",
            (organisation_id,),
        ).fetchone() == ("none",)

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_post_conversation_draft_migration_schema_and_cycle(tmp_path: Path, monkeypatch: object) -> None:
    database_path = tmp_path / "post-conversation-drafts.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")

    command.upgrade(configuration, "0071_assignment_tombstones")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "conversation_draft_generations" not in tables
        workspace_columns = {row[1] for row in connection.execute("PRAGMA table_info(conversation_user_workspaces)")}
        assert "user_edited_at" not in workspace_columns

    command.upgrade(configuration, "0072_post_conversation_drafts")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0072_post_conversation_drafts",
        )
        columns = {row[1] for row in connection.execute("PRAGMA table_info(conversation_draft_generations)")}
        assert {
            "interaction_id",
            "meeting_id",
            "transcript_version_id",
            "transcript_version",
            "source_recording_session_id",
            "source_evidence_id",
            "user_id",
            "status",
            "source_fingerprint",
            "content_fingerprint",
            "enhanced_notes",
            "follow_up_draft",
            "framework_included",
            "attempt_count",
            "orchestration_attempt_count",
            "max_attempts",
            "worker_id",
            "lease_mode",
            "lease_expires_at",
            "next_attempt_at",
            "workspace_applied_at",
        }.issubset(columns)
        indexes = {row[1] for row in connection.execute("PRAGMA index_list(conversation_draft_generations)")}
        assert "ix_conversation_draft_generations_owner_status" in indexes
        workspace_columns = {row[1] for row in connection.execute("PRAGMA table_info(conversation_user_workspaces)")}
        assert "user_edited_at" in workspace_columns

    command.downgrade(configuration, "0071_assignment_tombstones")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "conversation_draft_generations" not in tables
        workspace_columns = {row[1] for row in connection.execute("PRAGMA table_info(conversation_user_workspaces)")}
        assert "user_edited_at" not in workspace_columns

    command.upgrade(configuration, "head")


def test_private_note_draft_source_migration_backfills_input_trace_and_cycles(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "private-note-draft-sources.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")

    command.upgrade(configuration, "0077_spin_methodology")
    with connect(database_path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(conversation_draft_generations)")}
        assert "source_live_notes" not in columns
        assert "input_fingerprint" not in columns

    command.upgrade(configuration, MIGRATION_HEAD)
    with connect(database_path) as connection:
        column_rows = {row[1]: row for row in connection.execute("PRAGMA table_info(conversation_draft_generations)")}
        assert {
            "source_live_notes",
            "source_live_notes_fingerprint",
            "source_workspace_lock_version",
            "input_fingerprint",
            "draft_schema_version",
        }.issubset(column_rows)
        # A pre-0078 worker can still insert during a rolling deploy. The new
        # worker fails closed before processing a row whose trace is null.
        assert column_rows["input_fingerprint"][3] == 0
        table_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'conversation_draft_generations'"
        ).fetchone()[0]
        assert "ck_conversation_draft_gen_source_worker_fence" in table_sql
        assert "next_attempt_at IS NOT NULL" in table_sql

    command.downgrade(configuration, "0077_spin_methodology")
    with connect(database_path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(conversation_draft_generations)")}
        assert "source_live_notes" not in columns
        assert "input_fingerprint" not in columns

    command.upgrade(configuration, "head")


def test_briefing_delivery_worker_migration_schema_and_cycle(tmp_path: Path, monkeypatch: object) -> None:
    database_path = tmp_path / "briefing-delivery-worker.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    outbox_id = str(uuid.uuid4())
    lifecycle_columns = {
        "delivery_intent",
        "delivery_timezone",
        "operation_key",
        "attempt_count",
        "max_attempts",
        "next_attempt_at",
        "worker_id",
        "lease_expires_at",
        "connection_id",
        "submission_started_at",
        "provider_message_id",
        "sent_at",
        "failed_at",
        "failure_code",
        "source_observed_at",
    }

    command.upgrade(configuration, "0072_post_conversation_drafts")
    with connect(database_path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(conversation_briefing_outbox)")}
        assert lifecycle_columns.isdisjoint(columns)
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Briefing migration', ?)",
            (organisation_id, f"briefing-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Briefing owner')",
            (user_id, f"briefing-user-{user_id}", f"{user_id[:8]}@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        connection.execute(
            """
            INSERT INTO conversation_briefing_outbox
                (id, organisation_id, user_id, kind, status, deduplication_key,
                 source_fingerprint, subject, body_text, href, prepared_for_at)
            VALUES (?, ?, ?, 'morning_digest', 'prepared', 'legacy-preview', ?,
                    'Legacy preview', 'Never deliver this historical preview.', '/',
                    '2026-01-01 07:30:00')
            """,
            (outbox_id, organisation_id, user_id, "a" * 64),
        )
        connection.commit()

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW
        columns = {row[1] for row in connection.execute("PRAGMA table_info(conversation_briefing_outbox)")}
        assert lifecycle_columns.issubset(columns)
        indexes = {row[1] for row in connection.execute("PRAGMA index_list(conversation_briefing_outbox)")}
        assert {
            "ix_conversation_briefing_outbox_due",
            "ix_conversation_briefing_outbox_lease",
        }.issubset(indexes)
        table_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'conversation_briefing_outbox'"
        ).fetchone()
        assert table_sql is not None
        assert "'queued', 'sending', 'sent', 'failed', 'superseded', 'cancelled'" in table_sql[0]
        assert connection.execute(
            "SELECT delivery_intent, status FROM conversation_briefing_outbox WHERE id = ?",
            (outbox_id,),
        ).fetchone() == ("preview", "cancelled")
        source_times = connection.execute(
            "SELECT created_at, source_observed_at FROM conversation_briefing_outbox WHERE id = ?",
            (outbox_id,),
        ).fetchone()
        assert source_times is not None
        assert source_times[1] == source_times[0]

    command.downgrade(configuration, "0072_post_conversation_drafts")
    with connect(database_path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(conversation_briefing_outbox)")}
        assert lifecycle_columns.isdisjoint(columns)

    command.upgrade(configuration, "head")


def test_progressive_transcript_guard_lifecycle_and_downgrade_safety(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "progressive-transcript-guards.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    organisation_id = str(uuid.uuid4())
    interaction_id = str(uuid.uuid4())
    recording_id = str(uuid.uuid4())
    version_id = str(uuid.uuid4())
    retired_version_id = str(uuid.uuid4())
    segment_id = str(uuid.uuid4())

    command.upgrade(configuration, "0073_briefing_delivery_worker")
    with connect(database_path) as connection:
        connection.execute(
            """
            INSERT INTO transcript_versions
                (id, organisation_id, interaction_id, recording_session_id, version,
                 raw_text, language, source, status, provider_name)
            VALUES (?, ?, ?, ?, 1, 'First provisional turn', 'en-AU',
                    'progressive', 'provisional', 'openai')
            """,
            (version_id, organisation_id, interaction_id, recording_id),
        )
        connection.execute(
            """
            INSERT INTO transcript_segments
                (id, organisation_id, transcript_version_id, sequence_number,
                 start_ms, end_ms, speaker_label, speaker_role, text)
            VALUES (?, ?, ?, 0, 0, 1000, NULL, 'unknown', 'First provisional turn')
            """,
            (segment_id, organisation_id, version_id),
        )
        connection.commit()
        with pytest.raises(IntegrityError, match="immutable"):
            connection.execute(
                "UPDATE transcript_versions SET raw_text = 'Updated provisional turn' WHERE id = ?",
                (version_id,),
            )
        connection.rollback()

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW
        connection.execute(
            "UPDATE transcript_versions SET raw_text = 'Updated provisional turn' WHERE id = ?",
            (version_id,),
        )
        connection.execute(
            "UPDATE transcript_segments SET end_ms = 1200, text = 'Updated provisional turn' WHERE id = ?",
            (segment_id,),
        )
        connection.commit()

    with pytest.raises(RuntimeError, match="provisional progressive data"):
        command.downgrade(configuration, "0073_briefing_delivery_worker")

    with connect(database_path) as connection:
        # SQLite DDL is non-transactional. Later reversible migrations are
        # removed before the guarded 0074 downgrade refuses, leaving 0074 as
        # the truthful current revision.
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0074_progressive_transcript",
        )
        connection.execute(
            """
            UPDATE transcript_versions
            SET raw_text = 'Authoritative batch transcript', source = 'recorded_audio',
                status = 'final', provider_name = 'openai', provider_request_id = 'batch-request'
            WHERE id = ?
            """,
            (version_id,),
        )
        connection.commit()
        with pytest.raises(IntegrityError, match="immutable"):
            connection.execute(
                "UPDATE transcript_versions SET raw_text = 'Tampered final transcript' WHERE id = ?",
                (version_id,),
            )
        connection.rollback()
        with pytest.raises(IntegrityError, match="immutable"):
            connection.execute(
                "UPDATE transcript_segments SET text = 'Tampered final segment' WHERE id = ?",
                (segment_id,),
            )
        connection.rollback()
        connection.execute(
            "UPDATE transcript_versions SET status = 'deleted', deleted_at = CURRENT_TIMESTAMP WHERE id = ?",
            (version_id,),
        )
        connection.commit()
        with pytest.raises(IntegrityError, match="immutable"):
            connection.execute(
                "UPDATE transcript_versions SET status = 'final', deleted_at = NULL WHERE id = ?",
                (version_id,),
            )
        connection.rollback()
        connection.execute(
            """
            INSERT INTO transcript_versions
                (id, organisation_id, interaction_id, recording_session_id, version,
                 raw_text, language, source, status, provider_name, deleted_at)
            VALUES (?, ?, ?, ?, 1, 'Retired provisional history', 'en-AU',
                    'progressive', 'deleted', 'openai', CURRENT_TIMESTAMP)
            """,
            (retired_version_id, organisation_id, str(uuid.uuid4()), str(uuid.uuid4())),
        )
        connection.commit()

    command.downgrade(configuration, "0073_briefing_delivery_worker")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0073_briefing_delivery_worker",
        )
    command.upgrade(configuration, "head")


def test_automatic_draft_job_origin_backfill_and_immutability(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "automatic-draft-job-origin.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    organisation_id = uuid.uuid4().hex
    user_id = uuid.uuid4().hex
    interaction_id = uuid.uuid4().hex
    meeting_id = uuid.uuid4().hex
    transcript_id = uuid.uuid4().hex
    transcript_version_id = uuid.uuid4().hex
    generation_id = uuid.uuid4().hex
    job_id = uuid.uuid4().hex
    audit_id = uuid.uuid4().hex

    command.upgrade(configuration, "0074_progressive_transcript")
    with connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Draft origin tenant', ?)",
            (organisation_id, f"draft-origin-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Draft owner')",
            (user_id, f"draft-origin-{user_id}", f"{user_id}@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        connection.execute(
            """
            INSERT INTO interactions
                (id, organisation_id, interaction_type, lifecycle_status, title,
                 creation_origin, created_by_user_id)
            VALUES (?, ?, 'online_meeting', 'completed', 'Draft origin meeting',
                    'meeting_compatibility', ?)
            """,
            (interaction_id, organisation_id, user_id),
        )
        connection.execute(
            """
            INSERT INTO meetings
                (id, organisation_id, interaction_id, title, meeting_date,
                 meeting_type, status, owner_user_id, created_by, updated_by)
            VALUES (?, ?, ?, 'Draft origin meeting', '2026-10-01 01:00:00',
                    'remote', 'completed', ?, ?, ?)
            """,
            (meeting_id, organisation_id, interaction_id, user_id, user_id, user_id),
        )
        connection.execute(
            """
            INSERT INTO transcripts
                (id, organisation_id, meeting_id, raw_text, language, version, source)
            VALUES (?, ?, ?, 'Final relationship conversation.', 'en-AU', 1, 'manual')
            """,
            (transcript_id, organisation_id, meeting_id),
        )
        connection.execute(
            """
            INSERT INTO transcript_versions
                (id, organisation_id, interaction_id, meeting_id, transcript_id,
                 version, raw_text, language, source, status)
            VALUES (?, ?, ?, ?, ?, 1, 'Final relationship conversation.',
                    'en-AU', 'manual', 'final')
            """,
            (transcript_version_id, organisation_id, interaction_id, meeting_id, transcript_id),
        )
        connection.execute(
            """
            INSERT INTO conversation_draft_generations
                (id, organisation_id, interaction_id, meeting_id, transcript_version_id,
                 transcript_version, user_id, status, source_fingerprint, max_attempts)
            VALUES (?, ?, ?, ?, ?, 1, ?, 'processing', ?, 3)
            """,
            (
                generation_id,
                organisation_id,
                interaction_id,
                meeting_id,
                transcript_version_id,
                user_id,
                "a" * 64,
            ),
        )
        connection.execute(
            """
            INSERT INTO ai_jobs
                (id, organisation_id, meeting_id, transcript_id, transcript_version,
                 job_type, status, prompt_key, prompt_version, schema_version,
                 idempotency_key, requested_by_user_id)
            VALUES (?, ?, ?, ?, 1, 'executive_summary', 'pending',
                    'executive-summary-v1', 1, 1, 'automatic-draft-existing', ?)
            """,
            (job_id, organisation_id, meeting_id, transcript_id, user_id),
        )
        connection.execute(
            """
            INSERT INTO meeting_audit_events
                (id, organisation_id, meeting_id, actor_user_id, action,
                 entity_type, entity_id, changed_fields, metadata_json, version)
            VALUES (?, ?, ?, ?, 'ai_job_created', 'ai_job', ?, '[]', ?, 1)
            """,
            (
                audit_id,
                organisation_id,
                meeting_id,
                user_id,
                job_id,
                json.dumps(
                    {
                        "job_id": str(uuid.UUID(job_id)),
                        "automatic_draft_generation_id": str(uuid.UUID(generation_id)),
                    }
                ),
            ),
        )
        connection.commit()

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW
        columns = {row[1] for row in connection.execute("PRAGMA table_info(ai_jobs)")}
        assert "automatic_draft_generation_id" in columns
        assert connection.execute(
            "SELECT automatic_draft_generation_id FROM ai_jobs WHERE id = ?",
            (job_id,),
        ).fetchone() == (generation_id,)
        expected_input_fingerprint = hashlib.sha256(f"{'a' * 64}\0none\0{1}".encode("ascii")).hexdigest()
        assert connection.execute(
            "SELECT source_live_notes, source_live_notes_fingerprint, "
            "source_workspace_lock_version, input_fingerprint, draft_schema_version "
            "FROM conversation_draft_generations WHERE id = ?",
            (generation_id,),
        ).fetchone() == (None, None, None, expected_input_fingerprint, 1)
        connection.execute(
            "UPDATE conversation_draft_generations "
            "SET source_live_notes = ?, source_live_notes_fingerprint = ?, "
            "source_workspace_lock_version = 1, next_attempt_at = ? "
            "WHERE id = ?",
            ("Pinned owner-private note.", "b" * 64, "9999-12-31 23:59:59.000000", generation_id),
        )
        connection.commit()

    with pytest.raises(
        RuntimeError,
        match="Cannot downgrade private note draft sources while pinned personal-note snapshots exist",
    ):
        command.downgrade(configuration, "0077_spin_methodology")
    with connect(database_path) as connection:
        # SQLite has already applied the reversible recording claim downgrade.
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0078_private_note_draft_sources",
        )
        connection.execute(
            "UPDATE conversation_draft_generations "
            "SET source_live_notes = NULL, source_live_notes_fingerprint = NULL, "
            "source_workspace_lock_version = NULL, next_attempt_at = NULL "
            "WHERE id = ?",
            (generation_id,),
        )
        connection.commit()

    with connect(database_path) as connection:
        indexes = {row[1] for row in connection.execute("PRAGMA index_list(ai_jobs)")}
        assert "ix_ai_jobs_organisation_automatic_draft_generation" in indexes
        triggers = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'ai_jobs'"
            )
        }
        assert {
            "ai_jobs_validate_transcript_trace",
            "ai_jobs_prevent_trace_change",
            "ai_jobs_automatic_draft_origin_immutable",
        }.issubset(triggers)
        with pytest.raises(IntegrityError, match="origin is immutable"):
            connection.execute(
                "UPDATE ai_jobs SET automatic_draft_generation_id = NULL WHERE id = ?",
                (job_id,),
            )
        connection.rollback()
        with pytest.raises(IntegrityError, match="origin is immutable"):
            connection.execute(
                "UPDATE ai_jobs SET automatic_draft_generation_id = ? WHERE id = ?",
                (uuid.uuid4().hex, job_id),
            )
        connection.rollback()
        connection.execute("UPDATE ai_jobs SET status = 'running' WHERE id = ?", (job_id,))
        connection.commit()

    with pytest.raises(
        RuntimeError,
        match="Cannot downgrade automatic draft origin guards while tagged AI jobs exist",
    ):
        command.downgrade(configuration, "0074_progressive_transcript")
    with connect(database_path) as connection:
        # The reversible 0076 step has already been removed before the guarded
        # 0075 downgrade refuses on SQLite's non-transactional DDL path.
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0075_automatic_draft_job_origin",
        )
        connection.execute(
            "DELETE FROM meeting_audit_events WHERE id = ?",
            (audit_id,),
        )
        connection.execute("DELETE FROM ai_jobs WHERE id = ?", (job_id,))
        connection.execute(
            "DELETE FROM conversation_draft_generations WHERE id = ?",
            (generation_id,),
        )
        connection.commit()

    command.downgrade(configuration, "0074_progressive_transcript")
    with connect(database_path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(ai_jobs)")}
        assert "automatic_draft_generation_id" not in columns
        triggers = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'ai_jobs'"
            )
        }
        assert {
            "ai_jobs_validate_transcript_trace",
            "ai_jobs_prevent_trace_change",
        }.issubset(triggers)
    command.upgrade(configuration, "head")


def _call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    if isinstance(node.func, ast.Name):
        return node.func.id
    return None


def _literal_identifier(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Call) and _call_name(node) == "f" and node.args:
        return _literal_identifier(node.args[0])
    return None


def _explicit_migration_identifiers(migration_path: Path) -> set[str]:
    source = migration_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(migration_path))
    identifiers = {match.group(1) for match in POSTGRES_RAW_DDL_IDENTIFIER_PATTERN.finditer(source)}
    identifiers.update(match.group(1) for match in POSTGRES_RAW_CONSTRAINT_IDENTIFIER_PATTERN.finditer(source))

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node)
        arguments = MIGRATION_NAMED_OBJECT_ARGUMENTS.get(name or "")
        if arguments is None:
            continue
        positional_index, keyword_names = arguments
        if positional_index is not None and len(node.args) > positional_index:
            identifier = _literal_identifier(node.args[positional_index])
            if identifier is not None:
                identifiers.add(identifier)
        for keyword in node.keywords:
            if keyword.arg in keyword_names:
                identifier = _literal_identifier(keyword.value)
                if identifier is not None:
                    identifiers.add(identifier)

    return identifiers


def test_migration_revision_identifiers_fit_alembic_version_column() -> None:
    configuration = Config("alembic.ini")
    script = ScriptDirectory.from_config(configuration)

    revision_ids = [revision.revision for revision in script.walk_revisions()]

    assert revision_ids
    assert all(len(revision_id) <= 32 for revision_id in revision_ids)


def test_explicit_postgresql_migration_identifiers_fit_server_limit() -> None:
    migrations_path = Path(__file__).parents[1] / "alembic" / "versions"
    violations = sorted(
        (migration_path.name, identifier, len(identifier.encode("utf-8")))
        for migration_path in migrations_path.glob("*.py")
        for identifier in _explicit_migration_identifiers(migration_path)
        if len(identifier.encode("utf-8")) > POSTGRES_IDENTIFIER_MAX_BYTES
    )

    assert not violations, (
        f"PostgreSQL identifiers must be at most {POSTGRES_IDENTIFIER_MAX_BYTES} bytes; found {violations}"
    )


def test_production_crm_connector_migration_is_scoped_immutable_and_reversible(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "production-crm-connectors.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    tables = {
        "crm_connection_states",
        "crm_owner_mappings",
        "crm_sync_cursors",
        "crm_sync_jobs",
        "crm_sync_receipts",
        "crm_conflicts",
        "crm_writeback_previews",
    }

    command.upgrade(configuration, "0057_google_workspace_sales")
    with connect(database_path) as connection:
        existing = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert tables.isdisjoint(existing)

    command.upgrade(configuration, "head")
    organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    connection_id = str(uuid.uuid4())
    receipt_id = str(uuid.uuid4())
    with connect(database_path) as connection:
        existing = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert tables.issubset(existing)
        for table in tables:
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            assert "organisation_id" in columns
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'CRM migration', ?)",
            (organisation_id, f"crm-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'CRM admin')",
            (user_id, f"crm-{user_id}", f"{user_id}@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO integration_connections "
            "(id, organisation_id, connector_key, connection_status, created_by_user_id, capability_state_json, "
            "granted_scopes_json, metadata_version) VALUES (?, ?, 'hubspot', 'active', ?, '[]', '[]', 1)",
            (connection_id, organisation_id, user_id),
        )
        with pytest.raises(IntegrityError):
            connection.execute(
                "INSERT INTO integration_connections "
                "(id, organisation_id, connector_key, connection_status, created_by_user_id, "
                "capability_state_json, granted_scopes_json, metadata_version) "
                "VALUES (?, ?, 'salesforce', 'active', ?, '[]', '[]', 1)",
                (str(uuid.uuid4()), organisation_id, user_id),
            )
        connection.execute(
            "INSERT INTO crm_sync_receipts "
            "(id, organisation_id, connection_id, provider_key, direction, object_type, operation, status, "
            "idempotency_key, field_keys_json) "
            "VALUES (?, ?, ?, 'hubspot', 'inbound', 'account', 'observe', 'skipped', ?, '[]')",
            (receipt_id, organisation_id, connection_id, "a" * 64),
        )
        with pytest.raises(IntegrityError):
            connection.execute(
                "UPDATE crm_sync_receipts SET status = 'applied' WHERE id = ?",
                (receipt_id,),
            )
        connection.commit()

    command.downgrade(configuration, "0057_google_workspace_sales")
    with connect(database_path) as connection:
        existing = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert tables.isdisjoint(existing)
    command.upgrade(configuration, "head")


def test_live_prospect_provider_migration_schema_and_cycle(tmp_path: Path, monkeypatch: object) -> None:
    database_path = tmp_path / "live-prospect-provider-migration.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    provider_columns = {
        "credit_operation_id",
        "selling_profile_revision_id",
        "provider_mode",
        "provider_request_id",
        "provider_outcome",
        "provider_units",
        "successful_units",
        "provider_cost_micros",
        "provider_cost_currency",
    }

    command.upgrade(configuration, "0054_credits_variable_cost")
    with connect(database_path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(prospect_research_runs)")}
        assert provider_columns.isdisjoint(columns)

    command.upgrade(configuration, "head")
    organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    target_id = str(uuid.uuid4())
    run_id = str(uuid.uuid4())
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW
        columns = {row[1] for row in connection.execute("PRAGMA table_info(prospect_research_runs)")}
        assert provider_columns.issubset(columns)
        indexes = {row[1] for row in connection.execute("PRAGMA index_list(prospect_research_runs)")}
        assert "ix_prospect_runs_org_provider_outcome" in indexes
        table_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'prospect_research_runs'"
        ).fetchone()
        assert table_sql is not None and "uq_prospect_runs_credit_operation" in table_sql[0]
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Migration organisation', ?)",
            (organisation_id, f"migration-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Migration user')",
            (user_id, f"migration-{user_id}", f"{user_id}@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO prospect_research_targets "
            "(id, organisation_id, provider_key, provider_candidate_id, name, normalized_domain, "
            "website_url, provider_attribution) VALUES (?, ?, 'fixture', 'fixture:migration', "
            "'Migration target', 'migration.example', 'https://migration.example', 'Migration fixture')",
            (target_id, organisation_id),
        )
        connection.execute(
            "INSERT INTO prospect_research_runs "
            "(id, organisation_id, target_id, requested_by_user_id, status, provider_key, provider_version, "
            "schema_version, request_fingerprint, idempotency_key, provider_mode, provider_outcome) "
            "VALUES (?, ?, ?, ?, 'unknown', 'fixture', 'v1', 1, ?, 'migration-unknown', 'external', 'unknown')",
            (run_id, organisation_id, target_id, user_id, "a" * 64),
        )
        connection.commit()

    command.downgrade(configuration, "0054_credits_variable_cost")
    with connect(database_path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(prospect_research_runs)")}
        assert provider_columns.isdisjoint(columns)
        assert connection.execute("SELECT status FROM prospect_research_runs WHERE id = ?", (run_id,)).fetchone() == (
            "failed",
        )

    command.upgrade(configuration, "head")


def test_microsoft_365_migration_is_provider_neutral_tenant_scoped_and_reversible(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "microsoft-365-migration.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    tables = {
        "provider_outbound_operations",
        "provider_replies",
        "provider_calendar_events",
        "provider_sync_states",
    }
    command.upgrade(configuration, "0055_live_prospect_provider")
    with connect(database_path) as connection:
        existing = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert tables.isdisjoint(existing)

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        existing = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert tables.issubset(existing)
        connection_columns = {row[1] for row in connection.execute("PRAGMA table_info(integration_connections)")}
        assert {"external_account_email", "external_tenant_id"}.issubset(connection_columns)
        state_columns = {row[1] for row in connection.execute("PRAGMA table_info(oauth_connection_states)")}
        assert {"pkce_verifier_encrypted", "pkce_nonce", "oidc_nonce_hash"}.issubset(state_columns)
        for table in tables:
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            assert "organisation_id" in columns
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW

    command.downgrade(configuration, "0055_live_prospect_provider")
    with connect(database_path) as connection:
        existing = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert tables.isdisjoint(existing)
        connection_columns = {row[1] for row in connection.execute("PRAGMA table_info(integration_connections)")}
        assert "external_account_email" not in connection_columns

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        existing = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert tables.issubset(existing)


def test_google_workspace_migration_widens_provider_state_and_enforces_one_primary_mailbox(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "google-workspace-migration.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0056_microsoft_365_sales")
    organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    microsoft_id = str(uuid.uuid4())
    google_id = str(uuid.uuid4())
    with connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Google migration', ?)",
            (organisation_id, f"google-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Seller')",
            (user_id, f"user-{user_id}", "seller@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'member')",
            (organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO integration_connections "
            "(id, organisation_id, connector_key, connection_status, created_by_user_id, "
            "capability_state_json, granted_scopes_json) "
            "VALUES (?, ?, 'microsoft_365', 'active', ?, '[]', '[]')",
            (microsoft_id, organisation_id, user_id),
        )
        connection.commit()

    command.upgrade(configuration, "head")
    provider_tables = (
        "provider_outbound_operations",
        "provider_replies",
        "provider_calendar_events",
        "provider_sync_states",
    )
    with connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        for table in (
            "integration_connections",
            "oauth_connection_states",
            "encrypted_connector_credentials",
            "action_executions",
            *provider_tables,
        ):
            sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()[0]
            assert "google_workspace" in sql
        indexes = {row[1] for row in connection.execute("PRAGMA index_list(integration_connections)")}
        assert "uq_integration_connections_org_mailbox_owner" in indexes
        with pytest.raises(IntegrityError):
            connection.execute(
                "INSERT INTO integration_connections "
                "(id, organisation_id, connector_key, connection_status, created_by_user_id, "
                "capability_state_json, granted_scopes_json) "
                "VALUES (?, ?, 'google_workspace', 'active', ?, '[]', '[]')",
                (google_id, organisation_id, user_id),
            )
        connection.rollback()
        connection.execute(
            "UPDATE integration_connections SET connection_status = 'revoked', revoked_at = CURRENT_TIMESTAMP "
            "WHERE id = ?",
            (microsoft_id,),
        )
        connection.execute(
            "INSERT INTO integration_connections "
            "(id, organisation_id, connector_key, connection_status, created_by_user_id, "
            "capability_state_json, granted_scopes_json) "
            "VALUES (?, ?, 'google_workspace', 'active', ?, '[]', '[]')",
            (google_id, organisation_id, user_id),
        )
        connection.commit()

    command.downgrade(configuration, "0056_microsoft_365_sales")
    with connect(database_path) as connection:
        assert connection.execute(
            "SELECT count(*) FROM integration_connections WHERE connector_key = 'google_workspace'"
        ).fetchone() == (0,)
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("0056_microsoft_365_sales",)
        sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'provider_sync_states'"
        ).fetchone()[0]
        assert "google_workspace" not in sql

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_terms_acceptance_migration_is_tenant_consistent_immutable_and_reversible(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "terms-acceptance-migration.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")

    command.upgrade(configuration, "0062_live_stripe_billing")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "terms_acceptances" not in tables

    command.upgrade(configuration, "head")
    organisation_a = str(uuid.uuid4())
    organisation_b = str(uuid.uuid4())
    user_a = str(uuid.uuid4())
    user_b = str(uuid.uuid4())
    acceptance_id = str(uuid.uuid4())
    with connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        billing_columns = {row[1] for row in connection.execute("PRAGMA table_info(billing_operations)")}
        assert "terms_acceptance_id" in billing_columns
        billing_foreign_tables = {row[2] for row in connection.execute("PRAGMA foreign_key_list(billing_operations)")}
        assert "terms_acceptances" in billing_foreign_tables
        for organisation_id, user_id, suffix in (
            (organisation_a, user_a, "a"),
            (organisation_b, user_b, "b"),
        ):
            connection.execute(
                "INSERT INTO organisations (id, name, slug) VALUES (?, ?, ?)",
                (organisation_id, f"Terms tenant {suffix}", f"terms-{suffix}-{organisation_id[:8]}"),
            )
            connection.execute(
                "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, ?)",
                (user_id, f"terms-{user_id}", f"{user_id}@example.test", f"Terms admin {suffix}"),
            )
            connection.execute(
                "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
                (organisation_id, user_id),
            )
        connection.execute(
            "INSERT INTO terms_acceptances "
            "(id, organisation_id, accepted_by_user_id, release_status, terms_version, terms_sha256, "
            "terms_effective_date, accepted_at, acceptance_source, privacy_notice_version, "
            "privacy_notice_sha256, privacy_notice_effective_date, privacy_notice_presented_at) "
            "VALUES (?, ?, ?, 'draft', 'owner-review-draft-v1', ?, NULL, ?, 'trial_onboarding', "
            "'owner-review-draft-v1', ?, NULL, ?)",
            (
                acceptance_id,
                organisation_a,
                user_a,
                "a" * 64,
                "2026-09-10T00:00:00+00:00",
                "b" * 64,
                "2026-09-10T00:00:00+00:00",
            ),
        )
        connection.commit()
        with pytest.raises(IntegrityError):
            connection.execute(
                "INSERT INTO terms_acceptances "
                "(id, organisation_id, accepted_by_user_id, release_status, terms_version, terms_sha256, "
                "accepted_at, acceptance_source, privacy_notice_version, privacy_notice_sha256, "
                "privacy_notice_presented_at) "
                "VALUES (?, ?, ?, 'draft', 'owner-review-draft-v1', ?, ?, 'subscription_checkout', "
                "'owner-review-draft-v1', ?, ?)",
                (
                    str(uuid.uuid4()),
                    organisation_a,
                    user_a,
                    "a" * 64,
                    "2026-09-10T00:00:01+00:00",
                    "b" * 64,
                    "2026-09-10T00:00:01+00:00",
                ),
            )
        connection.rollback()
        malformed_releases = (
            ("", "c" * 64, "privacy-v1", "b" * 64, "draft", None, None),
            ("blank-hash-v1", "", "privacy-v1", "b" * 64, "draft", None, None),
            ("invalid-privacy-hash-v1", "c" * 64, "privacy-v1", "z" * 64, "draft", None, None),
            ("approved-without-dates-v1", "c" * 64, "privacy-v1", "b" * 64, "approved", None, None),
        )
        for (
            terms_version,
            terms_hash,
            privacy_version,
            privacy_hash,
            status,
            terms_date,
            privacy_date,
        ) in malformed_releases:
            with pytest.raises(IntegrityError):
                connection.execute(
                    "INSERT INTO terms_acceptances "
                    "(id, organisation_id, accepted_by_user_id, release_status, terms_version, terms_sha256, "
                    "terms_effective_date, accepted_at, acceptance_source, privacy_notice_version, "
                    "privacy_notice_sha256, privacy_notice_effective_date, privacy_notice_presented_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'trial_onboarding', ?, ?, ?, ?)",
                    (
                        str(uuid.uuid4()),
                        organisation_a,
                        user_a,
                        status,
                        terms_version,
                        terms_hash,
                        terms_date,
                        "2026-09-10T00:00:03+00:00",
                        privacy_version,
                        privacy_hash,
                        privacy_date,
                        "2026-09-10T00:00:03+00:00",
                    ),
                )
            connection.rollback()
        with pytest.raises(IntegrityError):
            connection.execute(
                "INSERT INTO terms_acceptances "
                "(id, organisation_id, accepted_by_user_id, release_status, terms_version, terms_sha256, "
                "accepted_at, acceptance_source, privacy_notice_version, privacy_notice_sha256, "
                "privacy_notice_presented_at) "
                "VALUES (?, ?, ?, 'draft', 'owner-review-draft-v1', ?, ?, 'trial_onboarding', "
                "'owner-review-draft-v1', ?, ?)",
                (
                    str(uuid.uuid4()),
                    organisation_a,
                    user_a,
                    "c" * 64,
                    "2026-09-10T00:00:02+00:00",
                    "b" * 64,
                    "2026-09-10T00:00:02+00:00",
                ),
            )
        connection.rollback()
        with pytest.raises(IntegrityError):
            connection.execute(
                "INSERT INTO terms_acceptances "
                "(id, organisation_id, accepted_by_user_id, release_status, terms_version, terms_sha256, "
                "accepted_at, acceptance_source, privacy_notice_version, privacy_notice_sha256, "
                "privacy_notice_presented_at) "
                "VALUES (?, ?, ?, 'draft', 'invalid-hash-v1', ?, ?, 'trial_onboarding', "
                "'owner-review-draft-v1', ?, ?)",
                (
                    str(uuid.uuid4()),
                    organisation_a,
                    user_a,
                    "z" * 64,
                    "2026-09-10T00:00:02+00:00",
                    "b" * 64,
                    "2026-09-10T00:00:02+00:00",
                ),
            )
        connection.rollback()
        with pytest.raises(IntegrityError):
            connection.execute(
                "INSERT INTO terms_acceptances "
                "(id, organisation_id, accepted_by_user_id, release_status, terms_version, terms_sha256, "
                "accepted_at, acceptance_source, privacy_notice_version, privacy_notice_sha256, "
                "privacy_notice_presented_at) "
                "VALUES (?, ?, ?, 'draft', 'other-draft', ?, ?, 'trial_onboarding', "
                "'owner-review-draft-v1', ?, ?)",
                (
                    str(uuid.uuid4()),
                    organisation_a,
                    user_b,
                    "c" * 64,
                    "2026-09-10T00:00:02+00:00",
                    "b" * 64,
                    "2026-09-10T00:00:02+00:00",
                ),
            )
        connection.rollback()
        with pytest.raises(IntegrityError):
            connection.execute(
                "INSERT INTO billing_operations "
                "(id, organisation_id, requested_by_user_id, operation_type, idempotency_key, "
                "request_fingerprint, status, terms_acceptance_id) "
                "VALUES (?, ?, ?, 'checkout', 'cross-tenant-terms-authority', ?, 'failed', ?)",
                (str(uuid.uuid4()), organisation_b, user_b, "d" * 64, acceptance_id),
            )
        connection.rollback()
        with pytest.raises(IntegrityError):
            connection.execute(
                "UPDATE terms_acceptances SET acceptance_source = 'subscription_checkout' WHERE id = ?",
                (acceptance_id,),
            )
        connection.rollback()
        with pytest.raises(IntegrityError):
            connection.execute("DELETE FROM terms_acceptances WHERE id = ?", (acceptance_id,))
        connection.rollback()

    command.downgrade(configuration, "0062_live_stripe_billing")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "terms_acceptances" not in tables
        assert "terms_acceptance_id" not in {
            row[1] for row in connection.execute("PRAGMA table_info(billing_operations)")
        }
    command.upgrade(configuration, "head")


def test_user_deauthorisation_migration_backfills_and_is_reversible(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "user-deauthorisation-migration.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())

    command.upgrade(configuration, "0063_terms_acceptance")
    with connect(database_path) as connection:
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Authority tenant', ?)",
            (organisation_id, f"authority-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Authority member')",
            (user_id, f"user_{user_id.replace('-', '')}", f"{user_id}@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'member')",
            (organisation_id, user_id),
        )
        connection.commit()
        assert "authority_version" not in {
            row[1] for row in connection.execute("PRAGMA table_info(organisation_memberships)")
        }

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(organisation_memberships)")}
        assert {"authority_version", "authentication_valid_after"}.issubset(columns)
        assert connection.execute(
            "SELECT authority_version, authentication_valid_after FROM organisation_memberships "
            "WHERE organisation_id = ? AND user_id = ?",
            (organisation_id, user_id),
        ).fetchone() == (1, None)
        with pytest.raises(IntegrityError):
            connection.execute(
                "UPDATE organisation_memberships SET authority_version = 0 WHERE organisation_id = ? AND user_id = ?",
                (organisation_id, user_id),
            )
        connection.rollback()

    command.downgrade(configuration, "0063_terms_acceptance")
    with connect(database_path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(organisation_memberships)")}
        assert "authority_version" not in columns
        assert "authentication_valid_after" not in columns

    command.upgrade(configuration, "head")
    command.check(configuration)


def test_deal_room_migration_downgrades_and_reupgrades(tmp_path: Path, monkeypatch: object) -> None:
    database_path = tmp_path / "deal-room-migration.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")

    command.upgrade(configuration, "0058_production_crm_connectors")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {
            "deal_rooms",
            "deal_room_revisions",
            "deal_room_access_links",
            "deal_room_audit_events",
        }.isdisjoint(tables)

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {
            "deal_rooms",
            "deal_room_revisions",
            "deal_room_access_links",
            "deal_room_audit_events",
        }.issubset(tables)
        indexes = {row[1] for row in connection.execute("PRAGMA index_list(deal_room_access_links)")}
        assert "uq_deal_room_links_current" in indexes
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW

    command.downgrade(configuration, "0058_production_crm_connectors")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {
            "deal_rooms",
            "deal_room_revisions",
            "deal_room_access_links",
            "deal_room_audit_events",
        }.isdisjoint(tables)

    command.upgrade(configuration, "head")
    command.check(configuration)


def test_closed_won_handover_migration_guards_and_cycle(tmp_path: Path, monkeypatch: object) -> None:
    database_path = tmp_path / "closed-won-handover-migration.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    handover_tables = {
        "closed_won_handovers",
        "closed_won_handover_revisions",
        "closed_won_handover_sources",
        "closed_won_handover_audit_events",
    }

    command.upgrade(configuration, "0059_opportunity_deal_room")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert handover_tables.isdisjoint(tables)

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert handover_tables.issubset(tables)
        revision_indexes = {row[1] for row in connection.execute("PRAGMA index_list(closed_won_handover_revisions)")}
        assert {
            "uq_closed_won_handover_revisions_editable",
            "uq_closed_won_handover_revisions_current_approved",
        }.issubset(revision_indexes)
        source_indexes = {row[1] for row in connection.execute("PRAGMA index_list(closed_won_handover_sources)")}
        assert "uq_closed_won_handover_sources_unversioned_reference" in source_indexes
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW

    command.downgrade(configuration, "0059_opportunity_deal_room")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert handover_tables.isdisjoint(tables)

    command.upgrade(configuration, "head")
    command.check(configuration)


def test_manual_paid_credit_grant_migration_constraints_immutability_and_cycle(
    tmp_path: Path, monkeypatch: object
) -> None:
    database_path = tmp_path / "manual-paid-credit-grant-migration.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0060_closed_won_handover")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "manual_paid_credit_grants" not in tables

    command.upgrade(configuration, "head")
    organisation_id = str(uuid.uuid4())
    other_organisation_id = str(uuid.uuid4())
    lot_id = str(uuid.uuid4())
    grant_id = str(uuid.uuid4())
    with connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(manual_paid_credit_grants)")}
        assert {
            "organisation_id",
            "credit_lot_id",
            "credits_granted",
            "amount_received_minor_units",
            "currency",
            "payment_method",
            "payment_reference",
            "payment_received_at",
            "cleared_funds_confirmed",
            "operator_reference",
            "reason",
            "idempotency_key_hash",
            "request_fingerprint",
            "margin_review_status",
            "granted_at",
        }.issubset(columns)
        index_rows = list(connection.execute("PRAGMA index_list(manual_paid_credit_grants)"))
        indexes = {row[1] for row in index_rows}
        assert "ix_manual_paid_credit_grants_org_granted" in indexes
        unique_column_sets = {
            tuple(column[2] for column in connection.execute(f"PRAGMA index_info('{row[1]}')"))
            for row in index_rows
            if row[2]
        }
        assert {
            ("organisation_id", "idempotency_key_hash"),
            ("organisation_id", "payment_reference_fingerprint"),
            ("organisation_id", "credit_lot_id"),
        }.issubset(unique_column_sets)
        triggers = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
        assert {
            "manual_paid_credit_grants_immutable_update",
            "manual_paid_credit_grants_immutable_delete",
        }.issubset(triggers)
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Manual paid grant', ?), "
            "(?, 'Other manual paid grant', ?)",
            (
                organisation_id,
                f"manual-paid-{organisation_id[:8]}",
                other_organisation_id,
                f"manual-paid-other-{other_organisation_id[:8]}",
            ),
        )
        connection.execute(
            "INSERT INTO credit_lots "
            "(id, organisation_id, credit_type, source_reference, original_credits, available_credits, "
            "reserved_credits, consumed_credits, original_revenue_micros, remaining_revenue_micros, "
            "grant_actor_reference, grant_reason) "
            "VALUES (?, ?, 'purchased', 'manual-paid:migration', 50000, 50000, 0, 0, "
            "12345670000, 12345670000, 'migration-owner', 'Synthetic cleared payment grant.')",
            (lot_id, organisation_id),
        )
        connection.execute(
            "INSERT INTO manual_paid_credit_grants "
            "(id, organisation_id, credit_lot_id, status, credits_granted, amount_received_minor_units, "
            "currency, payment_method, payment_reference, payment_reference_fingerprint, "
            "payment_received_at, cleared_funds_confirmed, operator_reference, reason, "
            "idempotency_key_hash, request_fingerprint, margin_review_status) "
            "VALUES (?, ?, ?, 'completed', 50000, 1234567, 'AUD', 'BANK_TRANSFER', "
            "'INV-SYNTHETIC-MIGRATION', ?, '2030-01-01T00:00:00+00:00', 1, 'migration-owner', "
            "'Synthetic cleared payment grant.', ?, ?, 'production_execution_blocked_pending_policy')",
            (grant_id, organisation_id, lot_id, "a" * 64, "b" * 64, "c" * 64),
        )
        connection.commit()
        for statement in (
            "UPDATE manual_paid_credit_grants SET credits_granted = 50001 WHERE id = ?",
            "DELETE FROM manual_paid_credit_grants WHERE id = ?",
        ):
            with pytest.raises(IntegrityError):
                connection.execute(statement, (grant_id,))
            connection.rollback()
        invalid_rows = (
            (str(uuid.uuid4()), organisation_id, lot_id, 0, 100, "AUD", 1, "d" * 64, "e" * 64, "f" * 64),
            (str(uuid.uuid4()), organisation_id, lot_id, 1, 100, "USD", 1, "d" * 64, "e" * 64, "f" * 64),
            (str(uuid.uuid4()), organisation_id, lot_id, 1, 100, "AUD", 0, "d" * 64, "e" * 64, "f" * 64),
            (
                str(uuid.uuid4()),
                other_organisation_id,
                lot_id,
                1,
                100,
                "AUD",
                1,
                "d" * 64,
                "e" * 64,
                "f" * 64,
            ),
        )
        for row in invalid_rows:
            with pytest.raises(IntegrityError):
                connection.execute(
                    "INSERT INTO manual_paid_credit_grants "
                    "(id, organisation_id, credit_lot_id, status, credits_granted, amount_received_minor_units, "
                    "currency, payment_method, payment_reference, payment_reference_fingerprint, "
                    "payment_received_at, cleared_funds_confirmed, operator_reference, reason, "
                    "idempotency_key_hash, request_fingerprint, margin_review_status) "
                    "VALUES (?, ?, ?, 'completed', ?, ?, ?, 'BANK_TRANSFER', 'INV-INVALID', ?, "
                    "'2030-01-01T00:00:00+00:00', ?, 'migration-owner', 'Synthetic invalid grant.', "
                    "?, ?, 'production_execution_blocked_pending_policy')",
                    row,
                )
            connection.rollback()

    command.downgrade(configuration, "0060_closed_won_handover")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "manual_paid_credit_grants" not in tables
    command.upgrade(configuration, "head")
    command.check(configuration)


def test_credits_migration_schema_guards_and_cycle(tmp_path: Path, monkeypatch: object) -> None:
    database_path = tmp_path / "credits-migration.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    credit_tables = {
        "credit_pack_versions",
        "credit_action_price_versions",
        "credit_execution_controls",
        "credit_control_events",
        "organisation_credit_balances",
        "credit_organisation_policies",
        "credit_lots",
        "credit_quotes",
        "credit_operations",
        "credit_reservation_allocations",
        "credit_ledger_entries",
    }
    command.upgrade(configuration, "0053_billing_subscriptions")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert credit_tables.isdisjoint(tables)

    command.upgrade(configuration, "head")
    organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    pack_id = str(uuid.uuid4())
    lot_id = str(uuid.uuid4())
    entry_id = str(uuid.uuid4())
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert credit_tables.issubset(tables)
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW
        billing_columns = {row[1] for row in connection.execute("PRAGMA table_info(billing_operations)")}
        assert "credit_pack_version_id" in billing_columns
        price_columns = {row[1] for row in connection.execute("PRAGMA table_info(credit_action_price_versions)")}
        assert "provider_minor_units_per_major" in price_columns
        lot_columns = {row[1] for row in connection.execute("PRAGMA table_info(credit_lots)")}
        assert "trial_grant" in lot_columns
        lot_indexes = {row[1] for row in connection.execute("PRAGMA index_list(credit_lots)")}
        assert "uq_credit_lots_org_trial_grant" in lot_indexes
        triggers = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
        assert {
            "credit_pack_versions_immutable_update",
            "credit_action_price_versions_immutable_delete",
            "credit_control_events_immutable_update",
            "credit_ledger_entries_immutable_delete",
        }.issubset(triggers)
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Credit migration', ?)",
            (organisation_id, f"credit-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Credit user')",
            (user_id, f"user-{user_id}", "credit-migration@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO credit_pack_versions "
            "(id, pack_code, display_name, version, credit_quantity, price_minor_units, currency, "
            "environment, status, pricing_note, effective_from, created_by_actor) "
            "VALUES (?, 'TEST_PACK', 'Test pack', 1, 10, 1000, 'AUD', 'test', 'test_active', "
            "'TEST ONLY / NOT CUSTOMER PRICING', '2030-01-01', 'migration-test')",
            (pack_id,),
        )
        connection.execute(
            "INSERT INTO organisation_credit_balances "
            "(organisation_id, purchased_available, promotional_available, purchased_reserved, "
            "promotional_reserved, lock_version) VALUES (?, 10, 0, 0, 0, 1)",
            (organisation_id,),
        )
        connection.execute(
            "INSERT INTO credit_lots "
            "(id, organisation_id, credit_type, source_reference, original_credits, available_credits, "
            "reserved_credits, consumed_credits, original_revenue_micros, remaining_revenue_micros, "
            "pack_version_id, grant_actor_reference, grant_reason) "
            "VALUES (?, ?, 'purchased', 'migration-source', 10, 10, 0, 0, 10000000, 10000000, ?, "
            "'migration-test', 'Verified synthetic migration purchase.')",
            (lot_id, organisation_id, pack_id),
        )
        connection.execute(
            "INSERT INTO credit_ledger_entries "
            "(id, organisation_id, event_type, credit_type, purchased_available_delta, "
            "promotional_available_delta, reserved_delta, lot_id, idempotency_key, request_fingerprint, "
            "actor_reference, reason, customer_revenue_micros, provider_cost_micros) "
            "VALUES (?, ?, 'purchase', 'purchased', 10, 0, 0, ?, 'migration-purchase', ?, "
            "'migration-test', 'Verified synthetic migration purchase.', 10000000, 0)",
            (entry_id, organisation_id, lot_id, "a" * 64),
        )
        connection.commit()
        with pytest.raises(IntegrityError):
            connection.execute(
                "UPDATE credit_ledger_entries SET purchased_available_delta = 9 WHERE id = ?",
                (entry_id,),
            )
        connection.rollback()
        with pytest.raises(IntegrityError):
            connection.execute(
                "UPDATE organisation_credit_balances SET purchased_available = -1 WHERE organisation_id = ?",
                (organisation_id,),
            )
        connection.rollback()

    command.downgrade(configuration, "0053_billing_subscriptions")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert credit_tables.isdisjoint(tables)
        assert "credit_pack_version_id" not in {
            row[1] for row in connection.execute("PRAGMA table_info(billing_operations)")
        }
    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_live_stripe_billing_migration_backfills_and_is_mode_isolated(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "live-stripe-billing-migration.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0061_manual_paid_credit_grant")
    organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    operation_id = str(uuid.uuid4())
    with connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Billing migration', ?)",
            (organisation_id, f"billing-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Billing admin')",
            (user_id, f"user-{user_id}", f"{user_id[:8]}@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO billing_operations "
            "(id, organisation_id, requested_by_user_id, operation_type, idempotency_key, "
            "request_fingerprint, status) VALUES (?, ?, ?, 'portal', 'existing-test-operation', ?, 'succeeded')",
            (operation_id, organisation_id, user_id, "a" * 64),
        )
        connection.commit()

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        operation = connection.execute(
            "SELECT provider_mode FROM billing_operations WHERE id = ?", (operation_id,)
        ).fetchone()
        assert operation == ("test",)
        subscription_columns = {row[1] for row in connection.execute("PRAGMA table_info(billing_subscriptions)")}
        assert {"payment_status", "paid_period_start", "paid_through"}.issubset(subscription_columns)
        subscription_indexes = {row[1]: row for row in connection.execute("PRAGMA index_list(billing_subscriptions)")}
        assert subscription_indexes["uq_billing_subscriptions_account_current"][2] == 1
        current_subscription_index = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'uq_billing_subscriptions_account_current'"
        ).fetchone()
        assert current_subscription_index is not None and "status != 'cancelled'" in current_subscription_index[0]
        operation_indexes = {row[1]: row for row in connection.execute("PRAGMA index_list(billing_operations)")}
        assert operation_indexes["uq_billing_operations_org_unresolved_checkout"][2] == 1
        triggers = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
        assert {
            "billing_provider_event_receipts_immutable_update",
            "billing_provider_event_receipts_immutable_delete",
        }.issubset(triggers)
        connection.execute(
            "INSERT INTO billing_accounts "
            "(id, organisation_id, provider, provider_mode, provider_customer_id, status) "
            "VALUES (?, ?, 'stripe', 'live', 'cus_live_synthetic', 'active')",
            (str(uuid.uuid4()), organisation_id),
        )
        connection.execute(
            "INSERT INTO billing_operations "
            "(id, organisation_id, requested_by_user_id, provider_mode, operation_type, idempotency_key, "
            "request_fingerprint, status) VALUES (?, ?, ?, 'live', 'portal', 'existing-test-operation', ?, "
            "'succeeded')",
            (str(uuid.uuid4()), organisation_id, user_id, "b" * 64),
        )
        with pytest.raises(IntegrityError, match="ck_billing_accounts_provider_mode"):
            connection.execute(
                "INSERT INTO billing_accounts "
                "(id, organisation_id, provider, provider_mode, provider_customer_id, status) "
                "VALUES (?, ?, 'deterministic', 'live', 'cus_invalid_crossed_mode', 'active')",
                (str(uuid.uuid4()), organisation_id),
            )
        connection.commit()
    command.check(configuration)


def test_live_stripe_billing_migration_downgrades_only_without_live_authority(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "live-stripe-billing-cycle.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "head")
    command.downgrade(configuration, "0061_manual_paid_credit_grant")
    with connect(database_path) as connection:
        assert "provider_mode" not in {row[1] for row in connection.execute("PRAGMA table_info(billing_operations)")}
        assert "payment_status" not in {
            row[1] for row in connection.execute("PRAGMA table_info(billing_subscriptions)")
        }
    command.upgrade(configuration, "head")
    command.check(configuration)


def test_personalized_outreach_migration_schema_guards_and_cycle(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "personalized-outreach-migration.db"
    monkeypatch.setenv(  # type: ignore[attr-defined]
        "DATABASE_URL",
        f"sqlite+aiosqlite:///{database_path}",
    )
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0037_territory_icp")
    with connect(database_path) as connection:
        assert "outreach_messages" not in {
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }

    command.upgrade(configuration, "head")
    organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    action_id = str(uuid.uuid4())
    outreach_id = str(uuid.uuid4())
    version_id = str(uuid.uuid4())
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {
            "outreach_policies",
            "outreach_messages",
            "outreach_versions",
            "outreach_personalization_sources",
            "contact_suppressions",
        }.issubset(tables)
        triggers = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
        assert {
            "outreach_versions_immutable_update",
            "outreach_personalization_sources_immutable_update",
        }.issubset(triggers)
        action_columns = {row[1]: row[3] for row in connection.execute("PRAGMA table_info(action_proposals)")}
        assert action_columns["opportunity_id"] == 0
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Outreach migration', ?)",
            (organisation_id, f"outreach-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Migration user')",
            (user_id, f"user-{user_id}", "outreach-migration@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO organisation_module_entitlements "
            "(organisation_id, module_key, enabled, access_level, source, configured_by_user_id) "
            "VALUES (?, 'engage', 1, 'write', 'manual_private_beta', ?)",
            (organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO action_proposals "
            "(id, organisation_id, opportunity_id, action_type, status, priority, audience, risk_class, "
            "current_version, source_fingerprint, semantic_key, created_by_user_id) "
            "VALUES (?, ?, NULL, 'personalized_outreach', 'proposed', 'normal', 'customer_facing', "
            "'external_customer_facing', 1, ?, ?, ?)",
            (action_id, organisation_id, "a" * 64, "b" * 64, user_id),
        )
        connection.execute(
            "INSERT INTO outreach_messages "
            "(id, organisation_id, sender_user_id, action_id, purpose, state, current_version) "
            "VALUES (?, ?, ?, ?, 'introduction', 'draft', 1)",
            (outreach_id, organisation_id, user_id, action_id),
        )
        connection.execute(
            "INSERT INTO outreach_versions "
            "(id, organisation_id, outreach_id, version, subject, body, sender_name, sender_email, "
            "recipient_name, recipient_email, recipient_trust, offering_name, value_proposition, approved_cta, "
            "personalization_plan_json, composer_version, creation_type, content_fingerprint, created_by_user_id) "
            "VALUES (?, ?, ?, 1, 'Subject', 'Body', 'Sender', 'sender@example.test', 'Recipient', "
            "'recipient@example.test', 'verified', 'Offering', 'Value proposition', 'Talk next week?', '{}', "
            "'outreach_deterministic_v1', 'generated', ?, ?)",
            (version_id, organisation_id, outreach_id, "c" * 64, user_id),
        )
        connection.commit()
        with pytest.raises(IntegrityError):
            connection.execute("UPDATE outreach_versions SET subject = 'Changed' WHERE id = ?", (version_id,))

    command.downgrade(configuration, "0037_territory_icp")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert (
            not {
                "outreach_policies",
                "outreach_messages",
                "outreach_versions",
                "outreach_personalization_sources",
                "contact_suppressions",
            }
            & tables
        )
        action_columns = {row[1]: row[3] for row in connection.execute("PRAGMA table_info(action_proposals)")}
        assert action_columns["opportunity_id"] == 1

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_billing_migration_is_tenant_scoped_retained_and_reversible(tmp_path: Path, monkeypatch: object) -> None:
    database_path = tmp_path / "billing-migration.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0052_commercial_plans_trial")
    organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    account_id = str(uuid.uuid4())
    operation_id = str(uuid.uuid4())
    receipt_id = str(uuid.uuid4())
    with connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Billing migration', ?)",
            (organisation_id, f"billing-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Owner')",
            (user_id, f"user-{user_id}", f"{user_id[:8]}@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        connection.commit()

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {
            "billing_accounts",
            "billing_subscriptions",
            "billing_invoice_projections",
            "billing_operations",
            "billing_provider_event_receipts",
        }.issubset(tables)
        connection.execute(
            "INSERT INTO billing_accounts "
            "(id, organisation_id, provider, provider_mode, provider_customer_id, status) "
            "VALUES (?, ?, 'deterministic', 'test', 'cus_test_migration', 'active')",
            (account_id, organisation_id),
        )
        connection.execute(
            "INSERT INTO billing_operations "
            "(id, organisation_id, requested_by_user_id, operation_type, idempotency_key, request_fingerprint, status) "
            "VALUES (?, ?, ?, 'portal', 'migration-idempotency-0001', ?, 'succeeded')",
            (operation_id, organisation_id, user_id, "0" * 64),
        )
        connection.execute(
            "INSERT INTO billing_provider_event_receipts "
            "(id, organisation_id, provider, provider_mode, provider_event_id, event_type, "
            "provider_created_at, result) VALUES (?, ?, 'deterministic', 'test', 'evt_migration_001', "
            "'customer.subscription.updated', ?, 'processed')",
            (receipt_id, organisation_id, "2032-01-01T00:00:00+00:00"),
        )
        connection.commit()
        with pytest.raises(IntegrityError):
            connection.execute(
                "UPDATE billing_provider_event_receipts SET result = 'ignored_stale' WHERE id = ?",
                (receipt_id,),
            )
        connection.rollback()
        with pytest.raises(IntegrityError):
            connection.execute("DELETE FROM organisations WHERE id = ?", (organisation_id,))
        connection.rollback()

    command.downgrade(configuration, "0052_commercial_plans_trial")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert not {name for name in tables if name.startswith("billing_")}
        source_constraint = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'organisation_commercial_states'"
        ).fetchone()
        assert source_constraint is not None and "billing_provider" not in source_constraint[0]

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_native_crm_migration_downgrades_and_reupgrades(tmp_path: Path, monkeypatch: object) -> None:
    database_path = tmp_path / "native-crm-migration.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    crm_tables = {
        "organisation_crm_settings",
        "crm_custom_field_definitions",
        "crm_custom_field_values",
        "crm_record_changes",
    }

    command.upgrade(configuration, "0042_roi_business_case")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert crm_tables.isdisjoint(tables)

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert crm_tables.issubset(tables)
        company_columns = {row[1] for row in connection.execute("PRAGMA table_info(companies)")}
        contact_columns = {row[1] for row in connection.execute("PRAGMA table_info(contacts)")}
        opportunity_columns = {row[1] for row in connection.execute("PRAGMA table_info(opportunities)")}
        assert {"location", "archived_at"}.issubset(company_columns)
        assert {"status", "archived_at"}.issubset(contact_columns)
        assert "archived_at" in opportunity_columns
        indexes = {row[1] for row in connection.execute("PRAGMA index_list(companies)")}
        assert "uq_companies_org_normalized_domain" in indexes

    command.downgrade(configuration, "0042_roi_business_case")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert crm_tables.isdisjoint(tables)
        assert "archived_at" not in {row[1] for row in connection.execute("PRAGMA table_info(companies)")}

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_native_crm_migration_fails_safely_on_existing_strong_duplicates(tmp_path: Path, monkeypatch: object) -> None:
    database_path = tmp_path / "native-crm-duplicate-preflight.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0042_roi_business_case")
    organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    with connect(database_path) as connection:
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Duplicate migration', ?)",
            (organisation_id, f"duplicate-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Migration user')",
            (user_id, f"user-{user_id}", "duplicate-migration@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        for company_id, name in ((str(uuid.uuid4()), "First"), (str(uuid.uuid4()), "Second")):
            connection.execute(
                "INSERT INTO companies "
                "(id, organisation_id, owner_user_id, name, normalized_domain, status) "
                "VALUES (?, ?, ?, ?, 'duplicate.example', 'prospect')",
                (company_id, organisation_id, user_id, name),
            )
        connection.commit()

    with pytest.raises(RuntimeError, match="resolve duplicate company domains"):
        command.upgrade(configuration, "head")


def test_campaign_sequence_migration_schema_immutability_and_cycle(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "campaign-sequence-migration.db"
    monkeypatch.setenv(  # type: ignore[attr-defined]
        "DATABASE_URL",
        f"sqlite+aiosqlite:///{database_path}",
    )
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0038_personalized_outreach")
    with connect(database_path) as connection:
        assert "engage_campaigns" not in {
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }

    command.upgrade(configuration, "head")
    organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    company_id = str(uuid.uuid4())
    contact_id = str(uuid.uuid4())
    campaign_id = str(uuid.uuid4())
    version_id = str(uuid.uuid4())
    sequence_id = str(uuid.uuid4())
    audience_id = str(uuid.uuid4())
    with connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {
            "engage_campaigns",
            "engage_campaign_versions",
            "engage_sequence_steps",
            "engage_campaign_audience",
            "engage_campaign_enrollments",
            "engage_enrollment_steps",
        }.issubset(tables)
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Campaign migration', ?)",
            (organisation_id, f"campaign-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Migration user')",
            (user_id, f"user-{user_id}", "campaign-migration@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO companies (id, organisation_id, owner_user_id, name, status) "
            "VALUES (?, ?, ?, 'Campaign company', 'prospect')",
            (company_id, organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO contacts (id, organisation_id, company_id, first_name, last_name, email, owner_user_id) "
            "VALUES (?, ?, ?, 'Casey', 'Contact', 'casey@example.test', ?)",
            (contact_id, organisation_id, company_id, user_id),
        )
        connection.execute(
            "INSERT INTO engage_campaigns (id, organisation_id, owner_user_id, state) VALUES (?, ?, ?, 'ready')",
            (campaign_id, organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO engage_campaign_versions "
            "(id, organisation_id, campaign_id, version, status, name, purpose, approval_mode, "
            "sender_user_id, sender_timezone, created_by_user_id) "
            "VALUES (?, ?, ?, 1, 'draft', 'Campaign', 'Relevant introduction', 'review_each_send', "
            "?, 'Australia/Sydney', ?)",
            (version_id, organisation_id, campaign_id, user_id, user_id),
        )
        connection.execute(
            "INSERT INTO engage_sequence_steps "
            "(id, organisation_id, campaign_version_id, step_order, delay_days, objective, content_strategy) "
            "VALUES (?, ?, ?, 1, 0, 'introduction', 'source_backed_value')",
            (sequence_id, organisation_id, version_id),
        )
        connection.execute(
            "INSERT INTO engage_campaign_audience "
            "(id, organisation_id, campaign_version_id, contact_id, company_id, recipient_name, "
            "recipient_email, recipient_trust, eligible, eligibility_code, eligibility_reason) "
            "VALUES (?, ?, ?, ?, ?, 'Casey Contact', 'casey@example.test', 'verified', 1, "
            "'eligible', 'Eligible business Person')",
            (audience_id, organisation_id, version_id, contact_id, company_id),
        )
        connection.execute(
            "UPDATE engage_campaign_versions SET status = 'published' WHERE id = ?",
            (version_id,),
        )
        connection.commit()
        with pytest.raises(IntegrityError):
            connection.execute("UPDATE engage_sequence_steps SET delay_days = 1 WHERE id = ?", (sequence_id,))
        with pytest.raises(IntegrityError):
            connection.execute("UPDATE engage_campaign_versions SET name = 'Changed' WHERE id = ?", (version_id,))
        connection.rollback()
        connection.execute("UPDATE engage_campaign_audience SET contact_id = NULL WHERE id = ?", (audience_id,))
        connection.commit()
        connection.execute("DELETE FROM engage_campaigns WHERE id = ?", (campaign_id,))
        connection.commit()
        assert connection.execute("SELECT count(*) FROM engage_campaign_versions").fetchone() == (0,)

    command.downgrade(configuration, "0038_personalized_outreach")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert not {"engage_campaigns", "engage_campaign_versions", "engage_enrollment_steps"} & tables
        policy_columns = {row[1] for row in connection.execute("PRAGMA table_info(outreach_policies)")}
        assert not {"version", "campaign_auto_send_allowed"} & policy_columns

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_event_intelligence_migration_schema_and_cycle(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "event-intelligence-migration.db"
    monkeypatch.setenv(  # type: ignore[attr-defined]
        "DATABASE_URL",
        f"sqlite+aiosqlite:///{database_path}",
    )
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0039_campaign_sequences")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "sales_events" not in tables
        assert "event_id" not in {row[1] for row in connection.execute("PRAGMA table_info(interactions)")}

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {
            "sales_events",
            "event_attendee_imports",
            "event_attendees",
            "event_attendee_user_states",
            "event_encounters",
            "event_campaign_links",
        }.issubset(tables)
        interaction_columns = {row[1] for row in connection.execute("PRAGMA table_info(interactions)")}
        assert "event_id" in interaction_columns
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW

    command.downgrade(configuration, "0039_campaign_sequences")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert (
            not {
                "sales_events",
                "event_attendee_imports",
                "event_attendees",
                "event_attendee_user_states",
                "event_encounters",
                "event_campaign_links",
            }
            & tables
        )
        assert "event_id" not in {row[1] for row in connection.execute("PRAGMA table_info(interactions)")}

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_prospect_research_migration_schema_backfill_and_cycle(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "prospect-research-migration.db"
    monkeypatch.setenv(  # type: ignore[attr-defined]
        "DATABASE_URL",
        f"sqlite+aiosqlite:///{database_path}",
    )
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0034_crm_sync")
    organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    company_id = str(uuid.uuid4())
    with connect(database_path) as connection:
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, ?, ?)",
            (organisation_id, "Prospect migration", f"prospect-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, ?)",
            (user_id, f"user-{user_id}", "migration@example.test", "Migration user"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, ?)",
            (organisation_id, user_id, "admin"),
        )
        connection.execute(
            "INSERT INTO companies (id, organisation_id, name, website, status, owner_user_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                company_id,
                organisation_id,
                "Example Company",
                "https://www.Example.COM/about",
                "prospect",
                user_id,
            ),
        )
        connection.commit()

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {
            "organisation_module_entitlements",
            "prospect_usage_counters",
            "prospect_research_targets",
            "prospect_research_runs",
            "prospect_research_sources",
            "prospect_research_observations",
            "prospect_research_observation_sources",
            "prospect_people",
            "prospect_buying_role_hypotheses",
            "prospect_buying_role_sources",
            "prospect_contact_points",
            "contact_field_sources",
            "prospect_target_markets",
            "prospect_target_market_versions",
            "prospect_discovery_runs",
            "prospect_discovery_candidates",
            "prospect_candidate_reasons",
            "prospect_target_feedback",
        }.issubset(tables)
        company_columns = {row[1] for row in connection.execute("PRAGMA table_info(companies)")}
        company_indexes = {row[1] for row in connection.execute("PRAGMA index_list(companies)")}
        assert "normalized_domain" in company_columns
        assert "ix_companies_organisation_domain" in company_indexes
        assert connection.execute(
            "SELECT normalized_domain FROM companies WHERE id = ?",
            (company_id,),
        ).fetchone() == ("example.com",)
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW

        run_columns = {row[1] for row in connection.execute("PRAGMA table_info(prospect_research_runs)")}
        usage_columns = {row[1] for row in connection.execute("PRAGMA table_info(prospect_usage_counters)")}
        contact_columns = {row[1]: row[3] for row in connection.execute("PRAGMA table_info(contacts)").fetchall()}
        assert "person_id" in run_columns
        assert "people_discovery_count" in usage_columns
        assert "discovery_run_count" in usage_columns
        assert contact_columns["email"] == 0

    command.downgrade(configuration, "0035_prospect_research")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "prospect_research_targets" in tables
        assert (
            not {
                "prospect_people",
                "prospect_buying_role_hypotheses",
                "prospect_buying_role_sources",
                "prospect_contact_points",
                "contact_field_sources",
                "prospect_target_markets",
                "prospect_target_market_versions",
                "prospect_discovery_runs",
                "prospect_discovery_candidates",
                "prospect_candidate_reasons",
                "prospect_target_feedback",
            }
            & tables
        )
        assert "person_id" not in {row[1] for row in connection.execute("PRAGMA table_info(prospect_research_runs)")}
        assert {row[1]: row[3] for row in connection.execute("PRAGMA table_info(contacts)")}["email"] == 1

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW

    command.downgrade(configuration, "0034_crm_sync")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert not {name for name in tables if name.startswith("prospect_")}
        assert "organisation_module_entitlements" not in tables
        assert "normalized_domain" not in {row[1] for row in connection.execute("PRAGMA table_info(companies)")}

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_integration_execution_migration_indexes_guards_and_cycle(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "integration-execution-migration.db"
    monkeypatch.setenv(  # type: ignore[attr-defined]
        "DATABASE_URL",
        f"sqlite+aiosqlite:///{database_path}",
    )
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0031_action_layer")
    with connect(database_path) as connection:
        tables = {
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert "integration_connections" not in tables

    command.upgrade(configuration, "0033_sales_methodology")
    with connect(database_path) as connection:
        tables = {
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert {
            "integration_connections",
            "execution_previews",
            "action_executions",
            "action_execution_attempts",
            "integration_audit_events",
            "mock_connector_objects",
            "methodology_definitions",
            "methodology_definition_versions",
            "organisation_methodology_settings",
            "methodology_projections",
            "methodology_reviews",
        }.issubset(tables)
        methodology_triggers = {
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall()
        }
        assert {
            "methodology_definition_versions_immutable",
            "methodology_projections_immutable",
            "methodology_reviews_immutable",
        }.issubset(methodology_triggers)
        execution_indexes = {row[1] for row in connection.execute("PRAGMA index_list(action_executions)").fetchall()}
        assert {
            "ix_action_executions_org_status_next",
            "ix_action_executions_org_action",
            "ix_action_executions_org_connection_status",
        }.issubset(execution_indexes)
        preview_indexes = {row[1] for row in connection.execute("PRAGMA index_list(execution_previews)").fetchall()}
        assert "ix_execution_previews_org_connection" in preview_indexes
        triggers = {
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall()
        }
        assert {
            "action_executions_intent_immutable",
            "action_execution_attempts_immutable",
            "integration_audit_events_immutable",
        }.issubset(triggers)

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        tables = {
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert {
            "oauth_connection_states",
            "encrypted_connector_credentials",
            "crm_entity_mappings",
            "crm_field_mappings",
            "crm_stage_mappings",
        }.issubset(tables)
        connection_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(integration_connections)").fetchall()
        }
        assert {"external_account_id", "external_account_name", "granted_scopes_json"}.issubset(connection_columns)
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW

    command.downgrade(configuration, "0033_sales_methodology")
    with connect(database_path) as connection:
        tables = {
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert (
            not {
                "oauth_connection_states",
                "encrypted_connector_credentials",
                "crm_entity_mappings",
                "crm_field_mappings",
                "crm_stage_mappings",
            }
            & tables
        )
        connection_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(integration_connections)").fetchall()
        }
        assert not {"external_account_id", "external_account_name", "granted_scopes_json"} & connection_columns

    command.upgrade(configuration, "head")

    command.downgrade(configuration, "0031_action_layer")
    with connect(database_path) as connection:
        tables = {
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert "integration_connections" not in tables
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("0031_action_layer",)

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_migrations_upgrade_downgrade_and_reupgrade_ai_worker_queue(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "migration.db"
    database_url = f"sqlite+aiosqlite:///{database_path}"
    monkeypatch.setenv("DATABASE_URL", database_url)  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")

    command.upgrade(configuration, "head")

    with connect(database_path) as connection:
        tables = {
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert {
            "companies",
            "contacts",
            "opportunities",
            "tasks",
            "meetings",
            "meeting_participants",
            "transcripts",
            "meeting_audit_events",
            "ai_jobs",
            "ai_artifacts",
            "revenue_brain_snapshots",
            "revenue_brain_insights",
            "opportunity_audit_events",
            "organisation_beta_settings",
            "data_notice_acknowledgements",
            "onboarding_progress",
            "ai_usage_counters",
            "beta_feedback",
            "beta_data_requests",
            "beta_system_events",
            "interactions",
            "capture_sessions",
            "evidence",
            "interaction_audit_events",
            "pre_interaction_briefs",
            "debrief_sessions",
            "debrief_turns",
            "evidence_fragments",
            "candidate_evidence",
            "interaction_intelligence_snapshots",
            "revenue_brain_interaction_snapshots",
            "visual_assets",
            "visual_candidate_evidence",
            "recording_usage_counters",
            "recording_sessions",
            "recording_consents",
            "recording_chunks",
            "transcript_versions",
            "transcript_segments",
            "interaction_markers",
            "online_meeting_metadata",
            "online_meeting_transcript_imports",
            "document_sources",
            "document_fragments",
            "email_sources",
            "source_candidate_evidence",
            "revenue_brain_source_snapshots",
            "live_interaction_sessions",
            "live_processing_windows",
            "provisional_signals",
            "live_brief_progress",
            "action_proposals",
            "action_proposal_versions",
            "action_audit_events",
            "integration_connections",
            "execution_previews",
            "action_executions",
            "action_execution_attempts",
            "integration_audit_events",
            "mock_connector_objects",
            "methodology_definitions",
            "methodology_definition_versions",
            "organisation_methodology_settings",
            "methodology_projections",
            "methodology_reviews",
        }.issubset(tables)
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW
        opportunity_columns = {
            row[1]: row[3] for row in connection.execute("PRAGMA table_info(opportunities)").fetchall()
        }
        assert opportunity_columns["status"] == 1
        assert opportunity_columns["estimated_value"] == 0
        assert opportunity_columns["currency"] == 0
        assert "probability" not in opportunity_columns
        task_columns = {row[1]: row[3] for row in connection.execute("PRAGMA table_info(tasks)").fetchall()}
        assert task_columns["organisation_id"] == 1
        assert task_columns["title"] == 1
        assert task_columns["created_by_user_id"] == 1
        meeting_columns = {row[1]: row[3] for row in connection.execute("PRAGMA table_info(meetings)").fetchall()}
        assert meeting_columns["organisation_id"] == 1
        assert meeting_columns["meeting_date"] == 1
        assert meeting_columns["created_by"] == 1
        assert meeting_columns["updated_by"] == 1
        assert meeting_columns["deleted_at"] == 0
        assert meeting_columns["opportunity_id"] == 0
        assert meeting_columns["interaction_id"] == 1
        interaction_columns = {
            row[1]: row[3] for row in connection.execute("PRAGMA table_info(interactions)").fetchall()
        }
        assert interaction_columns["organisation_id"] == 1
        assert interaction_columns["interaction_type"] == 1
        assert interaction_columns["lifecycle_status"] == 1
        assert interaction_columns["created_by_user_id"] == 1
        assert interaction_columns["contact_id"] == 0
        assert interaction_columns["call_direction"] == 0
        assert interaction_columns["call_outcome"] == 0
        marker_columns = {
            row[1]: row[3] for row in connection.execute("PRAGMA table_info(interaction_markers)").fetchall()
        }
        assert marker_columns["organisation_id"] == 1
        assert marker_columns["interaction_id"] == 1
        assert marker_columns["marker_type"] == 1
        assert marker_columns["recording_offset_ms"] == 0
        brief_columns = {
            row[1]: row[3] for row in connection.execute("PRAGMA table_info(pre_interaction_briefs)").fetchall()
        }
        assert brief_columns["organisation_id"] == 1
        assert brief_columns["interaction_id"] == 1
        assert brief_columns["source_context_fingerprint"] == 1
        assert brief_columns["content_json"] == 1
        assert brief_columns["source_references_json"] == 1
        assert brief_columns["reviewed_at"] == 0
        evidence_columns = {row[1]: row[3] for row in connection.execute("PRAGMA table_info(evidence)").fetchall()}
        assert evidence_columns["organisation_id"] == 1
        assert evidence_columns["origin_class"] == 1
        assert evidence_columns["support_class"] == 1
        assert evidence_columns["validation_state"] == 1
        assert not {"raw_text", "content", "body", "blob"} & set(evidence_columns)
        debrief_columns = {
            row[1]: row[3] for row in connection.execute("PRAGMA table_info(debrief_sessions)").fetchall()
        }
        assert debrief_columns["organisation_id"] == 1
        assert debrief_columns["interaction_id"] == 1
        assert debrief_columns["safety_confirmed_at"] == 1
        assert debrief_columns["voice_processing_acknowledged_at"] == 0
        turn_columns = {row[1]: row[3] for row in connection.execute("PRAGMA table_info(debrief_turns)").fetchall()}
        assert turn_columns["answer_text"] == 1
        assert not {"audio", "audio_bytes", "audio_blob", "recording"} & set(turn_columns)
        candidate_columns = {
            row[1]: row[3] for row in connection.execute("PRAGMA table_info(candidate_evidence)").fetchall()
        }
        assert candidate_columns["origin_class"] == 1
        assert candidate_columns["support_class"] == 1
        assert candidate_columns["validation_state"] == 1
        assert candidate_columns["conflict_state"] == 1
        visual_columns = {row[1]: row[3] for row in connection.execute("PRAGMA table_info(visual_assets)").fetchall()}
        assert visual_columns["organisation_id"] == 1
        assert visual_columns["interaction_id"] == 1
        assert visual_columns["source_ownership"] == 1
        assert visual_columns["storage_key"] == 1
        assert visual_columns["processing_status"] == 1
        assert not {"image", "image_bytes", "blob", "content"} & set(visual_columns)
        visual_candidate_columns = {
            row[1]: row[3] for row in connection.execute("PRAGMA table_info(visual_candidate_evidence)").fetchall()
        }
        assert visual_candidate_columns["source_visual_id"] == 1
        assert visual_candidate_columns["source_ownership"] == 1
        assert visual_candidate_columns["origin_class"] == 1
        recording_columns = {
            row[1]: row[3] for row in connection.execute("PRAGMA table_info(recording_sessions)").fetchall()
        }
        assert recording_columns["organisation_id"] == 1
        assert recording_columns["interaction_id"] == 1
        assert recording_columns["transcript_version_id"] == 0
        assert recording_columns["recording_source"] == 0
        assert not {"audio", "audio_bytes", "audio_blob", "transcript_text"} & set(recording_columns)
        chunk_columns = {row[1]: row[3] for row in connection.execute("PRAGMA table_info(recording_chunks)").fetchall()}
        assert chunk_columns["storage_key"] == 1
        assert not {"audio", "audio_bytes", "audio_blob", "content"} & set(chunk_columns)
        segment_columns = {
            row[1]: row[3] for row in connection.execute("PRAGMA table_info(transcript_segments)").fetchall()
        }
        assert segment_columns["speaker_role"] == 0
        live_session_columns = {
            row[1]: row[3] for row in connection.execute("PRAGMA table_info(live_interaction_sessions)").fetchall()
        }
        assert live_session_columns["organisation_id"] == 1
        assert live_session_columns["provider_name"] == 1
        assert live_session_columns["provider_uses_external_processing"] == 1
        assert live_session_columns["external_processing_acknowledged_at"] == 0
        assert live_session_columns["last_processed_sequence"] == 1
        assert live_session_columns["retention_expires_at"] == 1
        live_signal_columns = {
            row[1]: row[3] for row in connection.execute("PRAGMA table_info(provisional_signals)").fetchall()
        }
        assert live_signal_columns["is_provisional"] == 1
        assert live_signal_columns["resolution_status"] == 1
        assert not {"provider_name", "provider_request_id", "prompt", "raw_transcript"} & set(live_signal_columns)
        assert visual_candidate_columns["support_classification"] == 1
        participant_columns = {
            row[1]: row[3] for row in connection.execute("PRAGMA table_info(meeting_participants)").fetchall()
        }
        assert participant_columns["organisation_id"] == 1
        transcript_columns = {row[1]: row[3] for row in connection.execute("PRAGMA table_info(transcripts)").fetchall()}
        assert transcript_columns["organisation_id"] == 1
        assert transcript_columns["version"] == 1
        job_columns = {row[1]: row[3] for row in connection.execute("PRAGMA table_info(ai_jobs)").fetchall()}
        assert job_columns["organisation_id"] == 1
        assert job_columns["meeting_id"] == 1
        assert job_columns["transcript_id"] == 1
        assert job_columns["transcript_version"] == 1
        assert job_columns["requested_by_user_id"] == 1
        assert job_columns["worker_id"] == 0
        assert job_columns["heartbeat_at"] == 0
        assert job_columns["composition_tone"] == 0
        assert job_columns["automatic_draft_generation_id"] == 0
        artifact_columns = {row[1]: row[3] for row in connection.execute("PRAGMA table_info(ai_artifacts)").fetchall()}
        assert artifact_columns["organisation_id"] == 1
        assert artifact_columns["job_id"] == 1
        assert artifact_columns["artifact_version"] == 1
        assert artifact_columns["content_json"] == 1
        snapshot_columns = {
            row[1]: row[3] for row in connection.execute("PRAGMA table_info(revenue_brain_snapshots)").fetchall()
        }
        assert snapshot_columns == {
            "id": 1,
            "organisation_id": 1,
            "company_id": 1,
            "opportunity_id": 0,
            "meeting_id": 1,
            "transcript_version_id": 1,
            "created_at": 1,
            "summary_reference": 1,
            "buying_signals_reference": 1,
            "objections_reference": 1,
            "stakeholders_reference": 1,
            "decisions_reference": 1,
            "actions_reference": 1,
            "risks_reference": 1,
            "questions_reference": 1,
            "next_best_action_reference": 1,
            "version": 1,
        }
        insight_columns = {
            row[1]: row[3] for row in connection.execute("PRAGMA table_info(revenue_brain_insights)").fetchall()
        }
        assert insight_columns == {
            "id": 1,
            "organisation_id": 1,
            "company_id": 1,
            "opportunity_id": 0,
            "scope": 1,
            "scope_target_id": 1,
            "from_snapshot_id": 1,
            "to_snapshot_id": 1,
            "reasoning_version": 1,
            "status": 1,
            "content_json": 1,
            "created_at": 1,
        }
        membership_columns = {
            row[1]: row[3] for row in connection.execute("PRAGMA table_info(organisation_memberships)").fetchall()
        }
        assert membership_columns["status"] == 1
        assert membership_columns["updated_at"] == 1
        user_columns = {row[1]: row[3] for row in connection.execute("PRAGMA table_info(users)").fetchall()}
        assert user_columns["status"] == 1
        organisation_columns = {
            row[1]: row[3] for row in connection.execute("PRAGMA table_info(organisations)").fetchall()
        }
        assert organisation_columns["external_auth_id"] == 0
        audit_columns = {
            row[1]: (row[2], row[3]) for row in connection.execute("PRAGMA table_info(meeting_audit_events)").fetchall()
        }
        assert audit_columns["action"] == ("VARCHAR(40)", 1)
        assert audit_columns["metadata_json"][1] == 1
        job_indexes = {row[1] for row in connection.execute("PRAGMA index_list(ai_jobs)").fetchall()}
        assert {
            "ix_ai_jobs_organisation_meeting",
            "ix_ai_jobs_organisation_status",
            "ix_ai_jobs_status_next_attempt",
            "ix_ai_jobs_status_lease_expires",
            "ix_ai_jobs_transcript_version",
            "ix_ai_jobs_organisation_created",
            "ix_ai_jobs_organisation_automatic_draft_generation",
        }.issubset(job_indexes)
        artifact_indexes = {row[1] for row in connection.execute("PRAGMA index_list(ai_artifacts)").fetchall()}
        assert {
            "ix_ai_artifacts_organisation_meeting",
            "ix_ai_artifacts_organisation_meeting_type",
            "ix_ai_artifacts_transcript_version",
            "ix_ai_artifacts_job",
            "ix_ai_artifacts_latest_version",
        }.issubset(artifact_indexes)
        online_import_index = "ix_online_meeting_transcript_imports_org_interaction_at"
        online_import_indexes = {
            row[1] for row in connection.execute("PRAGMA index_list(online_meeting_transcript_imports)").fetchall()
        }
        assert online_import_index in online_import_indexes
        online_import_index_columns = [
            row[2] for row in connection.execute(f"PRAGMA index_info('{online_import_index}')").fetchall()
        ]
        assert online_import_index_columns == ["organisation_id", "interaction_id", "imported_at"]
        triggers = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'ai_artifacts'"
            ).fetchall()
        }
        assert triggers == {
            "ai_artifacts_prevent_overwrite",
            "ai_artifacts_prevent_resupersession",
        }
        job_triggers = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'ai_jobs'"
            ).fetchall()
        }
        assert job_triggers == {
            "ai_jobs_validate_transcript_trace",
            "ai_jobs_prevent_trace_change",
            "ai_jobs_automatic_draft_origin_immutable",
        }
        snapshot_indexes = {
            row[1] for row in connection.execute("PRAGMA index_list(revenue_brain_snapshots)").fetchall()
        }
        assert {
            "ix_revenue_brain_snapshots_organisation_company_created",
            "ix_revenue_brain_snapshots_organisation_meeting",
        }.issubset(snapshot_indexes)
        snapshot_triggers = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'revenue_brain_snapshots'"
            ).fetchall()
        }
        assert snapshot_triggers == {
            "revenue_brain_snapshots_prevent_update",
            "revenue_brain_snapshots_prevent_delete",
        }
        insight_indexes = {row[1] for row in connection.execute("PRAGMA index_list(revenue_brain_insights)").fetchall()}
        assert {
            "ix_revenue_brain_insights_organisation_company_created",
            "ix_revenue_brain_insights_organisation_opportunity_created",
        }.issubset(insight_indexes)
        insight_triggers = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'revenue_brain_insights'"
            ).fetchall()
        }
        assert insight_triggers == {
            "revenue_brain_insights_prevent_update",
            "revenue_brain_insights_prevent_delete",
        }
        interaction_intelligence_triggers = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'trigger' AND tbl_name = 'interaction_intelligence_snapshots'"
            ).fetchall()
        }
        assert interaction_intelligence_triggers == {
            "interaction_intelligence_snapshots_prevent_update",
        }
        debrief_snapshot_triggers = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'trigger' AND tbl_name = 'revenue_brain_interaction_snapshots'"
            ).fetchall()
        }
        assert debrief_snapshot_triggers == {
            "revenue_brain_interaction_snapshots_prevent_update",
        }
        visual_review_triggers = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'visual_candidate_evidence'"
            ).fetchall()
        }
        assert visual_review_triggers == {"visual_candidate_evidence_review_guard"}

        connection.execute(
            """
            INSERT INTO transcripts
                (id, organisation_id, meeting_id, raw_text, version)
            VALUES
                ('transcript-1', 'organisation-1', 'meeting-1',
                 'Migration trace text', 1)
            """
        )
        connection.execute(
            """
            INSERT INTO ai_jobs
                (id, organisation_id, meeting_id, transcript_id, transcript_version,
                 requested_by_user_id, idempotency_key)
            VALUES
                ('job-1', 'organisation-1', 'meeting-1', 'transcript-1', 1,
                 'user-1', 'migration-test')
            """
        )
        connection.execute(
            """
            INSERT INTO ai_jobs
                (id, organisation_id, meeting_id, transcript_id,
                 transcript_version, job_type, requested_by_user_id,
                 idempotency_key)
            VALUES
                ('next-best-action-job-1', 'organisation-1', 'meeting-1',
                 'transcript-1', 1, 'next_best_action', 'user-1',
                 'next-best-action-migration-test')
            """
        )
        with pytest.raises(IntegrityError, match="must match the current transcript"):
            connection.execute(
                """
                INSERT INTO ai_jobs
                    (id, organisation_id, meeting_id, transcript_id,
                     transcript_version, requested_by_user_id, idempotency_key)
                VALUES
                    ('job-2', 'organisation-1', 'meeting-1', 'transcript-1',
                     2, 'user-1', 'wrong-transcript-version')
                """
            )
        with pytest.raises(IntegrityError, match="AI job trace is immutable"):
            connection.execute(
                """
                UPDATE ai_jobs
                SET transcript_version = 2
                WHERE id = 'job-1'
                """
            )
        connection.execute(
            """
            UPDATE ai_jobs
            SET status = 'running'
            WHERE id = 'job-1'
            """
        )
        connection.execute(
            """
            INSERT INTO ai_artifacts
                (id, organisation_id, meeting_id, transcript_id, transcript_version,
                 job_id, artifact_version, schema_version, content_json)
            VALUES
                ('artifact-1', 'organisation-1', 'meeting-1', 'transcript-1', 1,
                 'job-1', 1, 1, '{"status":"ok"}')
            """
        )
        with pytest.raises(IntegrityError, match="AI artefact rows are immutable"):
            connection.execute(
                """
                UPDATE ai_artifacts
                SET content_json = '{"status":"changed"}'
                WHERE id = 'artifact-1'
                """
            )
        connection.execute(
            """
            UPDATE ai_artifacts
            SET superseded_at = CURRENT_TIMESTAMP
            WHERE id = 'artifact-1'
            """
        )
        with pytest.raises(IntegrityError, match="supersession is immutable"):
            connection.execute(
                """
                UPDATE ai_artifacts
                SET superseded_at = NULL
                WHERE id = 'artifact-1'
                """
            )
        connection.execute(
            """
            INSERT INTO revenue_brain_snapshots
                (id, organisation_id, company_id, meeting_id,
                 transcript_version_id, summary_reference,
                 buying_signals_reference, objections_reference,
                 stakeholders_reference, decisions_reference,
                 actions_reference, risks_reference, questions_reference,
                 next_best_action_reference)
            VALUES
                ('snapshot-1', 'organisation-1', 'company-1', 'meeting-1',
                 'transcript-version-1', 'artifact-1', 'artifact-1',
                 'artifact-1', 'artifact-1', 'artifact-1', 'artifact-1',
                 'artifact-1', 'artifact-1', 'artifact-1')
            """
        )
        with pytest.raises(IntegrityError, match="append only"):
            connection.execute(
                """
                UPDATE revenue_brain_snapshots
                SET version = 2
                WHERE id = 'snapshot-1'
                """
            )
        with pytest.raises(IntegrityError, match="append only"):
            connection.execute(
                """
                DELETE FROM revenue_brain_snapshots
                WHERE id = 'snapshot-1'
                """
            )
        with pytest.raises(IntegrityError, match="UNIQUE constraint failed"):
            connection.execute(
                """
                INSERT INTO revenue_brain_snapshots
                    (id, organisation_id, company_id, meeting_id,
                     transcript_version_id, summary_reference,
                     buying_signals_reference, objections_reference,
                     stakeholders_reference, decisions_reference,
                     actions_reference, risks_reference, questions_reference,
                     next_best_action_reference)
                VALUES
                    ('snapshot-duplicate', 'organisation-1', 'company-1',
                     'meeting-1', 'transcript-version-1', 'artifact-1',
                     'artifact-1', 'artifact-1', 'artifact-1', 'artifact-1',
                     'artifact-1', 'artifact-1', 'artifact-1', 'artifact-1')
                """
            )
        connection.execute(
            """
            INSERT INTO revenue_brain_snapshots
                (id, organisation_id, company_id, meeting_id,
                 transcript_version_id, summary_reference,
                 buying_signals_reference, objections_reference,
                 stakeholders_reference, decisions_reference,
                 actions_reference, risks_reference, questions_reference,
                 next_best_action_reference)
            VALUES
                ('snapshot-2', 'organisation-1', 'company-1', 'meeting-1',
                 'transcript-version-2', 'artifact-1', 'artifact-1',
                 'artifact-1', 'artifact-1', 'artifact-1', 'artifact-1',
                 'artifact-1', 'artifact-1', 'artifact-1')
            """
        )
        connection.execute(
            """
            INSERT INTO revenue_brain_insights
                (id, organisation_id, company_id, scope, scope_target_id,
                 from_snapshot_id, to_snapshot_id, content_json)
            VALUES
                ('insight-1', 'organisation-1', 'company-1', 'account',
                 'company-1', 'snapshot-1', 'snapshot-2',
                 '{"scope":"account","changes":[]}')
            """
        )
        with pytest.raises(IntegrityError, match="append only"):
            connection.execute(
                """
                UPDATE revenue_brain_insights
                SET reasoning_version = 2
                WHERE id = 'insight-1'
                """
            )
        with pytest.raises(IntegrityError, match="append only"):
            connection.execute(
                """
                DELETE FROM revenue_brain_insights
                WHERE id = 'insight-1'
                """
            )
        with pytest.raises(IntegrityError, match="UNIQUE constraint failed"):
            connection.execute(
                """
                INSERT INTO revenue_brain_insights
                    (id, organisation_id, company_id, scope, scope_target_id,
                     from_snapshot_id, to_snapshot_id, content_json)
                VALUES
                    ('insight-duplicate', 'organisation-1', 'company-1',
                     'account', 'company-1', 'snapshot-1', 'snapshot-2',
                     '{"scope":"account","changes":[]}')
                """
            )

    with connect(database_path) as connection:
        connection.execute(
            """
            INSERT INTO ai_jobs
                (id, organisation_id, meeting_id, transcript_id,
                 transcript_version, job_type, requested_by_user_id,
                 idempotency_key)
            VALUES
                ('decisions-job-1', 'organisation-1', 'meeting-1',
                 'transcript-1', 1, 'decisions', 'user-1',
                 'decisions-migration-test')
            """
        )
        connection.execute(
            """
            INSERT INTO ai_artifacts
                (id, organisation_id, meeting_id, transcript_id,
                 transcript_version, job_id, artifact_type, artifact_version,
                 schema_version, content_json)
            VALUES
                ('decisions-artifact-1', 'organisation-1', 'meeting-1',
                 'transcript-1', 1, 'decisions-job-1', 'decisions', 1, 1,
                '{"decisions":[]}')
            """
        )
        connection.execute(
            """
            INSERT INTO ai_jobs
                (id, organisation_id, meeting_id, transcript_id,
                 transcript_version, job_type, requested_by_user_id,
                 idempotency_key)
            VALUES
                ('action-items-job-1', 'organisation-1', 'meeting-1',
                 'transcript-1', 1, 'action_items', 'user-1',
                 'action-items-migration-test')
            """
        )
        connection.execute(
            """
            INSERT INTO ai_artifacts
                (id, organisation_id, meeting_id, transcript_id,
                 transcript_version, job_id, artifact_type, artifact_version,
                 schema_version, content_json)
            VALUES
                ('action-items-artifact-1', 'organisation-1', 'meeting-1',
                 'transcript-1', 1, 'action-items-job-1', 'action_items', 1, 1,
                 '{"action_items":[]}')
            """
        )
        connection.execute(
            """
            INSERT INTO ai_jobs
                (id, organisation_id, meeting_id, transcript_id,
                 transcript_version, job_type, requested_by_user_id,
                 idempotency_key)
            VALUES
                ('risks-blockers-job-1', 'organisation-1', 'meeting-1',
                 'transcript-1', 1, 'risks_blockers', 'user-1',
                 'risks-blockers-migration-test')
            """
        )
        connection.execute(
            """
            INSERT INTO ai_artifacts
                (id, organisation_id, meeting_id, transcript_id,
                 transcript_version, job_id, artifact_type, artifact_version,
                 schema_version, content_json)
            VALUES
                ('risks-blockers-artifact-1', 'organisation-1', 'meeting-1',
                 'transcript-1', 1, 'risks-blockers-job-1', 'risks_blockers',
                 1, 1, '{"risks":[]}')
            """
        )
        connection.execute(
            """
            INSERT INTO ai_jobs
                (id, organisation_id, meeting_id, transcript_id,
                 transcript_version, job_type, requested_by_user_id,
                 idempotency_key)
            VALUES
                ('open-questions-job-1', 'organisation-1', 'meeting-1',
                 'transcript-1', 1, 'open_questions', 'user-1',
                 'open-questions-migration-test')
            """
        )
        connection.execute(
            """
            INSERT INTO ai_artifacts
                (id, organisation_id, meeting_id, transcript_id,
                 transcript_version, job_id, artifact_type, artifact_version,
                 schema_version, content_json)
            VALUES
                ('open-questions-artifact-1', 'organisation-1', 'meeting-1',
                 'transcript-1', 1, 'open-questions-job-1', 'open_questions',
                 1, 1, '{"open_questions":[]}')
            """
        )
        connection.execute(
            """
            INSERT INTO ai_jobs
                (id, organisation_id, meeting_id, transcript_id,
                 transcript_version, job_type, requested_by_user_id,
                 idempotency_key, composition_tone)
            VALUES
                ('follow-up-email-job-1', 'organisation-1', 'meeting-1',
                 'transcript-1', 1, 'follow_up_email', 'user-1',
                 'follow-up-email-migration-test', 'professional')
            """
        )
        connection.execute(
            """
            INSERT INTO ai_jobs
                (id, organisation_id, meeting_id, transcript_id,
                 transcript_version, job_type, requested_by_user_id,
                 idempotency_key)
            VALUES
                ('buying-signals-job-1', 'organisation-1', 'meeting-1',
                 'transcript-1', 1, 'buying_signals', 'user-1',
                 'buying-signals-migration-test')
            """
        )
        connection.execute(
            """
            INSERT INTO ai_artifacts
                (id, organisation_id, meeting_id, transcript_id,
                 transcript_version, job_id, artifact_type, artifact_version,
                 schema_version, content_json)
            VALUES
                ('buying-signals-artifact-1', 'organisation-1', 'meeting-1',
                 'transcript-1', 1, 'buying-signals-job-1',
                 'buying_signals', 1, 1,
                 '{"signals":[],"overall_momentum":"insufficient_evidence",' ||
                 '"momentum_summary":"There was not enough transcript evidence.",' ||
                 '"confidence":0.2}')
            """
        )
        connection.execute(
            """
            INSERT INTO ai_jobs
                (id, organisation_id, meeting_id, transcript_id,
                 transcript_version, job_type, requested_by_user_id,
                 idempotency_key)
            VALUES
                ('objections-job-1', 'organisation-1', 'meeting-1',
                 'transcript-1', 1, 'objections_competitive_signals', 'user-1',
                 'objections-migration-test')
            """
        )
        connection.execute(
            """
            INSERT INTO ai_artifacts
                (id, organisation_id, meeting_id, transcript_id,
                 transcript_version, job_id, artifact_type, artifact_version,
                 schema_version, content_json)
            VALUES
                ('objections-artifact-1', 'organisation-1', 'meeting-1',
                 'transcript-1', 1, 'objections-job-1',
                 'objections_competitive_signals', 1, 1,
                 '{"objections":[],"competitors":[],' ||
                 '"overall_objection_pressure":"none",' ||
                 '"summary":"No objections or competitive signals were identified."}')
            """
        )
        connection.execute(
            """
            INSERT INTO ai_jobs
                (id, organisation_id, meeting_id, transcript_id,
                 transcript_version, job_type, requested_by_user_id,
                 idempotency_key)
            VALUES
                ('stakeholder-job-1', 'organisation-1', 'meeting-1',
                 'transcript-1', 1, 'stakeholder_intelligence', 'user-1',
                 'stakeholder-migration-test')
            """
        )
        connection.execute(
            """
            INSERT INTO ai_artifacts
                (id, organisation_id, meeting_id, transcript_id,
                 transcript_version, job_id, artifact_type, artifact_version,
                 schema_version, content_json)
            VALUES
                ('stakeholder-artifact-1', 'organisation-1', 'meeting-1',
                 'transcript-1', 1, 'stakeholder-job-1',
                 'stakeholder_intelligence', 1, 1,
                 '{"stakeholders":[],"role_coverage":{' ||
                 '"economic_buyer":"not_discussed",' ||
                 '"decision_maker":"not_discussed",' ||
                 '"champion":"not_discussed",' ||
                 '"technical_buyer":"not_discussed",' ||
                 '"procurement":"not_discussed",' ||
                 '"legal_security":"not_discussed"},' ||
                 '"stakeholder_summary":"There was not enough evidence to identify stakeholder roles reliably.",' ||
                 '"confidence":0.3}')
            """
        )
        connection.execute(
            """
            INSERT INTO ai_artifacts
                (id, organisation_id, meeting_id, transcript_id,
                 transcript_version, job_id, artifact_type, artifact_version,
                 schema_version, content_json)
            VALUES
                ('follow-up-email-artifact-1', 'organisation-1', 'meeting-1',
                 'transcript-1', 1, 'follow-up-email-job-1',
                 'follow_up_email', 1, 1,
                 '{"subject":"Meeting follow-up","greeting":"Hello,",' ||
                 '"summary":"Validated migration follow-up summary.",' ||
                 '"decisions":[],"action_items":[],"open_questions":[],' ||
                 '"closing":"Kind regards,","tone":"professional",' ||
                 '"confidence":0.95}')
            """
        )
        with pytest.raises(IntegrityError, match="ck_ai_jobs_composition_tone"):
            connection.execute(
                """
                INSERT INTO ai_jobs
                    (id, organisation_id, meeting_id, transcript_id,
                     transcript_version, job_type, requested_by_user_id,
                     idempotency_key)
                VALUES
                    ('follow-up-email-without-tone', 'organisation-1',
                     'meeting-1', 'transcript-1', 1, 'follow_up_email',
                     'user-1', 'follow-up-email-without-tone')
                """
            )

    command.downgrade(configuration, "0008_decisions")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("0008_decisions",)
        assert connection.execute("SELECT count(*) FROM ai_jobs WHERE job_type = 'action_items'").fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM ai_jobs WHERE job_type = 'risks_blockers'").fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM ai_jobs WHERE job_type = 'open_questions'").fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM ai_jobs WHERE job_type = 'follow_up_email'").fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM ai_jobs WHERE job_type = 'buying_signals'").fetchone() == (0,)
        assert connection.execute(
            "SELECT count(*) FROM ai_jobs WHERE job_type = 'objections_competitive_signals'"
        ).fetchone() == (0,)
        assert connection.execute(
            "SELECT count(*) FROM ai_jobs WHERE job_type = 'stakeholder_intelligence'"
        ).fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM ai_jobs WHERE job_type = 'next_best_action'").fetchone() == (0,)
        with pytest.raises(IntegrityError, match="ck_ai_jobs_type"):
            connection.execute(
                """
                INSERT INTO ai_jobs
                    (id, organisation_id, meeting_id, transcript_id,
                     transcript_version, job_type, requested_by_user_id,
                     idempotency_key)
                VALUES
                    ('action-items-job-after-downgrade', 'organisation-1',
                     'meeting-1', 'transcript-1', 1, 'action_items',
                     'user-1', 'action-items-after-downgrade')
                """
            )

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW
        connection.execute(
            """
            INSERT INTO ai_jobs
                (id, organisation_id, meeting_id, transcript_id,
                 transcript_version, job_type, requested_by_user_id,
                 idempotency_key)
            VALUES
                ('action-items-job-after-reupgrade', 'organisation-1',
                 'meeting-1', 'transcript-1', 1, 'action_items',
                 'user-1', 'action-items-after-reupgrade')
            """
        )

    command.downgrade(configuration, "0007_executive_summary")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("0007_executive_summary",)
        assert connection.execute("SELECT count(*) FROM ai_jobs WHERE job_type = 'decisions'").fetchone() == (0,)
        with pytest.raises(IntegrityError, match="ck_ai_jobs_type"):
            connection.execute(
                """
                INSERT INTO ai_jobs
                    (id, organisation_id, meeting_id, transcript_id,
                     transcript_version, job_type, requested_by_user_id,
                     idempotency_key)
                VALUES
                    ('decisions-job-after-downgrade', 'organisation-1',
                     'meeting-1', 'transcript-1', 1, 'decisions',
                     'user-1', 'decisions-after-downgrade')
                """
            )

    command.upgrade(configuration, "head")
    command.downgrade(configuration, "0006_ai_worker_queue")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("0006_ai_worker_queue",)
        with pytest.raises(IntegrityError, match="ck_ai_jobs_type"):
            connection.execute(
                """
                INSERT INTO ai_jobs
                    (id, organisation_id, meeting_id, transcript_id,
                     transcript_version, job_type, requested_by_user_id,
                     idempotency_key)
                VALUES
                    ('executive-job-after-downgrade', 'organisation-1',
                     'meeting-1', 'transcript-1', 1, 'executive_summary',
                     'user-1', 'executive-after-downgrade')
                """
            )

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW
        connection.execute(
            """
            INSERT INTO ai_jobs
                (id, organisation_id, meeting_id, transcript_id,
                 transcript_version, job_type, requested_by_user_id,
                 idempotency_key)
            VALUES
                ('executive-job-1', 'organisation-1', 'meeting-1',
                 'transcript-1', 1, 'executive_summary', 'user-1',
                 'executive-migration-test')
            """
        )
        connection.execute(
            """
            INSERT INTO ai_artifacts
                (id, organisation_id, meeting_id, transcript_id,
                 transcript_version, job_id, artifact_type, artifact_version,
                 schema_version, content_json)
            VALUES
                ('executive-artifact-1', 'organisation-1', 'meeting-1',
                 'transcript-1', 1, 'executive-job-1',
                 'executive_summary', 1, 1,
                 '{"executive_summary":"Validated migration summary.",
                   "meeting_type":"other","sentiment":"neutral",
                   "confidence":0.8}')
            """
        )

    command.downgrade(configuration, "0005_ai_domain_services")
    with connect(database_path) as connection:
        job_columns_after_worker_downgrade = {
            row[1] for row in connection.execute("PRAGMA table_info(ai_jobs)").fetchall()
        }
        assert "worker_id" not in job_columns_after_worker_downgrade
        assert "heartbeat_at" not in job_columns_after_worker_downgrade
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("0005_ai_domain_services",)

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        job_columns_after_worker_reupgrade = {
            row[1] for row in connection.execute("PRAGMA table_info(ai_jobs)").fetchall()
        }
        assert {"worker_id", "heartbeat_at"}.issubset(job_columns_after_worker_reupgrade)
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW

    command.downgrade(configuration, "0004_ai_database_foundation")
    with connect(database_path) as connection:
        audit_columns_after_domain_downgrade = {
            row[1] for row in connection.execute("PRAGMA table_info(meeting_audit_events)").fetchall()
        }
        assert "metadata_json" not in audit_columns_after_domain_downgrade
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0004_ai_database_foundation",
        )

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW

    command.downgrade(configuration, "0003_meeting_domain")
    with connect(database_path) as connection:
        tables_after_downgrade = {
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert {
            "meetings",
            "meeting_participants",
            "transcripts",
            "meeting_audit_events",
        }.issubset(tables_after_downgrade)
        assert (
            not {
                "ai_jobs",
                "ai_artifacts",
                "revenue_brain_snapshots",
                "revenue_brain_insights",
            }
            & tables_after_downgrade
        )
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("0003_meeting_domain",)

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        tables_after_reupgrade = {
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert {
            "ai_jobs",
            "ai_artifacts",
            "revenue_brain_snapshots",
            "revenue_brain_insights",
            "opportunity_audit_events",
        }.issubset(tables_after_reupgrade)
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW

    command.downgrade(configuration, "0002_core_business_entities")
    with connect(database_path) as connection:
        tables_after_meeting_downgrade = {
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert {"companies", "contacts", "opportunities", "tasks"}.issubset(tables_after_meeting_downgrade)
    assert (
        not {
            "meetings",
            "meeting_participants",
            "transcripts",
            "meeting_audit_events",
        }
        & tables_after_meeting_downgrade
    )

    command.downgrade(configuration, "0001_initial_schema")
    with connect(database_path) as connection:
        tables_after_business_downgrade = {
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
    assert (
        not {
            "companies",
            "contacts",
            "opportunities",
            "tasks",
        }
        & tables_after_business_downgrade
    )


def test_revenue_brain_reasoning_is_the_single_head_after_snapshots(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "migration-ordering.db"
    monkeypatch.setenv(  # type: ignore[attr-defined]
        "DATABASE_URL",
        f"sqlite+aiosqlite:///{database_path}",
    )
    configuration = Config("alembic.ini")

    command.upgrade(configuration, "0018_revenue_brain")
    with connect(database_path) as connection:
        tables = {
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert "opportunity_audit_events" in tables
        assert "revenue_brain_snapshots" in tables
        assert "revenue_brain_insights" not in tables
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("0018_revenue_brain",)

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        tables = {
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert {
            "opportunity_audit_events",
            "revenue_brain_snapshots",
            "revenue_brain_insights",
        }.issubset(tables)
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW

    command.downgrade(configuration, "0018_revenue_brain")
    with connect(database_path) as connection:
        tables = {
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        meeting_columns = {row[1] for row in connection.execute("PRAGMA table_info(meetings)").fetchall()}
        assert "opportunity_audit_events" in tables
        assert "revenue_brain_snapshots" in tables
        assert "revenue_brain_insights" not in tables
        assert "opportunity_id" in meeting_columns

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert "revenue_brain_insights" in {
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_sales_analytics_index_migration_is_reversible(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "sales-analytics-indexes.db"
    monkeypatch.setenv(  # type: ignore[attr-defined]
        "DATABASE_URL",
        f"sqlite+aiosqlite:///{database_path}",
    )
    configuration = Config("alembic.ini")
    expected_indexes = {
        "ix_opportunities_org_actual_close_status": "opportunities",
        "ix_opportunity_stage_events_org_to_pipeline_time": "opportunity_stage_events",
        "ix_opportunity_stage_events_org_from_pipeline_time": "opportunity_stage_events",
        "ix_interactions_org_completed_type": "interactions",
    }

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        for index_name, table_name in expected_indexes.items():
            indexes = {row[1] for row in connection.execute(f"PRAGMA index_list('{table_name}')").fetchall()}
            assert index_name in indexes

    command.downgrade(configuration, "0044_native_pipeline")
    with connect(database_path) as connection:
        for index_name, table_name in expected_indexes.items():
            indexes = {row[1] for row in connection.execute(f"PRAGMA index_list('{table_name}')").fetchall()}
            assert index_name not in indexes

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_sales_targets_migration_is_reversible_and_enforces_active_identity(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "sales-targets.db"
    monkeypatch.setenv(  # type: ignore[attr-defined]
        "DATABASE_URL",
        f"sqlite+aiosqlite:///{database_path}",
    )
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0045_sales_analytics")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        organisation_columns = {row[1] for row in connection.execute("PRAGMA table_info(organisations)")}
        assert "sales_targets" not in tables
        assert "sales_target_revisions" not in tables
        assert "timezone" not in organisation_columns

    command.upgrade(configuration, "head")
    organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    target_id = str(uuid.uuid4())
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        organisation_columns = {row[1] for row in connection.execute("PRAGMA table_info(organisations)")}
        target_columns = {row[1] for row in connection.execute("PRAGMA table_info(sales_targets)")}
        indexes = {row[1] for row in connection.execute("PRAGMA index_list('sales_targets')")}
        assert {"sales_targets", "sales_target_revisions"}.issubset(tables)
        assert "timezone" in organisation_columns
        assert {
            "metric_id",
            "metric_definition_version",
            "scope",
            "origin",
            "owner_user_id",
            "period_start",
            "period_end",
            "timezone",
            "currency",
            "archived_at",
        }.issubset(target_columns)
        assert "uq_sales_targets_active_identity" in indexes
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Target migration', ?)",
            (organisation_id, f"target-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Target user')",
            (user_id, f"user-{user_id}", f"{user_id}@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        target_values = (
            target_id,
            organisation_id,
            user_id,
            user_id,
        )
        connection.execute(
            """
            INSERT INTO sales_targets
                (id, organisation_id, metric_id, metric_definition_version,
                 scope, origin, owner_user_id, period_type, period_start,
                 period_end, timezone, currency, created_by_user_id)
            VALUES (?, ?, 'won_value', '1', 'personal', 'self_set', ?,
                    'month', '2026-08-01', '2026-08-31', 'Australia/Sydney',
                    'AUD', ?)
            """,
            target_values,
        )
        with pytest.raises(IntegrityError):
            connection.execute(
                """
                INSERT INTO sales_targets
                    (id, organisation_id, metric_id,
                     metric_definition_version, scope, origin, owner_user_id,
                     period_type, period_start, period_end, timezone, currency,
                     created_by_user_id)
                VALUES (?, ?, 'won_value', '1', 'personal', 'self_set', ?,
                        'month', '2026-08-01', '2026-08-31',
                        'Australia/Sydney', 'AUD', ?)
                """,
                (str(uuid.uuid4()), organisation_id, user_id, user_id),
            )
        connection.execute(
            """
            INSERT INTO sales_targets
                (id, organisation_id, metric_id, metric_definition_version,
                 scope, origin, owner_user_id, period_type, period_start,
                 period_end, timezone, currency, created_by_user_id)
            VALUES (?, ?, 'won_value', '1', 'personal', 'admin_assigned', ?,
                    'month', '2026-08-01', '2026-08-31', 'Australia/Sydney',
                    'AUD', ?)
            """,
            (str(uuid.uuid4()), organisation_id, user_id, user_id),
        )

    command.downgrade(configuration, "0045_sales_analytics")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "sales_targets" not in tables
        assert "sales_target_revisions" not in tables

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_transparent_forecast_migration_is_reversible_and_enforces_period_identity(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "transparent-forecast.db"
    monkeypatch.setenv(  # type: ignore[attr-defined]
        "DATABASE_URL",
        f"sqlite+aiosqlite:///{database_path}",
    )
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0046_sales_targets")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "sales_forecast_periods" not in tables

    command.upgrade(configuration, "head")
    organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    pipeline_id = str(uuid.uuid4())
    stage_id = str(uuid.uuid4())
    opportunity_id = str(uuid.uuid4())
    period_id = str(uuid.uuid4())
    judgment_id = str(uuid.uuid4())
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {
            "sales_forecast_periods",
            "sales_forecast_judgments",
            "sales_forecast_judgment_revisions",
        }.issubset(tables)
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Forecast migration', ?)",
            (organisation_id, f"forecast-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Forecast user')",
            (user_id, f"user-{user_id}", f"{user_id}@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO sales_pipelines (id, organisation_id, name) VALUES (?, ?, 'New Business')",
            (pipeline_id, organisation_id),
        )
        connection.execute(
            """INSERT INTO sales_pipeline_stages
               (id, organisation_id, pipeline_id, stage_key, name, position, stage_type)
               VALUES (?, ?, ?, 'commercial', 'Commercial', 0, 'open')""",
            (stage_id, organisation_id, pipeline_id),
        )
        connection.execute(
            """INSERT INTO opportunities
               (id, organisation_id, name, stage, status, estimated_value, currency,
                expected_close_date, owner_user_id, pipeline_id, pipeline_stage_id)
               VALUES (?, ?, 'Northstar', 'negotiation', 'open', 180000, 'AUD',
                       '2026-09-18', ?, ?, ?)""",
            (opportunity_id, organisation_id, user_id, pipeline_id, stage_id),
        )
        connection.execute(
            """INSERT INTO sales_forecast_periods
               (id, organisation_id, period_type, period_start, period_end, timezone, created_by_user_id)
               VALUES (?, ?, 'quarter', '2026-07-01', '2026-09-30', 'Australia/Sydney', ?)""",
            (period_id, organisation_id, user_id),
        )
        with pytest.raises(IntegrityError):
            connection.execute(
                """INSERT INTO sales_forecast_periods
                   (id, organisation_id, period_type, period_start, period_end, timezone, created_by_user_id)
                   VALUES (?, ?, 'quarter', '2026-07-01', '2026-09-30', 'UTC', ?)""",
                (str(uuid.uuid4()), organisation_id, user_id),
            )
        connection.execute(
            """INSERT INTO sales_forecast_judgments
               (id, organisation_id, period_id, opportunity_id)
               VALUES (?, ?, ?, ?)""",
            (judgment_id, organisation_id, period_id, opportunity_id),
        )
        connection.execute(
            """INSERT INTO sales_forecast_judgment_revisions
               (id, organisation_id, judgment_id, revision_number, category,
                created_by_user_id, owner_user_id_snapshot, amount_snapshot,
                currency_snapshot, expected_close_date_snapshot, pipeline_id_snapshot,
                pipeline_name_snapshot, stage_id_snapshot, stage_name_snapshot,
                opportunity_status_snapshot, model_version, model_status,
                model_won_count, model_lost_count, model_minimum_sample,
                model_lookback_start, model_lookback_end)
               VALUES (?, ?, ?, 1, 'likely', ?, ?, 180000, 'AUD', '2026-09-18', ?,
                       'New Business', ?, 'Commercial', 'open',
                       'forecast_historical_stage_outcome_v1', 'available',
                       8, 4, 10, '2024-08-30', '2026-08-30')""",
            (
                str(uuid.uuid4()),
                organisation_id,
                judgment_id,
                user_id,
                user_id,
                pipeline_id,
                stage_id,
            ),
        )

    command.downgrade(configuration, "0046_sales_targets")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "sales_forecast_periods" not in tables
        assert "sales_forecast_judgments" not in tables
        assert "sales_forecast_judgment_revisions" not in tables

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_manager_intelligence_migration_is_additive_and_reversible(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "manager-intelligence.db"
    monkeypatch.setenv(  # type: ignore[attr-defined]
        "DATABASE_URL",
        f"sqlite+aiosqlite:///{database_path}",
    )
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0047_transparent_forecast")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "sales_forecast_reviewer_judgments" not in tables
        assert "sales_forecast_reviewer_revisions" not in tables

    command.upgrade(configuration, "head")
    organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    pipeline_id = str(uuid.uuid4())
    stage_id = str(uuid.uuid4())
    opportunity_id = str(uuid.uuid4())
    period_id = str(uuid.uuid4())
    reviewer_judgment_id = str(uuid.uuid4())
    with connect(database_path) as connection:
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Manager migration', ?)",
            (organisation_id, f"manager-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Manager')",
            (user_id, f"user-{user_id}", f"{user_id}@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO sales_pipelines (id, organisation_id, name) VALUES (?, ?, 'New Business')",
            (pipeline_id, organisation_id),
        )
        connection.execute(
            """INSERT INTO sales_pipeline_stages
               (id, organisation_id, pipeline_id, stage_key, name, position, stage_type)
               VALUES (?, ?, ?, 'commercial', 'Commercial', 0, 'open')""",
            (stage_id, organisation_id, pipeline_id),
        )
        connection.execute(
            """INSERT INTO opportunities
               (id, organisation_id, name, stage, status, estimated_value, currency,
                expected_close_date, owner_user_id, pipeline_id, pipeline_stage_id)
               VALUES (?, ?, 'Northstar', 'negotiation', 'open', 180000, 'AUD',
                       '2026-09-18', ?, ?, ?)""",
            (opportunity_id, organisation_id, user_id, pipeline_id, stage_id),
        )
        connection.execute(
            """INSERT INTO sales_forecast_periods
               (id, organisation_id, period_type, period_start, period_end, timezone, created_by_user_id)
               VALUES (?, ?, 'quarter', '2026-07-01', '2026-09-30', 'Australia/Sydney', ?)""",
            (period_id, organisation_id, user_id),
        )
        connection.execute(
            """INSERT INTO sales_forecast_reviewer_judgments
               (id, organisation_id, period_id, opportunity_id)
               VALUES (?, ?, ?, ?)""",
            (reviewer_judgment_id, organisation_id, period_id, opportunity_id),
        )
        revision_values = (
            str(uuid.uuid4()),
            organisation_id,
            reviewer_judgment_id,
            user_id,
            user_id,
            pipeline_id,
            stage_id,
        )
        connection.execute(
            """INSERT INTO sales_forecast_reviewer_revisions
               (id, organisation_id, reviewer_judgment_id, revision_number, category,
                created_by_user_id, owner_user_id_snapshot, amount_snapshot,
                currency_snapshot, expected_close_date_snapshot, pipeline_id_snapshot,
                pipeline_name_snapshot, stage_id_snapshot, stage_name_snapshot,
                opportunity_status_snapshot, model_version, model_status,
                model_won_count, model_lost_count, model_minimum_sample,
                model_lookback_start, model_lookback_end)
               VALUES (?, ?, ?, 1, 'possible', ?, ?, 180000, 'AUD', '2026-09-18', ?,
                       'New Business', ?, 'Commercial', 'open',
                       'forecast_historical_stage_outcome_v1', 'available',
                       8, 4, 10, '2024-08-30', '2026-08-30')""",
            revision_values,
        )
        with pytest.raises(IntegrityError):
            connection.execute(
                """INSERT INTO sales_forecast_reviewer_revisions
                   (id, organisation_id, reviewer_judgment_id, revision_number, category,
                    created_by_user_id, owner_user_id_snapshot, amount_snapshot,
                    currency_snapshot, expected_close_date_snapshot, pipeline_id_snapshot,
                    pipeline_name_snapshot, stage_id_snapshot, stage_name_snapshot,
                    opportunity_status_snapshot, model_version, model_status,
                    model_won_count, model_lost_count, model_minimum_sample,
                    model_lookback_start, model_lookback_end)
                   VALUES (?, ?, ?, 1, 'likely', ?, ?, 180000, 'AUD', '2026-09-18', ?,
                           'New Business', ?, 'Commercial', 'open',
                           'forecast_historical_stage_outcome_v1', 'available',
                           8, 4, 10, '2024-08-30', '2026-08-30')""",
                (
                    str(uuid.uuid4()),
                    organisation_id,
                    reviewer_judgment_id,
                    user_id,
                    user_id,
                    pipeline_id,
                    stage_id,
                ),
            )

    command.downgrade(configuration, "0047_transparent_forecast")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "sales_forecast_periods" in tables
        assert "sales_forecast_judgments" in tables
        assert "sales_forecast_reviewer_judgments" not in tables
        assert "sales_forecast_reviewer_revisions" not in tables

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_interaction_migration_backfills_multiple_tenants_and_reupgrades_deterministically(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "interaction-migration.db"
    database_url = f"sqlite+aiosqlite:///{database_path}"
    monkeypatch.setenv("DATABASE_URL", database_url)  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    script = ScriptDirectory.from_config(configuration)
    assert [revision.revision for revision in script.walk_revisions()][:47] == [
        MIGRATION_HEAD,
        "0078_private_note_draft_sources",
        "0077_spin_methodology",
        "0076_briefing_source_observation",
        "0075_automatic_draft_job_origin",
        "0074_progressive_transcript",
        "0073_briefing_delivery_worker",
        "0072_post_conversation_drafts",
        "0071_assignment_tombstones",
        "0070_live_provider_binding",
        "0069_private_live_notes",
        "0068_conversation_threads",
        "0067_conversation_foundations",
        "0066_conversation_core",
        "0065_campaign_trigger_guard",
        "0064_deauthorisation",
        "0063_terms_acceptance",
        "0062_live_stripe_billing",
        "0061_manual_paid_credit_grant",
        "0060_closed_won_handover",
        "0059_opportunity_deal_room",
        "0058_production_crm_connectors",
        "0057_google_workspace_sales",
        "0056_microsoft_365_sales",
        "0055_live_prospect_provider",
        "0054_credits_variable_cost",
        "0053_billing_subscriptions",
        "0052_commercial_plans_trial",
        "0051_selling_profile",
        "0050_real_data_operations",
        "0049_create_trust",
        "0048_manager_intelligence",
        "0047_transparent_forecast",
        "0046_sales_targets",
        "0045_sales_analytics",
        "0044_native_pipeline",
        "0043_native_crm",
        "0042_roi_business_case",
        "0041_create_studio",
        "0040_event_intelligence",
        "0039_campaign_sequences",
        "0038_personalized_outreach",
        "0037_territory_icp",
        "0036_prospect_people",
        "0035_prospect_research",
        "0034_crm_sync",
        "0033_sales_methodology",
    ]
    assert script.get_heads() == [MIGRATION_HEAD]
    command.upgrade(configuration, "0020_private_beta_readiness")

    organisation_a = uuid.uuid4()
    organisation_b = uuid.uuid4()
    user_a = uuid.uuid4()
    user_b = uuid.uuid4()
    meeting_a_one = uuid.uuid4()
    meeting_a_two = uuid.uuid4()
    meeting_b = uuid.uuid4()
    meetings = (
        (meeting_a_one, organisation_a, user_a, "remote", "completed", "Tenant A completed"),
        (meeting_a_two, organisation_a, user_a, "in_person", "scheduled", "Tenant A planned"),
        (meeting_b, organisation_b, user_b, "phone", "cancelled", "Tenant B cancelled"),
    )
    with connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        for organisation_id, user_id, label in (
            (organisation_a, user_a, "a"),
            (organisation_b, user_b, "b"),
        ):
            connection.execute(
                "INSERT INTO organisations (id, name, slug) VALUES (?, ?, ?)",
                (organisation_id.hex, f"Tenant {label.upper()}", f"tenant-{label}"),
            )
            connection.execute(
                """
                INSERT INTO users (id, external_auth_id, email, display_name)
                VALUES (?, ?, ?, ?)
                """,
                (
                    user_id.hex,
                    f"user-{label}",
                    f"user-{label}@example.test",
                    f"User {label.upper()}",
                ),
            )
            connection.execute(
                """
                INSERT INTO organisation_memberships (organisation_id, user_id, role)
                VALUES (?, ?, 'admin')
                """,
                (organisation_id.hex, user_id.hex),
            )
        for meeting_id, organisation_id, user_id, meeting_type, meeting_status, title in meetings:
            connection.execute(
                """
                INSERT INTO meetings
                    (id, organisation_id, title, meeting_date, meeting_type, status,
                     owner_user_id, created_by, updated_by)
                VALUES (?, ?, ?, '2026-07-20 10:00:00', ?, ?, ?, ?, ?)
                """,
                (
                    meeting_id.hex,
                    organisation_id.hex,
                    title,
                    meeting_type,
                    meeting_status,
                    user_id.hex,
                    user_id.hex,
                    user_id.hex,
                ),
            )

    command.upgrade(configuration, "head")
    expected = {
        meeting_id.hex: uuid.uuid5(
            uuid.UUID("cf709ef5-e59d-4ce2-9c93-547a4a5e5990"),
            f"{organisation_id}:{meeting_id}",
        ).hex
        for meeting_id, organisation_id, *_ in meetings
    }
    with connect(database_path) as connection:
        rows = connection.execute("SELECT id, organisation_id, interaction_id FROM meetings ORDER BY id").fetchall()
        assert len(rows) == 3
        assert {row[0]: row[2] for row in rows} == expected
        interaction_rows = connection.execute(
            """
            SELECT id, organisation_id, interaction_type, lifecycle_status,
                   title, creation_origin
            FROM interactions
            ORDER BY id
            """
        ).fetchall()
        assert len(interaction_rows) == 3
        assert {row[1] for row in interaction_rows} == {organisation_a.hex, organisation_b.hex}
        assert {row[2] for row in interaction_rows} == {
            "online_meeting",
            "face_to_face_meeting",
            "phone_call",
        }
        assert {row[3] for row in interaction_rows} == {"planned", "completed", "cancelled"}
        assert {row[5] for row in interaction_rows} == {"meeting_compatibility"}
        with pytest.raises(IntegrityError):
            connection.execute(
                "UPDATE meetings SET interaction_id = ? WHERE id = ?",
                (expected[meeting_a_one.hex], meeting_a_two.hex),
            )

    command.downgrade(configuration, "0020_private_beta_readiness")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert not {"interactions", "capture_sessions", "evidence", "interaction_audit_events"} & tables
        meeting_columns = {row[1] for row in connection.execute("PRAGMA table_info(meetings)")}
        assert "interaction_id" not in meeting_columns
        assert {row[0] for row in connection.execute("SELECT id FROM meetings")} == set(expected)

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW
        assert {row[0]: row[1] for row in connection.execute("SELECT id, interaction_id FROM meetings")} == expected
        assert connection.execute("SELECT count(*) FROM interactions").fetchone() == (3,)


def test_pre_interaction_brief_migration_is_immutable_and_reupgrades_cleanly(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "pre-interaction-brief-migration.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0021_interaction_foundation")
    organisation_id = uuid.uuid4().hex
    user_id = uuid.uuid4().hex
    company_id = uuid.uuid4().hex
    opportunity_id = uuid.uuid4().hex
    interaction_id = uuid.uuid4().hex
    brief_id = uuid.uuid4().hex

    with connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Brief tenant', ?)",
            (organisation_id, f"brief-{organisation_id}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Brief user')",
            (user_id, f"brief-user-{user_id}", f"{user_id}@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO companies (id, organisation_id, name, owner_user_id) VALUES (?, ?, 'Brief company', ?)",
            (company_id, organisation_id, user_id),
        )
        connection.execute(
            """
            INSERT INTO opportunities
                (id, organisation_id, company_id, name, stage, status, owner_user_id)
            VALUES (?, ?, ?, 'Brief opportunity', 'discovery', 'open', ?)
            """,
            (opportunity_id, organisation_id, company_id, user_id),
        )
        connection.execute(
            """
            INSERT INTO interactions
                (id, organisation_id, company_id, opportunity_id, interaction_type,
                 lifecycle_status, title, creation_origin, created_by_user_id)
            VALUES (?, ?, ?, ?, 'phone_call', 'planned', 'Brief call', 'manual', ?)
            """,
            (interaction_id, organisation_id, company_id, opportunity_id, user_id),
        )
        connection.commit()

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            """
            INSERT INTO pre_interaction_briefs
                (id, organisation_id, interaction_id, company_id, opportunity_id,
                 source_context_fingerprint, brief_version, schema_version,
                 status, content_json, source_references_json, created_by_user_id)
            VALUES (?, ?, ?, ?, ?, ?, 1, 1, 'completed', ?, ?, ?)
            """,
            (
                brief_id,
                organisation_id,
                interaction_id,
                company_id,
                opportunity_id,
                "a" * 64,
                '{"headline":"Migration brief"}',
                '[{"capability":"interaction_metadata"}]',
                user_id,
            ),
        )
        with pytest.raises(IntegrityError, match="immutable"):
            connection.execute(
                'UPDATE pre_interaction_briefs SET content_json = \'{"headline":"Changed"}\' WHERE id = ?',
                (brief_id,),
            )
        connection.execute(
            "UPDATE pre_interaction_briefs SET reviewed_at = CURRENT_TIMESTAMP, reviewed_by_user_id = ? WHERE id = ?",
            (user_id, brief_id),
        )
        with pytest.raises(IntegrityError, match="append only"):
            connection.execute(
                "UPDATE pre_interaction_briefs SET reviewed_at = '2099-01-01 00:00:00' WHERE id = ?",
                (brief_id,),
            )
        with pytest.raises(IntegrityError):
            connection.execute(
                """
                INSERT INTO pre_interaction_briefs
                    (id, organisation_id, interaction_id, source_context_fingerprint,
                     brief_version, schema_version, status, content_json,
                     source_references_json, created_by_user_id)
                VALUES (?, ?, ?, ?, 2, 1, 'completed', '{}', '[]', ?)
                """,
                (uuid.uuid4().hex, organisation_id, interaction_id, "a" * 64, user_id),
            )

    command.downgrade(configuration, "0021_interaction_foundation")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "pre_interaction_briefs" not in tables

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT count(*) FROM pre_interaction_briefs").fetchone() == (0,)
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_visual_evidence_migration_review_guard_and_downgrade_reupgrade(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "visual-evidence-migration.db"
    monkeypatch.setenv(  # type: ignore[attr-defined]
        "DATABASE_URL",
        f"sqlite+aiosqlite:///{database_path}",
    )
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "head")
    organisation_id = uuid.uuid4().hex
    user_id = uuid.uuid4().hex
    interaction_id = uuid.uuid4().hex
    visual_id = uuid.uuid4().hex
    evidence_id = uuid.uuid4().hex
    candidate_id = uuid.uuid4().hex

    with connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Visual tenant', ?)",
            (organisation_id, f"visual-{organisation_id}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Visual user')",
            (user_id, f"visual-user-{user_id}", f"{user_id}@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        connection.execute(
            """
            INSERT INTO interactions
                (id, organisation_id, interaction_type, lifecycle_status, title,
                 creation_origin, created_by_user_id)
            VALUES (?, ?, 'workshop', 'completed', 'Visual workshop', 'manual', ?)
            """,
            (interaction_id, organisation_id, user_id),
        )
        connection.execute(
            """
            INSERT INTO capture_sessions
                (id, organisation_id, interaction_id, capture_type, status,
                 started_by_user_id, started_at)
            VALUES (?, ?, ?, 'visual_capture', 'capturing', ?, '2026-08-14 01:00:00')
            """,
            (visual_id, organisation_id, interaction_id, user_id),
        )
        connection.execute(
            """
            INSERT INTO evidence
                (id, organisation_id, interaction_id, capture_session_id, evidence_type,
                 origin_class, support_class, validation_state, captured_by_user_id,
                 lifecycle_status, retention_class)
            VALUES (?, ?, ?, ?, 'visual', 'customer_direct', 'direct', 'unreviewed',
                    ?, 'available', 'inherited')
            """,
            (evidence_id, organisation_id, interaction_id, visual_id, user_id),
        )
        connection.execute(
            """
            INSERT INTO visual_assets
                (id, organisation_id, interaction_id, capture_session_id, source_evidence_id,
                 captured_by_user_id, visual_type, source_ownership, display_filename,
                 storage_key, mime_type, byte_size, upload_byte_size, checksum_sha256,
                 upload_checksum_sha256, captured_at, upload_idempotency_key,
                 processing_status, storage_status, processing_attempts, upload_expires_at)
            VALUES (?, ?, ?, ?, ?, ?, 'whiteboard', 'customer_created', 'board.png', ?,
                    'image/png', 68, 68, ?, ?, '2026-08-14 01:00:00', 'migration-upload',
                    'review', 'available', 1, '2026-08-14 01:05:00')
            """,
            (
                visual_id,
                organisation_id,
                interaction_id,
                visual_id,
                evidence_id,
                user_id,
                f"{organisation_id}/{interaction_id}/visual.png",
                "a" * 64,
                "a" * 64,
            ),
        )
        connection.execute(
            """
            INSERT INTO visual_candidate_evidence
                (id, organisation_id, interaction_id, source_visual_id, evidence_category,
                 statement, original_statement, statement_fingerprint, source_ownership,
                 origin_class, support_classification, validation_state, review_state,
                 conflict_state)
            VALUES (?, ?, ?, ?, 'customer_request', 'Requested a pilot.',
                    'Requested a pilot.', ?, 'customer_created', 'ai_inferred', 'direct',
                    'unreviewed', 'pending', 'not_assessed')
            """,
            (candidate_id, organisation_id, interaction_id, visual_id, "b" * 64),
        )
        connection.execute(
            """
            UPDATE visual_candidate_evidence
            SET review_state = 'rejected', validation_state = 'rejected',
                reviewed_by_user_id = ?, reviewed_at = '2026-08-14 01:02:00'
            WHERE id = ?
            """,
            (user_id, candidate_id),
        )
        with pytest.raises(IntegrityError, match="Reviewed visual candidate evidence is immutable"):
            connection.execute(
                "UPDATE visual_candidate_evidence SET statement = 'Changed.' WHERE id = ?",
                (candidate_id,),
            )

    command.downgrade(configuration, "0023_ai_debrief_voice_journal")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "visual_assets" not in tables
        assert "visual_candidate_evidence" not in tables
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0023_ai_debrief_voice_journal",
        )

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT count(*) FROM visual_assets").fetchone() == (0,)
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_recording_transcription_migration_backfills_history_and_reupgrades_cleanly(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "recording-transcription-migration.db"
    monkeypatch.setenv(  # type: ignore[attr-defined]
        "DATABASE_URL",
        f"sqlite+aiosqlite:///{database_path}",
    )
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0024_visual_evidence")
    organisation_id = uuid.uuid4().hex
    user_id = uuid.uuid4().hex
    interaction_id = uuid.uuid4().hex
    meeting_id = uuid.uuid4().hex
    transcript_id = uuid.uuid4().hex

    with connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Recording tenant', ?)",
            (organisation_id, f"recording-{organisation_id}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Recorder')",
            (user_id, f"recorder-{user_id}", f"{user_id}@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        connection.execute(
            """
            INSERT INTO interactions
                (id, organisation_id, interaction_type, lifecycle_status, title,
                 creation_origin, created_by_user_id)
            VALUES (?, ?, 'face_to_face_meeting', 'completed', 'Recorded discovery',
                    'meeting_compatibility', ?)
            """,
            (interaction_id, organisation_id, user_id),
        )
        connection.execute(
            """
            INSERT INTO meetings
                (id, organisation_id, interaction_id, title, meeting_date,
                 meeting_type, status, owner_user_id, created_by, updated_by)
            VALUES (?, ?, ?, 'Recorded discovery', '2026-08-14 01:00:00',
                    'in_person', 'completed', ?, ?, ?)
            """,
            (meeting_id, organisation_id, interaction_id, user_id, user_id, user_id),
        )
        connection.execute(
            """
            INSERT INTO transcripts
                (id, organisation_id, meeting_id, raw_text, language, version, source)
            VALUES (?, ?, ?, 'Deliberately supplied transcript.', 'en-AU', 2, 'manual')
            """,
            (transcript_id, organisation_id, meeting_id),
        )
        connection.commit()

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW
        assert connection.execute("SELECT transcript_id, version, raw_text FROM transcript_versions").fetchone() == (
            transcript_id,
            2,
            "Deliberately supplied transcript.",
        )
        with pytest.raises(IntegrityError):
            connection.execute("UPDATE transcript_versions SET raw_text = 'Overwritten history'")

    command.downgrade(configuration, "0024_visual_evidence")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert (
            not {
                "recording_sessions",
                "recording_chunks",
                "recording_consents",
                "recording_usage_counters",
                "transcript_versions",
                "transcript_segments",
            }
            & tables
        )
        assert connection.execute("SELECT source FROM transcripts").fetchone() == ("manual",)

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT count(*) FROM transcript_versions").fetchone() == (1,)
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_face_to_face_companion_marker_migration_is_immutable_and_reupgrades_cleanly(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "face-to-face-companion-migration.db"
    monkeypatch.setenv(  # type: ignore[attr-defined]
        "DATABASE_URL",
        f"sqlite+aiosqlite:///{database_path}",
    )
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0025_recording_transcription")
    organisation_id = uuid.uuid4().hex
    user_id = uuid.uuid4().hex
    interaction_id = uuid.uuid4().hex
    marker_id = uuid.uuid4().hex

    with connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Marker tenant', ?)",
            (organisation_id, f"marker-{organisation_id}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Marker user')",
            (user_id, f"marker-user-{user_id}", f"{user_id}@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        connection.execute(
            """
            INSERT INTO interactions
                (id, organisation_id, interaction_type, lifecycle_status, title,
                 creation_origin, created_by_user_id)
            VALUES (?, ?, 'face_to_face_meeting', 'in_progress', 'Marker interaction', 'manual', ?)
            """,
            (interaction_id, organisation_id, user_id),
        )
        connection.commit()

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            """
            INSERT INTO interaction_markers
                (id, organisation_id, interaction_id, created_by_user_id,
                 marker_type, recording_offset_ms, idempotency_key)
            VALUES (?, ?, ?, ?, 'buying_signal', 12000, 'marker-key')
            """,
            (marker_id, organisation_id, interaction_id, user_id),
        )
        with pytest.raises(IntegrityError, match="immutable"):
            connection.execute(
                "UPDATE interaction_markers SET marker_type = 'risk' WHERE id = ?",
                (marker_id,),
            )
        connection.execute(
            "UPDATE interaction_markers SET deleted_at = CURRENT_TIMESTAMP WHERE id = ?",
            (marker_id,),
        )
        with pytest.raises(IntegrityError, match="immutable"):
            connection.execute(
                "UPDATE interaction_markers SET deleted_at = NULL WHERE id = ?",
                (marker_id,),
            )

    command.downgrade(configuration, "0025_recording_transcription")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "interaction_markers" not in tables

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT count(*) FROM interaction_markers").fetchone() == (0,)
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_phone_call_migration_backfills_provenance_and_downgrades_cleanly(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "phone-call-intelligence-migration.db"
    monkeypatch.setenv(  # type: ignore[attr-defined]
        "DATABASE_URL",
        f"sqlite+aiosqlite:///{database_path}",
    )
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0026_face_to_face_companion")
    organisation_id = uuid.uuid4().hex
    user_id = uuid.uuid4().hex
    interaction_id = uuid.uuid4().hex
    capture_id = uuid.uuid4().hex
    evidence_id = uuid.uuid4().hex
    recording_id = uuid.uuid4().hex

    with connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Phone tenant', ?)",
            (organisation_id, f"phone-{organisation_id}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Caller')",
            (user_id, f"caller-{user_id}", f"{user_id}@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        connection.execute(
            """
            INSERT INTO interactions
                (id, organisation_id, interaction_type, lifecycle_status, title,
                 creation_origin, created_by_user_id)
            VALUES (?, ?, 'phone_call', 'completed', 'Commercial call', 'manual', ?)
            """,
            (interaction_id, organisation_id, user_id),
        )
        connection.execute(
            """
            INSERT INTO capture_sessions
                (id, organisation_id, interaction_id, capture_type, status, started_by_user_id)
            VALUES (?, ?, ?, 'uploaded_recording', 'completed', ?)
            """,
            (capture_id, organisation_id, interaction_id, user_id),
        )
        connection.execute(
            """
            INSERT INTO evidence
                (id, organisation_id, interaction_id, capture_session_id, evidence_type,
                 origin_class, support_class, validation_state, captured_by_user_id)
            VALUES (?, ?, ?, ?, 'recording', 'imported_external', 'direct', 'unreviewed', ?)
            """,
            (evidence_id, organisation_id, interaction_id, capture_id, user_id),
        )
        connection.execute(
            """
            INSERT INTO recording_sessions
                (id, organisation_id, interaction_id, capture_session_id, source_evidence_id,
                 created_by_user_id, recording_type, expected_mime_type, idempotency_key,
                 session_expires_at, lifecycle_status, duration_seconds, transcription_attempts)
            VALUES (?, ?, ?, ?, ?, ?, 'imported_audio_recording', 'audio/webm',
                    'phone-migration-import', '2026-08-16 00:00:00', 'transcribing', 60, 1)
            """,
            (recording_id, organisation_id, interaction_id, capture_id, evidence_id, user_id),
        )
        connection.commit()

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute(
            "SELECT call_direction FROM interactions WHERE id = ?",
            (interaction_id,),
        ).fetchone() == ("unknown",)
        assert connection.execute(
            "SELECT recording_source FROM recording_sessions WHERE id = ?",
            (recording_id,),
        ).fetchone() == ("user_uploaded_recording",)
        with pytest.raises(IntegrityError):
            connection.execute(
                "UPDATE interactions SET interaction_type = 'manual_interaction' WHERE id = ?",
                (interaction_id,),
            )

    with pytest.raises(RuntimeError, match="transcription still needs recovery"):
        command.downgrade(configuration, "0078_private_note_draft_sources")
    with connect(database_path) as connection:
        assert connection.execute(
            "SELECT lifecycle_status, transcription_claim_expires_at FROM recording_sessions WHERE id = ?",
            (recording_id,),
        ).fetchone() == ("transcribing", None)
        connection.execute("UPDATE recording_sessions SET lifecycle_status = 'failed' WHERE id = ?", (recording_id,))

    command.downgrade(configuration, "0026_face_to_face_companion")
    with connect(database_path) as connection:
        interaction_columns = {row[1] for row in connection.execute("PRAGMA table_info(interactions)")}
        recording_columns = {row[1] for row in connection.execute("PRAGMA table_info(recording_sessions)")}
        candidate_columns = {row[1] for row in connection.execute("PRAGMA table_info(candidate_evidence)")}
        assert not {"contact_id", "call_direction", "call_outcome"} & interaction_columns
        assert "recording_source" not in recording_columns
        assert "conflict_state" not in candidate_columns
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0026_face_to_face_companion",
        )

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute(
            "SELECT call_direction FROM interactions WHERE id = ?",
            (interaction_id,),
        ).fetchone() == ("unknown",)
        assert connection.execute(
            "SELECT recording_source FROM recording_sessions WHERE id = ?",
            (recording_id,),
        ).fetchone() == ("user_uploaded_recording",)


def test_postgresql_worker_migration_downgrade_and_reupgrade() -> None:
    database_url = os.getenv("DATABASE_URL", "")
    if not database_url.startswith(("postgresql", "postgres")):
        pytest.skip("A PostgreSQL DATABASE_URL is required for migration integration tests.")

    configuration = Config("alembic.ini")

    async def inspect_worker_schema(expected_present: bool) -> None:
        engine = create_async_engine(database_url)
        try:
            async with engine.connect() as connection:
                columns = set(
                    await connection.scalars(
                        text(
                            """
                            SELECT column_name
                            FROM information_schema.columns
                            WHERE table_schema = 'public'
                                AND table_name = 'ai_jobs'
                            """
                        )
                    )
                )
                function_present = bool(
                    await connection.scalar(
                        text(
                            """
                            SELECT count(*)
                            FROM pg_proc
                            WHERE proname =
                                'revenueos_ai_worker_eligible_organisations'
                            """
                        )
                    )
                )
                version = await connection.scalar(text("SELECT version_num FROM alembic_version"))
                if expected_present:
                    assert {"worker_id", "heartbeat_at"}.issubset(columns)
                    assert function_present is True
                    assert version == MIGRATION_HEAD
                else:
                    assert not {"worker_id", "heartbeat_at"} & columns
                    assert function_present is False
                    assert version == "0005_ai_domain_services"
        finally:
            await engine.dispose()

    try:
        command.downgrade(configuration, "0005_ai_domain_services")
        asyncio.run(inspect_worker_schema(False))
    finally:
        command.upgrade(configuration, "head")

    asyncio.run(inspect_worker_schema(True))
    command.check(configuration)


def test_create_studio_migration_downgrades_and_reupgrades(tmp_path: Path, monkeypatch: object) -> None:
    database_path = tmp_path / "create-studio-migration.db"
    database_url = f"sqlite+aiosqlite:///{database_path}"
    monkeypatch.setenv("DATABASE_URL", database_url)  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    create_tables = {
        "create_usage_counters",
        "create_templates",
        "create_template_versions",
        "create_template_slides",
        "create_approved_content_items",
        "create_presentations",
        "create_presentation_versions",
        "create_download_grants",
    }

    command.upgrade(configuration, "0040_event_intelligence")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert create_tables.isdisjoint(tables)

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert create_tables.issubset(tables)
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW
        template_version_columns = {
            row[1]: row for row in connection.execute("PRAGMA table_info(create_template_versions)").fetchall()
        }
        assert {
            "compatibility_state",
            "compatibility_details_json",
            "validation_profile_version",
            "validated_at",
        }.issubset(template_version_columns)
        assert template_version_columns["compatibility_state"][4] == "'needs_attention'"
        presentation_version_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(create_presentation_versions)").fetchall()
        }
        assert {"validation_profile_version", "validated_at"}.issubset(presentation_version_columns)
        grant_indexes = {row[1] for row in connection.execute("PRAGMA index_list(create_download_grants)").fetchall()}
        assert {
            "ix_create_download_grants_org_expiry",
            "ix_create_download_grants_org_version",
        }.issubset(grant_indexes)
        grant_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'create_download_grants'"
        ).fetchone()[0]
        assert "UNIQUE (token_hash)" in grant_sql
        assert "approval_fingerprint" in grant_sql
        entitlement_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'organisation_module_entitlements'"
        ).fetchone()[0]
        assert "'create'" in entitlement_sql

    command.downgrade(configuration, "0040_event_intelligence")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert create_tables.isdisjoint(tables)

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_roi_business_case_migration_downgrades_and_reupgrades(tmp_path: Path, monkeypatch: object) -> None:
    database_path = tmp_path / "roi-business-case-migration.db"
    database_url = f"sqlite+aiosqlite:///{database_path}"
    monkeypatch.setenv("DATABASE_URL", database_url)  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    roi_tables = {
        "create_value_models",
        "create_value_model_versions",
        "create_business_cases",
        "create_business_case_versions",
    }

    command.upgrade(configuration, "0041_create_studio")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert roi_tables.isdisjoint(tables)

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert roi_tables.issubset(tables)
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW
        model_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(create_value_model_versions)").fetchall()
        }
        case_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(create_business_case_versions)").fetchall()
        }
        assert {"definition_json", "canonical_ast_json", "formula_engine_version", "fingerprint"}.issubset(
            model_columns
        )
        assert {"inputs_json", "scenarios_json", "lineage_json", "calculation_fingerprint"}.issubset(case_columns)

    command.downgrade(configuration, "0041_create_studio")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert roi_tables.isdisjoint(tables)

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_native_pipeline_migration_preserves_legacy_state_and_marks_timing_baseline(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "native-pipeline-migration.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0043_native_crm")
    organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    company_id = str(uuid.uuid4())
    opportunity_id = str(uuid.uuid4())
    with connect(database_path) as connection:
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Pipeline migration', ?)",
            (organisation_id, f"pipeline-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Migration user')",
            (user_id, f"user-{user_id}", "pipeline-migration@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO companies (id, organisation_id, owner_user_id, name, status) "
            "VALUES (?, ?, ?, 'Migration account', 'active')",
            (company_id, organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO opportunities "
            "(id, organisation_id, company_id, owner_user_id, name, stage, status) "
            "VALUES (?, ?, ?, ?, 'Legacy proposal', 'proposal', 'open')",
            (opportunity_id, organisation_id, company_id, user_id),
        )
        connection.commit()

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        current = connection.execute(
            "SELECT pipeline_id, pipeline_stage_id, stage, status, stage_entered_at, "
            "stage_tracking_started_at FROM opportunities WHERE id = ?",
            (opportunity_id,),
        ).fetchone()
        assert current[0] is not None
        assert current[1] is not None
        assert current[2:5] == ("proposal", "open", None)
        assert current[5] is not None
        baseline = connection.execute(
            "SELECT from_stage_id, to_stage_name, source, is_baseline, previous_stage_entered_at "
            "FROM opportunity_stage_events WHERE opportunity_id = ?",
            (opportunity_id,),
        ).fetchone()
        assert baseline == (None, "Proposal", "migration_baseline", 1, None)
        assert connection.execute(
            "SELECT count(*) FROM sales_pipelines WHERE organisation_id = ? AND is_default = 1",
            (organisation_id,),
        ).fetchone() == (1,)

    command.downgrade(configuration, "0043_native_crm")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "sales_pipelines" not in tables
        assert connection.execute(
            "SELECT stage, status FROM opportunities WHERE id = ?", (opportunity_id,)
        ).fetchone() == (
            "proposal",
            "open",
        )

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute(
            "SELECT count(*) FROM opportunity_stage_events WHERE opportunity_id = ? AND is_baseline = 1",
            (opportunity_id,),
        ).fetchone() == (1,)


def test_real_data_operations_migration_is_reversible_and_history_is_immutable(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "real-data-operations-migration.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    real_data_tables = {
        "operator_provisioning_events",
        "crm_import_batches",
        "crm_import_rows",
        "crm_record_merges",
    }
    command.upgrade(configuration, "0049_create_trust")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert real_data_tables.isdisjoint(tables)

    command.upgrade(configuration, "head")
    organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    event_id = str(uuid.uuid4())
    merge_id = str(uuid.uuid4())
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert real_data_tables.issubset(tables)
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Real data migration', ?)",
            (organisation_id, f"real-data-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Operator')",
            (user_id, f"user-{user_id}", f"{user_id[:8]}@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO operator_provisioning_events "
            "(id, organisation_id, action, idempotency_key_hash, subject_user_id, operator_reference) "
            "VALUES (?, ?, 'organisation_provisioned', ?, ?, 'migration-test')",
            (event_id, organisation_id, "a" * 64, user_id),
        )
        connection.execute(
            "INSERT INTO crm_record_merges "
            "(id, organisation_id, entity_type, source_entity_id, survivor_entity_id, preview_fingerprint, "
            "idempotency_key_hash, field_selection_json, merged_by_user_id) "
            "VALUES (?, ?, 'account', ?, ?, ?, ?, '{}', ?)",
            (merge_id, organisation_id, str(uuid.uuid4()), str(uuid.uuid4()), "b" * 64, "c" * 64, user_id),
        )
        connection.commit()
        with pytest.raises(IntegrityError):
            connection.execute(
                "UPDATE operator_provisioning_events SET operator_reference = 'tampered' WHERE id = ?",
                (event_id,),
            )
        connection.rollback()
        with pytest.raises(IntegrityError):
            connection.execute(
                "UPDATE crm_record_merges SET survivor_entity_id = ? WHERE id = ?",
                (str(uuid.uuid4()), merge_id),
            )
        connection.rollback()

    command.downgrade(configuration, "0049_create_trust")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert real_data_tables.isdisjoint(tables)

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_selling_profile_migration_is_tenant_safe_versioned_and_reversible(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "selling-profile-migration.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0050_real_data_operations")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"selling_profiles", "selling_profile_revisions"}.isdisjoint(tables)

    command.upgrade(configuration, "head")
    organisation_id = str(uuid.uuid4())
    other_organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    other_user_id = str(uuid.uuid4())
    profile_id = str(uuid.uuid4())
    revision_id = str(uuid.uuid4())
    with connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"selling_profiles", "selling_profile_revisions"}.issubset(tables)
        indexes = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'selling_profile_revisions'"
            )
        }
        assert {
            "uq_selling_profile_revisions_draft",
            "uq_selling_profile_revisions_approved",
            "ix_selling_profile_revisions_org_history",
        }.issubset(indexes)
        connection.executemany(
            "INSERT INTO organisations (id, name, slug) VALUES (?, ?, ?)",
            [
                (organisation_id, "Profile migration", f"profile-{organisation_id[:8]}"),
                (other_organisation_id, "Other profile migration", f"other-{other_organisation_id[:8]}"),
            ],
        )
        connection.executemany(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, ?)",
            [
                (user_id, f"user-{user_id}", f"{user_id[:8]}@example.test", "Profile administrator"),
                (
                    other_user_id,
                    f"user-{other_user_id}",
                    f"{other_user_id[:8]}@example.test",
                    "Other administrator",
                ),
            ],
        )
        connection.executemany(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            [(organisation_id, user_id), (other_organisation_id, other_user_id)],
        )
        connection.execute(
            "INSERT INTO selling_profiles (id, organisation_id, created_by_user_id) VALUES (?, ?, ?)",
            (profile_id, organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO selling_profile_revisions "
            "(id, organisation_id, profile_id, revision_number, state, lock_version, content_json, "
            "content_fingerprint, created_by_user_id, approved_by_user_id, approved_at, idempotency_key) "
            "VALUES (?, ?, ?, 1, 'approved', 1, ?, ?, ?, ?, CURRENT_TIMESTAMP, 'migration-profile-revision')",
            (
                revision_id,
                organisation_id,
                profile_id,
                '{"companyDescription":"Approved context","offerings":[{"name":"Offer","description":"Detail"}]}',
                "a" * 64,
                user_id,
                user_id,
            ),
        )
        connection.commit()
        with pytest.raises(IntegrityError):
            connection.execute(
                "UPDATE selling_profile_revisions SET content_fingerprint = ? WHERE id = ?",
                ("b" * 64, revision_id),
            )
        connection.rollback()
        with pytest.raises(IntegrityError):
            connection.execute(
                "INSERT INTO selling_profile_revisions "
                "(id, organisation_id, profile_id, revision_number, state, lock_version, content_json, "
                "content_fingerprint, created_by_user_id, idempotency_key) "
                "VALUES (?, ?, ?, 2, 'draft', 1, '{}', ?, ?, 'cross-tenant-profile')",
                (str(uuid.uuid4()), other_organisation_id, profile_id, "c" * 64, other_user_id),
            )
        connection.rollback()
        connection.execute(
            "UPDATE selling_profile_revisions SET state = 'retired', retired_at = CURRENT_TIMESTAMP WHERE id = ?",
            (revision_id,),
        )
        connection.commit()
        with pytest.raises(IntegrityError):
            connection.execute(
                "UPDATE selling_profile_revisions SET retired_at = datetime(retired_at, '+1 second') WHERE id = ?",
                (revision_id,),
            )
        connection.rollback()

    command.downgrade(configuration, "0050_real_data_operations")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"selling_profiles", "selling_profile_revisions"}.isdisjoint(tables)
    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_commercial_migration_seeds_versions_backfills_add_ons_and_is_reversible(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "commercial-plans-migration.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0051_selling_profile")
    organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    with connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Commercial migration', ?)",
            (organisation_id, f"commercial-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Owner')",
            (user_id, f"user-{user_id}", f"{user_id[:8]}@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO organisation_module_entitlements "
            "(organisation_id, module_key, enabled, source, configured_by_user_id) "
            "VALUES (?, 'create', 1, 'manual_private_beta', ?)",
            (organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO organisation_module_entitlements "
            "(organisation_id, module_key, enabled, source, configured_by_user_id) "
            "VALUES (?, 'crm', 1, 'manual_private_beta', ?)",
            (organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO organisation_crm_settings "
            "(organisation_id, mode, external_provider, configured_by_user_id) "
            "VALUES (?, 'native', NULL, ?)",
            (organisation_id, user_id),
        )
        connection.commit()

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW
        catalogue = connection.execute(
            "SELECT code, monthly_price_amount, annual_price_amount, currency, included_user_limit, modules_json "
            "FROM commercial_plan_versions ORDER BY code"
        ).fetchall()
        assert [
            (code, monthly, annual, currency, limit, json.loads(modules))
            for code, monthly, annual, currency, limit, modules in catalogue
        ] == [
            ("complete", 500, 5000, "AUD", 15, ["core", "prospect", "engage", "create", "crm"]),
            ("core", 200, 2000, "AUD", 5, ["core"]),
            ("enterprise", None, None, "AUD", None, ["core", "prospect", "engage", "create", "crm"]),
            ("growth", 350, 3500, "AUD", 10, ["core", "prospect", "engage"]),
        ]
        state = connection.execute(
            "SELECT plan.code, state.status, state.add_on_modules_json, state.lock_version "
            "FROM organisation_commercial_states state "
            "JOIN commercial_plan_versions plan ON plan.id = state.plan_version_id "
            "WHERE state.organisation_id = ?",
            (organisation_id,),
        ).fetchone()
        assert state is not None
        assert (state[0], state[1], json.loads(state[2]), state[3]) == ("core", "active", ["create"], 1)
        malformed_organisation_id = str(uuid.uuid4())
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Malformed commercial state', ?)",
            (malformed_organisation_id, f"malformed-{malformed_organisation_id[:8]}"),
        )
        connection.commit()
        with pytest.raises(IntegrityError):
            connection.execute(
                "INSERT INTO organisation_commercial_states "
                "(organisation_id, plan_version_id, status, billing_interval, add_on_modules_json, "
                "effective_at, source, actor_reference, reason) "
                "SELECT ?, id, 'trial', NULL, '[]', ?, 'manual_support', 'constraint-test', "
                "'Synthetic malformed state must fail.' "
                "FROM commercial_plan_versions WHERE code = 'complete'",
                (malformed_organisation_id, "2032-04-05T06:30:00+00:00"),
            )
        connection.rollback()
        entitlements = connection.execute(
            "SELECT module_key, enabled, access_level, source FROM organisation_module_entitlements "
            "WHERE organisation_id = ? ORDER BY module_key",
            (organisation_id,),
        ).fetchall()
        assert entitlements == [
            ("core", 1, "write", "commercial_plan"),
            ("create", 1, "write", "add_on"),
            ("crm", 0, "none", "commercial_plan"),
        ]
        assert connection.execute(
            "SELECT count(*) FROM commercial_state_events WHERE organisation_id = ?",
            (organisation_id,),
        ).fetchone() == (1,)
        with pytest.raises(IntegrityError):
            connection.execute("UPDATE commercial_plan_versions SET display_name = 'Changed' WHERE code = 'core'")
        connection.rollback()
        with pytest.raises(IntegrityError):
            connection.execute(
                "INSERT INTO commercial_plan_versions "
                "(id, code, version, display_name, monthly_price_amount, annual_price_amount, currency, "
                "included_user_limit, modules_json, effective_from, status) "
                "VALUES (?, 'core', 2, 'Forged', 1, 1, 'AUD', 5, '[\"core\"]', ?, 'active')",
                (str(uuid.uuid4()), "2026-09-04T00:00:00+00:00"),
            )
        connection.rollback()
        with pytest.raises(IntegrityError):
            connection.execute(
                "DELETE FROM commercial_state_events WHERE organisation_id = ?",
                (organisation_id,),
            )
        connection.rollback()

    command.downgrade(configuration, "0051_selling_profile")
    with connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {
            "commercial_plan_versions",
            "organisation_commercial_states",
            "commercial_state_events",
        }.isdisjoint(tables)
        assert connection.execute(
            "SELECT module_key, enabled, source FROM organisation_module_entitlements "
            "WHERE organisation_id = ? ORDER BY module_key",
            (organisation_id,),
        ).fetchall() == [
            ("create", 1, "manual_private_beta"),
            ("crm", 1, "manual_private_beta"),
        ]

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW


def test_conversation_core_migration_preserves_meddicc_setting_on_rollback(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    database_path = tmp_path / "conversation-core-migration.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database_path}")  # type: ignore[attr-defined]
    configuration = Config("alembic.ini")
    command.upgrade(configuration, "0066_conversation_core")
    organisation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    company_id = str(uuid.uuid4())
    website_source_id = str(uuid.uuid4())
    text_source_id = str(uuid.uuid4())
    with connect(database_path) as connection:
        connection.execute(
            "INSERT INTO organisations (id, name, slug) VALUES (?, 'Conversation core', ?)",
            (organisation_id, f"conversation-{organisation_id[:8]}"),
        )
        connection.execute(
            "INSERT INTO users (id, external_auth_id, email, display_name) VALUES (?, ?, ?, 'Owner')",
            (user_id, f"user-{user_id}", f"{user_id[:8]}@example.test"),
        )
        connection.execute(
            "INSERT INTO organisation_memberships (organisation_id, user_id, role) VALUES (?, ?, 'admin')",
            (organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO companies (id, organisation_id, name, status, owner_user_id) "
            "VALUES (?, ?, 'Legacy knowledge company', 'active', ?)",
            (company_id, organisation_id, user_id),
        )
        connection.execute(
            "INSERT INTO company_knowledge_sources "
            "(id, organisation_id, source_kind, label, website_url, source_text, content_fingerprint, "
            "processing_status, created_by_user_id, idempotency_key) "
            "VALUES (?, ?, 'website', 'Legacy site', 'https://legacy.example.test', NULL, ?, "
            "'saved_unprocessed', ?, 'legacy-site')",
            (website_source_id, organisation_id, "a" * 64, user_id),
        )
        connection.execute(
            "INSERT INTO company_knowledge_sources "
            "(id, organisation_id, source_kind, label, website_url, source_text, content_fingerprint, "
            "processing_status, created_by_user_id, idempotency_key) "
            "VALUES (?, ?, 'supporting_text', 'Legacy text', NULL, 'Legacy approved context', ?, "
            "'ready_for_review', ?, 'legacy-text')",
            (text_source_id, organisation_id, "b" * 64, user_id),
        )
        connection.commit()

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW
        workspace_columns = {row[1] for row in connection.execute("PRAGMA table_info(conversation_user_workspaces)")}
        assert "live_notes" in workspace_columns
        assignment_columns = {
            row[1]: row for row in connection.execute("PRAGMA table_info(conversation_thread_assignments)")
        }
        assert assignment_columns["thread_id"][3] == 0
        assert connection.execute(
            "SELECT processing_status FROM company_knowledge_sources WHERE id = ?",
            (website_source_id,),
        ).fetchone() == ("queued",)
        assert connection.execute(
            "SELECT count(*) FROM company_knowledge_ingestion_jobs WHERE source_id = ? AND status = 'pending'",
            (website_source_id,),
        ).fetchone() == (1,)
        assert connection.execute(
            "SELECT summary_text FROM company_knowledge_sources WHERE id = ?",
            (text_source_id,),
        ).fetchone() == ("Legacy approved context",)
        connection.execute(
            "INSERT INTO organisation_methodology_settings "
            "(organisation_id, selection, updated_by_user_id) VALUES (?, 'meddicc', ?)",
            (organisation_id, user_id),
        )
        connection.commit()

    command.downgrade(configuration, "0065_campaign_trigger_guard")
    with connect(database_path) as connection:
        assert connection.execute(
            "SELECT selection FROM organisation_methodology_settings WHERE organisation_id = ?",
            (organisation_id,),
        ).fetchone() == ("meddic",)
        remaining_tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "company_knowledge_sources" not in remaining_tables
        assert "company_knowledge_ingestion_jobs" not in remaining_tables
        assert "conversation_user_workspaces" not in remaining_tables
        assert "conversation_delivery_preferences" not in remaining_tables
        assert "conversation_briefing_outbox" not in remaining_tables
        assert "conversation_threads" not in remaining_tables
        assert "conversation_thread_assignments" not in remaining_tables
        assert "conversation_thread_audit_events" not in remaining_tables

    command.upgrade(configuration, "head")
    with connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == MIGRATION_HEAD_ROW
