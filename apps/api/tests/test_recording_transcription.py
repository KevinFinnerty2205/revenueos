from __future__ import annotations

import asyncio
import hashlib
import logging
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from revenueos import recording_worker
from revenueos.ai_mock_provider import DeterministicMockAIProvider
from revenueos.ai_provider_contracts import (
    AIDebriefEvidenceProviderInput,
    AIDebriefQuestionProviderInput,
    ProviderRequest,
    ProviderResponse,
)
from revenueos.auth import get_current_user
from revenueos.config import Settings
from revenueos.debrief_contracts import AI_DEBRIEF_EVIDENCE_REQUEST_TYPE, AI_DEBRIEF_QUESTION_REQUEST_TYPE
from revenueos.errors import PublicAPIError
from revenueos.main import create_app
from revenueos.models import (
    AIJob,
    AIUsageCounter,
    BetaSystemEvent,
    ConversationDraftGeneration,
    LiveInteractionSession,
    ProvisionalSignal,
    RecordingChunk,
    RecordingConsent,
    RecordingSession,
    RecordingUsageCounter,
    Transcript,
    TranscriptSegment,
    TranscriptVersion,
)
from revenueos.post_conversation_drafts import DraftOwnerScope, PostConversationDraftWorkerService
from revenueos.recording_contracts import RecordingTranscriptionResult
from revenueos.recording_lifecycle import transition_recording
from revenueos.recording_maintenance import reconcile_recording_storage
from revenueos.recording_storage import PrivateObjectStorageError, create_recording_storage
from revenueos.recording_worker import ClaimedRecording, RecordingChunkSource, RecordingWorkerService
from revenueos.transcription_provider import (
    DeterministicMockTranscriptionProvider,
    OpenAITranscriptionProvider,
    TranscriptionRejectedError,
    TranscriptionTimeoutError,
    TranscriptionTransientError,
    execute_recording_transcription,
)
from revenueos.visual_storage import LocalVisualStorage

from .conftest import PRIMARY_ORGANISATION_ID, PRIMARY_USER_ID, TEST_DB_URL, TEST_VISUAL_STORAGE
from .test_business_api import create_company, create_opportunity
from .test_interaction_api import create_interaction
from .test_meeting_api import cast_auth_dependency, create_meeting, secondary_user


def recording_settings(**overrides: object) -> Settings:
    return Settings(
        environment="test",
        auth_mode="mock",
        mock_auth_enabled=True,
        database_url=TEST_DB_URL,
        log_level="WARNING",
        cors_origins="http://localhost:3000",
        visual_storage_directory=str(TEST_VISUAL_STORAGE),
        feature_recording_capture_enabled=True,
        feature_transcription_enabled=True,
        **overrides,
    )


@pytest.fixture
def recording_app() -> FastAPI:
    return create_app(recording_settings())


@pytest.fixture
def recording_client(recording_app: FastAPI) -> Iterator[TestClient]:
    with TestClient(recording_app) as client:
        yield client


def _recording_payload(key: str = "recording-session-1") -> dict[str, object]:
    return {
        "recordingType": "live_audio_recording",
        "expectedMimeType": "audio/webm;codecs=opus",
        "language": "en-AU",
        "noticeVersion": 1,
        "consentMethod": "participant_notice_confirmed",
        "userAttestedAuthority": True,
        "idempotencyKey": key,
    }


def _create_recording(
    client: TestClient, interaction_id: str, *, key: str = "recording-session-1"
) -> dict[str, object]:
    response = client.post(
        f"/api/v1/interactions/{interaction_id}/recordings",
        json=_recording_payload(key),
    )
    assert response.status_code == 201, response.text
    return response.json()


def _start(client: TestClient, interaction_id: str, recording_id: str) -> None:
    response = client.post(
        f"/api/v1/interactions/{interaction_id}/recordings/{recording_id}/start",
        json={"idempotencyKey": "start-recording"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["lifecycleStatus"] == "recording"


def _stop(client: TestClient, interaction_id: str, recording_id: str, *, duration_seconds: int = 90) -> None:
    response = client.post(
        f"/api/v1/interactions/{interaction_id}/recordings/{recording_id}/stop",
        json={"durationSeconds": duration_seconds, "idempotencyKey": "stop-recording"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["lifecycleStatus"] == "uploading"


def _upload_chunk(
    client: TestClient,
    interaction_id: str,
    recording_id: str,
    sequence_number: int,
    content: bytes,
) -> dict[str, object]:
    checksum = hashlib.sha256(content).hexdigest()
    created = client.post(
        f"/api/v1/interactions/{interaction_id}/recordings/{recording_id}/chunks",
        json={
            "sequenceNumber": sequence_number,
            "byteSize": len(content),
            "checksumSha256": checksum,
            "idempotencyKey": f"chunk-{sequence_number}",
        },
    )
    assert created.status_code == 201, created.text
    chunk = created.json()
    uploaded = client.put(
        chunk["uploadUrl"],
        content=content,
        headers={"Content-Type": "audio/webm"},
    )
    assert uploaded.status_code == 204, uploaded.text
    completed = client.post(
        f"/api/v1/interactions/{interaction_id}/recordings/{recording_id}/chunks/{chunk['id']}/complete",
        json={"checksumSha256": checksum, "idempotencyKey": f"complete-{sequence_number}"},
    )
    assert completed.status_code == 200, completed.text
    return completed.json()


def _finalize(
    client: TestClient,
    interaction_id: str,
    recording_id: str,
    *,
    last_sequence_number: int,
    duration_seconds: int = 90,
) -> object:
    return client.post(
        f"/api/v1/interactions/{interaction_id}/recordings/{recording_id}/finalize",
        json={
            "lastSequenceNumber": last_sequence_number,
            "durationSeconds": duration_seconds,
            "finalMimeType": "audio/webm",
            "idempotencyKey": "finalize-recording",
        },
    )


def test_recording_feature_is_server_authoritative_and_consent_is_required(client: TestClient) -> None:
    meeting = create_meeting(client, title="Recording disabled meeting")
    interaction_id = str(meeting["interactionId"])
    assert (
        client.post(
            f"/api/v1/interactions/{interaction_id}/recordings",
            json=_recording_payload(),
        ).status_code
        == 404
    )


def test_recording_creation_is_consent_gated_idempotent_and_tenant_scoped(
    recording_client: TestClient,
    recording_app: FastAPI,
) -> None:
    meeting = create_meeting(recording_client, title="Consent-safe meeting")
    interaction_id = str(meeting["interactionId"])
    missing_authority = _recording_payload()
    missing_authority["userAttestedAuthority"] = False
    assert (
        recording_client.post(
            f"/api/v1/interactions/{interaction_id}/recordings",
            json=missing_authority,
        ).status_code
        == 422
    )

    created = _create_recording(recording_client, interaction_id)
    repeated = _create_recording(recording_client, interaction_id)
    assert repeated["id"] == created["id"]
    duplicate_tab = recording_client.post(
        f"/api/v1/interactions/{interaction_id}/recordings",
        json=_recording_payload("recording-session-second-tab"),
    )
    assert duplicate_tab.status_code == 409
    assert duplicate_tab.json()["code"] == "recording_already_active"
    assert created["expectedMimeType"] == "audio/webm"
    assert created["consentState"] == "acknowledged"
    assert "transcriptionRequestId" not in created

    recording_app.dependency_overrides[get_current_user] = cast_auth_dependency(secondary_user())
    hidden = recording_client.get(f"/api/v1/interactions/{interaction_id}/recordings/{created['id']}")
    assert hidden.status_code == 404
    recording_app.dependency_overrides.clear()


@pytest.mark.parametrize("completion_path", ["conversation", "interaction_edit", "meeting_edit"])
def test_interaction_completion_waits_for_live_capture_but_allows_stopped_upload(
    recording_client: TestClient,
    completion_path: str,
) -> None:
    meeting = create_meeting(recording_client, title="Live recording at completion")
    interaction_id = str(meeting["interactionId"])
    interaction_path = f"/api/v1/interactions/{interaction_id}"
    meeting_path = f"/api/v1/meetings/{meeting['id']}"
    started = recording_client.post(f"{interaction_path}/start", json={"actualStartAt": "2026-08-01T10:00:00+10:00"})
    assert started.status_code == 200, started.text
    recording_id = str(_create_recording(recording_client, interaction_id)["id"])
    _start(recording_client, interaction_id, recording_id)
    _start(recording_client, interaction_id, recording_id)

    def end_conversation() -> Response:
        if completion_path == "interaction_edit":
            return recording_client.patch(interaction_path, json={"lifecycleStatus": "completed"})
        if completion_path == "meeting_edit":
            return recording_client.patch(meeting_path, json={"status": "completed"})
        return recording_client.post(f"{interaction_path}/complete", json={})

    blocked = end_conversation()
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "live_recording_in_progress"
    assert blocked.json()["message"] == (
        "Finish recording in its original tab or cancel the interrupted recording before ending this conversation."
    )
    unchanged = recording_client.get(interaction_path).json()
    assert unchanged["lifecycleStatus"] == "in_progress"
    assert unchanged["actualEndAt"] is None
    assert recording_client.get(meeting_path).json()["status"] == "scheduled"
    assert (
        recording_client.get(f"{interaction_path}/recordings/{recording_id}").json()["lifecycleStatus"] == "recording"
    )

    _stop(recording_client, interaction_id, recording_id)
    ended = end_conversation()
    assert ended.status_code == 200, ended.text
    assert recording_client.get(interaction_path).json()["lifecycleStatus"] == "completed"
    assert recording_client.get(meeting_path).json()["status"] == "completed"
    _upload_chunk(recording_client, interaction_id, recording_id, 0, b"\x1aE\xdf\xa3synthetic")
    finalized = _finalize(recording_client, interaction_id, recording_id, last_sequence_number=0)
    assert isinstance(finalized, Response)
    assert finalized.status_code == 200
    assert finalized.json()["lifecycleStatus"] == "uploaded"


@pytest.mark.parametrize("terminal_status", ["completed", "cancelled"])
def test_precreated_live_recording_cannot_start_after_interaction_ends(
    recording_client: TestClient,
    terminal_status: str,
) -> None:
    meeting = create_meeting(recording_client, title="Interaction ends before recording starts")
    interaction_id = str(meeting["interactionId"])
    path = f"/api/v1/interactions/{interaction_id}"
    recording_id = str(_create_recording(recording_client, interaction_id)["id"])
    recording_path = f"{path}/recordings/{recording_id}"
    if terminal_status == "completed":
        assert recording_client.post(f"{path}/complete", json={}).status_code == 200
    else:
        assert recording_client.patch(path, json={"lifecycleStatus": "cancelled"}).status_code == 200

    started = recording_client.post(f"{recording_path}/start", json={"idempotencyKey": "late-start"})
    assert started.status_code == 409
    assert started.json()["code"] == "interaction_not_recordable"
    assert recording_client.get(recording_path).json()["lifecycleStatus"] == "created"
    assert recording_client.get(path).json()["lifecycleStatus"] == terminal_status
    cancelled = recording_client.post(f"{recording_path}/cancel", json={"idempotencyKey": "cancel-interrupted"})
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["lifecycleStatus"] == "cancelled"


def test_expired_or_unrelated_live_recording_does_not_block_completion(recording_client: TestClient) -> None:
    first = create_meeting(recording_client, title="Recording that will expire")
    interaction_id = str(first["interactionId"])
    recording_id = str(_create_recording(recording_client, interaction_id)["id"])
    _start(recording_client, interaction_id, recording_id)

    unrelated = create_meeting(recording_client, title="Unrelated interaction")
    unrelated_path = f"/api/v1/interactions/{unrelated['interactionId']}"
    assert recording_client.post(f"{unrelated_path}/complete", json={}).status_code == 200

    async def expire_recording() -> None:
        engine = create_async_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as session, session.begin():
                await session.execute(
                    update(RecordingSession)
                    .where(
                        RecordingSession.organisation_id == PRIMARY_ORGANISATION_ID,
                        RecordingSession.interaction_id == UUID(interaction_id),
                        RecordingSession.id == UUID(recording_id),
                    )
                    .values(session_expires_at=datetime.now(UTC) - timedelta(minutes=1))
                )
        finally:
            await engine.dispose()

    asyncio.run(expire_recording())
    path = f"/api/v1/interactions/{interaction_id}"
    assert recording_client.post(f"{path}/complete", json={}).status_code == 200
    assert recording_client.get(f"{path}/recordings/{recording_id}").json()["lifecycleStatus"] == "recording"


def test_authorised_phone_recording_import_preserves_source_and_reuses_batch_transcription(
    recording_client: TestClient,
) -> None:
    company_id = str(create_company(recording_client, name="Imported call account")["id"])
    opportunity_id = str(create_opportunity(recording_client, company_id, name="Imported call opportunity")["id"])
    interaction = create_interaction(
        recording_client,
        title="Imported customer call",
        interaction_type="phone_call",
        company_id=company_id,
        opportunity_id=opportunity_id,
        call_direction="inbound",
    )
    interaction_id = str(interaction["id"])
    assert (
        recording_client.post(
            f"/api/v1/interactions/{interaction_id}/complete",
            json={"callOutcome": "connected"},
        ).status_code
        == 200
    )
    payload = {
        "recordingType": "imported_audio_recording",
        "recordingSource": "user_uploaded_recording",
        "expectedMimeType": "audio/webm",
        "language": "en-AU",
        "noticeVersion": 1,
        "consentMethod": "contractual_authority",
        "userAttestedAuthority": True,
        "idempotencyKey": "imported-call-1",
    }
    missing_source = {key: value for key, value in payload.items() if key != "recordingSource"}
    assert (
        recording_client.post(
            f"/api/v1/interactions/{interaction_id}/recordings",
            json=missing_source,
        ).status_code
        == 422
    )
    created = recording_client.post(
        f"/api/v1/interactions/{interaction_id}/recordings",
        json=payload,
    )
    assert created.status_code == 201, created.text
    recording = created.json()
    recording_id = str(recording["id"])
    assert recording["recordingSource"] == "user_uploaded_recording"
    repeated = recording_client.post(
        f"/api/v1/interactions/{interaction_id}/recordings",
        json=payload,
    )
    assert repeated.status_code == 201
    assert repeated.json()["id"] == recording_id

    started = recording_client.post(
        f"/api/v1/interactions/{interaction_id}/recordings/{recording_id}/start",
        json={"idempotencyKey": "start-imported-call"},
    )
    assert started.status_code == 200, started.text
    assert started.json()["lifecycleStatus"] == "uploading"
    audio = b"\x1aE\xdf\xa3MOCK_TRANSCRIPT:Customer confirmed the next step."
    _upload_chunk(recording_client, interaction_id, recording_id, 0, audio)
    finalised = _finalize(
        recording_client,
        interaction_id,
        recording_id,
        last_sequence_number=0,
        duration_seconds=45,
    )
    assert finalised.status_code == 200  # type: ignore[attr-defined]

    async def run_worker() -> None:
        engine = create_async_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            worker = RecordingWorkerService(factory, recording_settings())
            assert await worker.run_once() is True
        finally:
            await engine.dispose()

    asyncio.run(run_worker())
    transcription = recording_client.get(
        f"/api/v1/interactions/{interaction_id}/recordings/{recording_id}/transcription"
    )
    assert transcription.status_code == 200, transcription.text
    assert transcription.json()["source"] == "imported_audio"
    assert transcription.json()["text"] == "Customer confirmed the next step."


def test_live_recording_uploads_verified_chunks_before_stop_and_finalisation(
    recording_client: TestClient,
) -> None:
    interaction = create_interaction(
        recording_client, title="In-person live chunk upload", interaction_type="face_to_face_meeting"
    )
    interaction_id = str(interaction["id"])
    interaction_path = f"/api/v1/interactions/{interaction_id}"
    assert recording_client.post(f"{interaction_path}/start", json={}).status_code == 200
    recording_id = str(_create_recording(recording_client, interaction_id)["id"])
    recording_path = f"{interaction_path}/recordings/{recording_id}"
    audio = b"\x1aE\xdf\xa3MOCK_TRANSCRIPT:First chunk while recording."
    chunk_request = {
        "sequenceNumber": 0,
        "byteSize": len(audio),
        "checksumSha256": hashlib.sha256(audio).hexdigest(),
        "idempotencyKey": "chunk-before-start",
    }
    before_start = recording_client.post(f"{recording_path}/chunks", json=chunk_request)
    assert before_start.status_code == 409, before_start.text
    assert before_start.json()["code"] == "invalid_recording_state"

    _start(recording_client, interaction_id, recording_id)
    first = _upload_chunk(recording_client, interaction_id, recording_id, 0, audio)
    assert first["uploadState"] == "verified"
    assert first["checksumSha256"] == chunk_request["checksumSha256"]
    assert recording_client.get(recording_path).json()["lifecycleStatus"] == "recording"
    before_stop = _finalize(recording_client, interaction_id, recording_id, last_sequence_number=0)
    assert isinstance(before_stop, Response)
    assert before_stop.status_code == 409, before_stop.text
    assert before_stop.json()["code"] == "invalid_recording_state"

    _stop(recording_client, interaction_id, recording_id)
    tail = _upload_chunk(recording_client, interaction_id, recording_id, 1, b"Final chunk after stop.")
    assert tail["uploadState"] == "verified"
    finalised = _finalize(recording_client, interaction_id, recording_id, last_sequence_number=1)
    assert isinstance(finalised, Response)
    assert finalised.status_code == 200, finalised.text
    assert finalised.json()["lifecycleStatus"] == "uploaded"
    assert finalised.json()["chunkCount"] == 2
    assert finalised.json()["transcriptionStatus"] == "queued"

    after_finalisation = recording_client.post(
        f"{recording_path}/chunks",
        json={**chunk_request, "sequenceNumber": 2, "idempotencyKey": "chunk-after-finalise"},
    )
    assert after_finalisation.status_code == 409, after_finalisation.text
    assert after_finalisation.json()["code"] == "invalid_recording_state"
    receipt = recording_client.post(
        f"{recording_path}/chunks/{first['id']}/complete",
        json={"checksumSha256": first["checksumSha256"], "idempotencyKey": "complete-0"},
    )
    assert receipt.status_code == 200, receipt.text
    replayed = receipt.json()
    assert datetime.fromisoformat(replayed["uploadedAt"]).replace(tzinfo=UTC) == datetime.fromisoformat(
        str(first["uploadedAt"])
    ).replace(tzinfo=UTC)
    assert replayed == {**first, "uploadedAt": replayed["uploadedAt"]}


def test_cancelled_live_recording_rejects_a_pending_chunk_write(recording_client: TestClient) -> None:
    meeting = create_meeting(recording_client, title="Cancel recording with a pending chunk")
    interaction_id = str(meeting["interactionId"])
    recording_id = str(_create_recording(recording_client, interaction_id)["id"])
    recording_path = f"/api/v1/interactions/{interaction_id}/recordings/{recording_id}"
    _start(recording_client, interaction_id, recording_id)
    audio = b"\x1aE\xdf\xa3Synthetic recording chunk."
    checksum = hashlib.sha256(audio).hexdigest()
    registered = recording_client.post(
        f"{recording_path}/chunks",
        json={"sequenceNumber": 0, "byteSize": len(audio), "checksumSha256": checksum, "idempotencyKey": "pending"},
    )
    assert registered.status_code == 201, registered.text
    cancelled = recording_client.post(f"{recording_path}/cancel", json={"idempotencyKey": "cancel-before-chunk"})
    assert cancelled.status_code == 200, cancelled.text

    chunk = registered.json()
    uploaded = recording_client.put(chunk["uploadUrl"], content=audio, headers={"Content-Type": "audio/webm"})
    assert uploaded.status_code == 409, uploaded.text
    assert uploaded.json()["code"] == "invalid_recording_state"
    completed = recording_client.post(
        f"{recording_path}/chunks/{chunk['id']}/complete",
        json={"checksumSha256": checksum, "idempotencyKey": "complete-after-cancel"},
    )
    assert completed.status_code == 409, completed.text
    assert completed.json()["code"] == "invalid_recording_state"


def test_resumable_chunks_detect_gaps_tampering_and_duplicate_completion(
    recording_client: TestClient,
) -> None:
    meeting = create_meeting(recording_client, title="Resumable upload meeting")
    interaction_id = str(meeting["interactionId"])
    recording = _create_recording(recording_client, interaction_id)
    recording_id = str(recording["id"])
    _start(recording_client, interaction_id, recording_id)
    _stop(recording_client, interaction_id, recording_id)

    second = _upload_chunk(recording_client, interaction_id, recording_id, 1, b"second chunk")
    assert second["sequenceNumber"] == 1
    gap = _finalize(recording_client, interaction_id, recording_id, last_sequence_number=1)
    assert gap.status_code == 409  # type: ignore[attr-defined]
    assert gap.json()["code"] == "recording_chunks_incomplete"  # type: ignore[attr-defined]

    first_audio = b"\x1aE\xdf\xa3MOCK_TRANSCRIPT:Customer confirmed the pilot. "
    first = _upload_chunk(recording_client, interaction_id, recording_id, 0, first_audio)
    wrong_checksum = recording_client.post(
        f"/api/v1/interactions/{interaction_id}/recordings/{recording_id}/chunks/{first['id']}/complete",
        json={"checksumSha256": "0" * 64, "idempotencyKey": "wrong-checksum"},
    )
    assert wrong_checksum.status_code == 422
    duplicate = recording_client.post(
        f"/api/v1/interactions/{interaction_id}/recordings/{recording_id}/chunks/{first['id']}/complete",
        json={"checksumSha256": first["checksumSha256"], "idempotencyKey": "complete-0"},
    )
    assert duplicate.status_code == 200
    chunks = recording_client.get(f"/api/v1/interactions/{interaction_id}/recordings/{recording_id}/chunks").json()
    assert [item["sequenceNumber"] for item in chunks] == [0, 1]


def test_batch_worker_creates_one_traceable_version_and_ordered_segments_without_content_logs(
    recording_client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    meeting = create_meeting(
        recording_client,
        title="Recorded discovery",
        transcript={
            "rawText": "Earlier manually supplied transcript.",
            "language": "en-AU",
            "source": "manual",
        },
    )
    interaction_id = str(meeting["interactionId"])
    recording = _create_recording(recording_client, interaction_id, key="worker-recording")
    recording_id = str(recording["id"])
    _start(recording_client, interaction_id, recording_id)
    _stop(recording_client, interaction_id, recording_id, duration_seconds=120)
    secret_transcript = "Customer approved the pilot. Procurement starts Friday."
    audio = b"\x1aE\xdf\xa3MOCK_TRANSCRIPT:" + secret_transcript.encode()
    _upload_chunk(recording_client, interaction_id, recording_id, 0, audio)
    finalized = _finalize(
        recording_client,
        interaction_id,
        recording_id,
        last_sequence_number=0,
        duration_seconds=120,
    )
    assert finalized.status_code == 200  # type: ignore[attr-defined]
    assert finalized.json()["transcriptionStatus"] == "queued"  # type: ignore[attr-defined]
    duplicate = _finalize(
        recording_client,
        interaction_id,
        recording_id,
        last_sequence_number=0,
        duration_seconds=120,
    )
    assert duplicate.status_code == 200  # type: ignore[attr-defined]

    progressive_version_id = uuid4()

    async def run_worker() -> tuple[int, int, int, int, str, UUID, str, str]:
        engine = create_async_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as session, session.begin():
                session.add(
                    TranscriptVersion(
                        id=progressive_version_id,
                        organisation_id=PRIMARY_ORGANISATION_ID,
                        interaction_id=UUID(interaction_id),
                        meeting_id=UUID(str(meeting["id"])),
                        recording_session_id=UUID(recording_id),
                        version=1,
                        raw_text="Provisional customer words",
                        language="en-AU",
                        source="progressive",
                        status="provisional",
                        provider_name="local-progressive-fixture",
                    )
                )
                session.add(
                    TranscriptSegment(
                        id=uuid4(),
                        organisation_id=PRIMARY_ORGANISATION_ID,
                        transcript_version_id=progressive_version_id,
                        sequence_number=0,
                        start_ms=0,
                        end_ms=100,
                        text="Provisional customer words",
                    )
                )
                session.add(
                    LiveInteractionSession(
                        id=uuid4(),
                        organisation_id=PRIMARY_ORGANISATION_ID,
                        interaction_id=UUID(interaction_id),
                        transcript_version_id=progressive_version_id,
                        created_by_user_id=PRIMARY_USER_ID,
                        status="active",
                        source_kind="progressive_transcript",
                        provider_name="mock",
                        provider_uses_external_processing=False,
                        last_processed_sequence=0,
                        processed_character_count=len("Provisional customer words"),
                        processing_request_count=1,
                        retention_expires_at=datetime.now(UTC) + timedelta(days=1),
                    )
                )
            worker = RecordingWorkerService(factory, recording_settings())
            assert await worker.run_once() is True
            assert await worker.run_once() is False
            async with factory() as session:
                version_count = int(
                    await session.scalar(
                        select(func.count())
                        .select_from(TranscriptVersion)
                        .where(TranscriptVersion.recording_session_id == UUID(recording_id))
                    )
                    or 0
                )
                segment_count = int(await session.scalar(select(func.count()).select_from(TranscriptSegment)) or 0)
                transcript_count = int(
                    await session.scalar(
                        select(func.count())
                        .select_from(Transcript)
                        .where(Transcript.meeting_id == UUID(str(meeting["id"])))
                    )
                    or 0
                )
                live_session_count = int(
                    await session.scalar(
                        select(func.count())
                        .select_from(LiveInteractionSession)
                        .where(LiveInteractionSession.interaction_id == UUID(interaction_id))
                    )
                    or 0
                )
                current = await session.scalar(
                    select(Transcript).where(Transcript.meeting_id == UUID(str(meeting["id"])))
                )
                promoted = await session.scalar(
                    select(TranscriptVersion).where(TranscriptVersion.recording_session_id == UUID(recording_id))
                )
                assert current is not None and promoted is not None
                return (
                    version_count,
                    segment_count,
                    transcript_count,
                    live_session_count,
                    current.source,
                    promoted.id,
                    promoted.source,
                    promoted.status,
                )
        finally:
            await engine.dispose()

    with caplog.at_level(logging.INFO):
        (
            version_count,
            segment_count,
            transcript_count,
            live_session_count,
            source,
            version_id,
            version_source,
            version_status,
        ) = asyncio.run(run_worker())
    assert (version_count, segment_count, transcript_count, live_session_count, source) == (
        1,
        2,
        1,
        0,
        "recorded_audio",
    )
    assert (version_id, version_source, version_status) == (
        progressive_version_id,
        "recorded_audio",
        "final",
    )
    assert secret_transcript not in caplog.text

    response = recording_client.get(f"/api/v1/interactions/{interaction_id}/recordings/{recording_id}/transcription")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "completed"
    assert payload["text"] == secret_transcript
    assert [item["sequenceNumber"] for item in payload["segments"]] == [0, 1]
    assert payload["source"] == "recorded_audio"


def test_flagged_automatic_draft_is_durably_requested_without_creating_ai_jobs() -> None:
    settings = recording_settings(feature_auto_generate_intelligence_after_transcription=True)
    app = create_app(settings)
    with TestClient(app) as client:
        meeting = create_meeting(client, title="Automatic intelligence handoff")
        interaction_id = str(meeting["interactionId"])
        recording = _create_recording(client, interaction_id, key="auto-intelligence")
        recording_id = str(recording["id"])
        _start(client, interaction_id, recording_id)
        _stop(client, interaction_id, recording_id)
        _upload_chunk(
            client,
            interaction_id,
            recording_id,
            0,
            b"\x1aE\xdf\xa3MOCK_TRANSCRIPT:Customer approved the next step.",
        )
        assert _finalize(client, interaction_id, recording_id, last_sequence_number=0).status_code == 200  # type: ignore[attr-defined]

    async def exercise() -> tuple[str, int]:
        engine = create_async_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            worker = RecordingWorkerService(factory, settings)
            assert await worker.run_once() is True
            assert await worker.run_once() is False
            async with factory() as session:
                stored = await session.get(RecordingSession, UUID(recording_id))
                job_count = int(
                    await session.scalar(
                        select(func.count()).select_from(AIJob).where(AIJob.meeting_id == UUID(str(meeting["id"])))
                    )
                    or 0
                )
                assert stored is not None
                return stored.auto_intelligence_status, job_count
        finally:
            await engine.dispose()

    assert asyncio.run(exercise()) == ("requested", 0)


def test_automatic_draft_request_does_not_consume_ai_quota_in_recording_worker() -> None:
    settings = recording_settings(
        feature_auto_generate_intelligence_after_transcription=True,
        private_beta_max_generations_per_day=1,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        meeting = create_meeting(client, title="Quota-safe intelligence handoff")
        interaction_id = str(meeting["interactionId"])
        recording = _create_recording(client, interaction_id, key="auto-intelligence-quota")
        recording_id = str(recording["id"])
        _start(client, interaction_id, recording_id)
        _stop(client, interaction_id, recording_id)
        _upload_chunk(
            client,
            interaction_id,
            recording_id,
            0,
            b"\x1aE\xdf\xa3MOCK_TRANSCRIPT:Transcript survives orchestration failure.",
        )
        assert _finalize(client, interaction_id, recording_id, last_sequence_number=0).status_code == 200  # type: ignore[attr-defined]

    async def exercise() -> tuple[str, str, int]:
        engine = create_async_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as session, session.begin():
                session.add(
                    AIUsageCounter(
                        organisation_id=PRIMARY_ORGANISATION_ID,
                        usage_date=datetime.now(UTC).date(),
                        generation_count=1,
                        provider_request_count=0,
                    )
                )
            worker = RecordingWorkerService(factory, settings)
            assert await worker.run_once() is True
            async with factory() as session:
                stored = await session.get(RecordingSession, UUID(recording_id))
                version_count = int(
                    await session.scalar(
                        select(func.count())
                        .select_from(TranscriptVersion)
                        .where(TranscriptVersion.recording_session_id == UUID(recording_id))
                    )
                    or 0
                )
                assert stored is not None
                return stored.lifecycle_status, stored.auto_intelligence_status, version_count
        finally:
            await engine.dispose()

    assert asyncio.run(exercise()) == ("completed", "requested", 1)


def test_recording_delete_is_object_first_and_reconciliation_removes_orphans(
    recording_client: TestClient,
) -> None:
    meeting = create_meeting(recording_client, title="Recording deletion")
    interaction_id = str(meeting["interactionId"])
    recording = _create_recording(recording_client, interaction_id, key="delete-recording")
    recording_id = str(recording["id"])
    _start(recording_client, interaction_id, recording_id)
    _stop(recording_client, interaction_id, recording_id)
    _upload_chunk(recording_client, interaction_id, recording_id, 0, b"\x1aE\xdf\xa3safe recording")
    deleted = recording_client.delete(f"/api/v1/interactions/{interaction_id}/recordings/{recording_id}")
    assert deleted.status_code == 200
    assert deleted.json() == {"id": recording_id, "deleted": True, "retryRequired": False}

    async def inspect() -> tuple[str, str]:
        engine = create_async_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as session:
                stored = await session.get(RecordingSession, UUID(recording_id))
                chunk = await session.scalar(
                    select(RecordingChunk).where(RecordingChunk.recording_session_id == UUID(recording_id))
                )
                assert stored is not None and chunk is not None
                return stored.lifecycle_status, chunk.upload_state
        finally:
            await engine.dispose()

    assert asyncio.run(inspect()) == ("deleted", "deleted")


@pytest.fixture
def standalone_recording_paths(recording_client: TestClient) -> tuple[str, str]:
    interaction = create_interaction(recording_client, interaction_type="manual_interaction")
    interaction_path = f"/api/v1/interactions/{interaction['id']}"
    updated = recording_client.patch(interaction_path, json={"interactionType": "face_to_face_meeting"})
    assert updated.status_code == 200, updated.text
    assert updated.json()["meetingId"] is None

    interaction_id = str(interaction["id"])
    recording_id = str(_create_recording(recording_client, interaction_id)["id"])
    _start(recording_client, interaction_id, recording_id)
    _stop(recording_client, interaction_id, recording_id)
    _upload_chunk(
        recording_client,
        interaction_id,
        recording_id,
        0,
        b"\x1aE\xdf\xa3MOCK_TRANSCRIPT:The budget is approved. We should schedule a follow-up tomorrow. Synthetic capture marker.",
    )
    finalised = _finalize(recording_client, interaction_id, recording_id, last_sequence_number=0)
    assert finalised.status_code == 200, finalised.text  # type: ignore[attr-defined]

    async def run_worker() -> None:
        engine = create_async_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            assert await RecordingWorkerService(factory, recording_settings()).run_once() is True
        finally:
            await engine.dispose()

    asyncio.run(run_worker())
    completed = recording_client.post(f"{interaction_path}/complete", json={})
    assert completed.status_code == 200, completed.text
    return f"{interaction_path}/debrief", f"{interaction_path}/recordings/{recording_id}"


def _open_recording_debrief(client: TestClient, path: str, *, key: str, expected_question: str) -> str:
    opened = client.post(
        path,
        json={"captureType": "ai_debrief", "safetyConfirmed": True, "idempotencyKey": key},
    )
    assert opened.status_code == 201, opened.text
    assert opened.json()["currentQuestion"]["question"] == expected_question
    return f"{path}/{opened.json()['id']}"


def _answer_recording_debrief(client: TestClient, path: str) -> Response:
    return client.post(f"{path}/response", json={"answerText": "The budget is approved.", "idempotencyKey": "answer"})


def _finish_recording_debrief(client: TestClient, path: str, *, conflict_state: str) -> None:
    finished = client.post(f"{path}/finish", json={"idempotencyKey": "finish", "finishEarly": True})
    assert finished.status_code == 200, finished.text
    assert finished.json()["lifecycleStatus"] == "review"
    assert {item["conflictState"] for item in finished.json()["candidates"]} == {conflict_state}


async def _recording_storage_cleanup_fails(_storage: LocalVisualStorage, _storage_key: str) -> None:
    raise PrivateObjectStorageError("Synthetic deletion failure")


def _assert_recording_deletion_pending(response: Response) -> None:
    assert response.status_code == 200, response.text
    assert response.json()["retryRequired"] is True
    assert response.json()["deleted"] is False


def test_standalone_debrief_ignores_recording_while_deletion_is_pending(
    recording_client: TestClient,
    standalone_recording_paths: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    debrief_path, recording_path = standalone_recording_paths
    with_recording = _open_recording_debrief(
        recording_client,
        debrief_path,
        key="with-recording",
        expected_question="What important outcome might the recording have missed?",
    )
    assert _answer_recording_debrief(recording_client, with_recording).status_code == 200
    _finish_recording_debrief(recording_client, with_recording, conflict_state="corroborated")

    monkeypatch.setattr(LocalVisualStorage, "delete", _recording_storage_cleanup_fails)
    _assert_recording_deletion_pending(recording_client.delete(recording_path))
    withdrawn = recording_client.get(f"{recording_path}/transcription")
    assert withdrawn.status_code == 404, withdrawn.text
    assert withdrawn.json()["code"] == "recording_not_found"
    without_recording = _open_recording_debrief(
        recording_client, debrief_path, key="without-recording", expected_question="How did it go?"
    )
    answered = _answer_recording_debrief(recording_client, without_recording)
    assert answered.status_code == 200, answered.text
    assert answered.json()["currentQuestion"]["target"] == "next_step"
    _finish_recording_debrief(recording_client, without_recording, conflict_state="not_assessed")


@pytest.mark.parametrize(
    "provider_job_type",
    [AI_DEBRIEF_QUESTION_REQUEST_TYPE, AI_DEBRIEF_EVIDENCE_REQUEST_TYPE],
    ids=["next-question", "candidate-review"],
)
def test_standalone_debrief_rechecks_recording_after_provider_call(
    recording_client: TestClient,
    standalone_recording_paths: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
    provider_job_type: str,
) -> None:
    debrief_path, recording_path = standalone_recording_paths
    session_path = _open_recording_debrief(
        recording_client,
        debrief_path,
        key="in-flight-recording-deletion",
        expected_question="What important outcome might the recording have missed?",
    )
    original_execute = DeterministicMockAIProvider.execute

    async def execute_then_delete(provider: DeterministicMockAIProvider, request: ProviderRequest) -> ProviderResponse:
        response = await original_execute(provider, request)
        if request.job_type == provider_job_type:
            assert isinstance(request.input_payload, (AIDebriefQuestionProviderInput, AIDebriefEvidenceProviderInput))
            prompt = "\n".join(message.content for message in request.input_payload.messages)
            assert '"directRecordingAvailable":true' in prompt
            assert "Synthetic capture marker" not in prompt
            if request.job_type == AI_DEBRIEF_QUESTION_REQUEST_TYPE:
                assert isinstance(response.output_payload, dict)
                assert response.output_payload["target"] == "stakeholder"
            deletion = await asyncio.to_thread(recording_client.delete, recording_path)
            _assert_recording_deletion_pending(deletion)
        return response

    monkeypatch.setattr(LocalVisualStorage, "delete", _recording_storage_cleanup_fails)
    monkeypatch.setattr(DeterministicMockAIProvider, "execute", execute_then_delete)
    answered = _answer_recording_debrief(recording_client, session_path)
    assert answered.status_code == 200, answered.text
    if provider_job_type == AI_DEBRIEF_QUESTION_REQUEST_TYPE:
        assert answered.json()["currentQuestion"]["target"] == "next_step"
    else:
        _finish_recording_debrief(recording_client, session_path, conflict_state="not_assessed")


def test_recording_limits_lifecycle_and_metadata_only_observability(recording_client: TestClient) -> None:
    meeting = create_meeting(recording_client, title="Recording boundaries")
    interaction_id = str(meeting["interactionId"])
    recording = _create_recording(recording_client, interaction_id, key="boundary-recording")
    recording_id = str(recording["id"])
    _start(recording_client, interaction_id, recording_id)
    paused = recording_client.post(
        f"/api/v1/interactions/{interaction_id}/recordings/{recording_id}/pause",
        json={"idempotencyKey": "pause-recording"},
    )
    assert paused.status_code == 200
    resumed = recording_client.post(
        f"/api/v1/interactions/{interaction_id}/recordings/{recording_id}/resume",
        json={"idempotencyKey": "resume-recording"},
    )
    assert resumed.status_code == 200
    oversized_duration = recording_client.post(
        f"/api/v1/interactions/{interaction_id}/recordings/{recording_id}/stop",
        json={"durationSeconds": 10_801, "idempotencyKey": "too-long"},
    )
    assert oversized_duration.status_code == 413

    async def expire_session() -> None:
        engine = create_async_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            async with factory() as session, session.begin():
                stored = await session.get(RecordingSession, UUID(recording_id))
                assert stored is not None
                stored.session_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        finally:
            await engine.dispose()

    asyncio.run(expire_session())
    expired = recording_client.post(
        f"/api/v1/interactions/{interaction_id}/recordings/{recording_id}/pause",
        json={"idempotencyKey": "expired-pause"},
    )
    assert expired.status_code == 410
    assert expired.json()["code"] == "recording_session_expired"
    cancelled = recording_client.post(
        f"/api/v1/interactions/{interaction_id}/recordings/{recording_id}/cancel",
        json={"idempotencyKey": "cancel-expired"},
    )
    assert cancelled.status_code == 200
    with pytest.raises(PublicAPIError):
        transition_recording("completed", "recording")
    with pytest.raises(PublicAPIError):
        transition_recording("deleted", "transcribing")

    async def inspect_events() -> tuple[int, set[str]]:
        engine = create_async_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            async with factory() as session:
                consent_count = int(
                    await session.scalar(
                        select(func.count())
                        .select_from(RecordingConsent)
                        .where(RecordingConsent.recording_session_id == UUID(recording_id))
                    )
                    or 0
                )
                events = list(
                    (
                        await session.scalars(
                            select(BetaSystemEvent).where(BetaSystemEvent.subject_id == UUID(recording_id))
                        )
                    ).all()
                )
                forbidden = ("safe recording", "customer approved", "procurement starts")
                assert all(not any(term in str(event.metadata_json).lower() for term in forbidden) for event in events)
                return consent_count, {event.event_type for event in events}
        finally:
            await engine.dispose()

    consent_count, event_types = asyncio.run(inspect_events())
    assert consent_count == 1
    assert {"recording_created", "recording_started", "recording_paused", "recording_resumed"} <= event_types


def test_recording_storage_reconciliation_is_tenant_prefixed_and_metadata_only(
    recording_client: TestClient,
) -> None:
    meeting = create_meeting(recording_client, title="Recording reconciliation")
    interaction_id = str(meeting["interactionId"])
    recording = _create_recording(recording_client, interaction_id, key="reconcile-recording")
    recording_id = str(recording["id"])
    _start(recording_client, interaction_id, recording_id)
    _stop(recording_client, interaction_id, recording_id)
    _upload_chunk(recording_client, interaction_id, recording_id, 0, b"\x1aE\xdf\xa3reconcile")
    cancelled = recording_client.post(
        f"/api/v1/interactions/{interaction_id}/recordings/{recording_id}/cancel",
        json={"idempotencyKey": "cancel-for-cleanup"},
    )
    assert cancelled.status_code == 200

    async def reconcile() -> tuple[int, int, int]:
        engine = create_async_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
        factory = async_sessionmaker(engine, expire_on_commit=False)
        orphan = Path(TEST_VISUAL_STORAGE) / "recordings" / str(PRIMARY_ORGANISATION_ID) / "orphan.part"
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_bytes(b"synthetic")
        try:
            async with factory() as session, session.begin():
                stored = await session.get(RecordingSession, UUID(recording_id))
                assert stored is not None
                stored.session_expires_at = datetime.now(UTC) - timedelta(seconds=1)
            report = await reconcile_recording_storage(
                factory,
                recording_settings(),
                PRIMARY_ORGANISATION_ID,
                repair=True,
            )
            return (
                len(report.orphaned_objects),
                report.removed_orphaned_objects,
                report.cleaned_abandoned_sessions,
            )
        finally:
            await engine.dispose()

    assert asyncio.run(reconcile()) == (1, 1, 1)


def test_abandoned_recording_reconciliation_removes_live_intelligence(
    recording_client: TestClient,
) -> None:
    meeting = create_meeting(recording_client, title="Abandoned progressive recording")
    interaction_id = UUID(str(meeting["interactionId"]))
    recording = _create_recording(
        recording_client,
        str(interaction_id),
        key="abandoned-progressive-recording",
    )
    recording_id = UUID(str(recording["id"]))
    _start(recording_client, str(interaction_id), str(recording_id))

    version_id = uuid4()
    live_session_id = uuid4()
    signal_id = uuid4()

    async def reconcile() -> tuple[int, str, bool, bool, bool]:
        engine = create_async_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
        factory = async_sessionmaker(engine, expire_on_commit=False)
        now = datetime.now(UTC)
        try:
            async with factory() as session, session.begin():
                stored = await session.get(RecordingSession, recording_id)
                assert stored is not None
                stored.session_expires_at = now - timedelta(seconds=1)
                session.add(
                    TranscriptVersion(
                        id=version_id,
                        organisation_id=PRIMARY_ORGANISATION_ID,
                        interaction_id=interaction_id,
                        meeting_id=UUID(str(meeting["id"])),
                        recording_session_id=recording_id,
                        version=1,
                        raw_text="Provisional customer words",
                        language="en-AU",
                        source="progressive",
                        status="provisional",
                        provider_name="local-progressive-fixture",
                    )
                )
                session.add(
                    TranscriptSegment(
                        id=uuid4(),
                        organisation_id=PRIMARY_ORGANISATION_ID,
                        transcript_version_id=version_id,
                        sequence_number=0,
                        start_ms=0,
                        end_ms=100,
                        text="Provisional customer words",
                    )
                )
                session.add(
                    LiveInteractionSession(
                        id=live_session_id,
                        organisation_id=PRIMARY_ORGANISATION_ID,
                        interaction_id=interaction_id,
                        transcript_version_id=version_id,
                        created_by_user_id=PRIMARY_USER_ID,
                        status="active",
                        source_kind="progressive_transcript",
                        provider_name="mock",
                        provider_uses_external_processing=False,
                        last_processed_sequence=0,
                        processed_character_count=len("Provisional customer words"),
                        processing_request_count=1,
                        retention_expires_at=now + timedelta(days=1),
                    )
                )
                session.add(
                    ProvisionalSignal(
                        id=signal_id,
                        organisation_id=PRIMARY_ORGANISATION_ID,
                        interaction_id=interaction_id,
                        live_session_id=live_session_id,
                        transcript_version_id=version_id,
                        signal_type="risk",
                        statement="Security review timing is unresolved.",
                        lifecycle_status="detected",
                        is_provisional=True,
                        priority="normal",
                        evidence_strength="customer_attributed",
                        resolution_status="pending",
                        signal_fingerprint=hashlib.sha256(b"abandoned-risk-signal").hexdigest(),
                        subject_fingerprint=hashlib.sha256(b"abandoned-risk-subject").hexdigest(),
                        source_sequence_start=0,
                        source_sequence_end=0,
                        detected_at=now,
                        last_updated_at=now,
                    )
                )

            report = await reconcile_recording_storage(
                factory,
                recording_settings(),
                PRIMARY_ORGANISATION_ID,
                repair=True,
            )
            async with factory() as session:
                version = await session.get(TranscriptVersion, version_id)
                assert version is not None
                return (
                    report.cleaned_abandoned_sessions,
                    version.status,
                    version.deleted_at is not None,
                    await session.get(LiveInteractionSession, live_session_id) is None,
                    await session.get(ProvisionalSignal, signal_id) is None,
                )
        finally:
            await engine.dispose()

    assert asyncio.run(reconcile()) == (1, "deleted", True, True, True)


def test_local_recording_storage_handles_concurrent_idempotent_writes() -> None:
    storage = create_recording_storage(recording_settings())
    key = f"recordings/{PRIMARY_ORGANISATION_ID}/concurrent/same.part"
    content = b"\x1aE\xdf\xa3concurrent synthetic audio"

    async def exercise() -> bytes:
        await asyncio.gather(
            storage.write(key, content, "audio/webm"),
            storage.write(key, content, "audio/webm"),
        )
        return await storage.read(key)

    assert asyncio.run(exercise()) == content


def test_recording_provider_timeout_transient_and_permanent_failures_are_classified(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    audio_path = tmp_path / "synthetic.webm"
    secret = "secret customer recording content"
    audio_path.write_bytes(b"\x1aE\xdf\xa3" + secret.encode())

    class TimeoutProvider(DeterministicMockTranscriptionProvider):
        async def transcribe_file(self, **kwargs: object) -> RecordingTranscriptionResult:
            del kwargs
            await asyncio.sleep(0.05)
            raise AssertionError("timeout should cancel this provider call")

    class TransientProvider(DeterministicMockTranscriptionProvider):
        async def transcribe_file(self, **kwargs: object) -> RecordingTranscriptionResult:
            del kwargs
            raise TranscriptionTransientError

    class PermanentProvider(DeterministicMockTranscriptionProvider):
        async def transcribe_file(self, **kwargs: object) -> RecordingTranscriptionResult:
            del kwargs
            raise TranscriptionRejectedError

    async def exercise() -> None:
        with pytest.raises(TranscriptionTimeoutError):
            await execute_recording_transcription(
                TimeoutProvider(),
                audio_path=audio_path,
                mime_type="audio/webm",
                language="en-AU",
                duration_seconds=60,
                timeout_seconds=0.001,
            )
        with pytest.raises(TranscriptionTransientError) as transient:
            await execute_recording_transcription(
                TransientProvider(),
                audio_path=audio_path,
                mime_type="audio/webm",
                language=None,
                duration_seconds=60,
                timeout_seconds=1,
            )
        assert transient.value.retryable is True
        with pytest.raises(TranscriptionRejectedError) as permanent:
            await execute_recording_transcription(
                PermanentProvider(),
                audio_path=audio_path,
                mime_type="audio/webm",
                language=None,
                duration_seconds=60,
                timeout_seconds=1,
            )
        assert permanent.value.retryable is False

    with caplog.at_level(logging.INFO):
        asyncio.run(exercise())
    assert secret not in caplog.text


def test_openai_recording_adapter_uses_model_compatible_response_shapes_without_network(
    tmp_path: Path,
) -> None:
    audio_path = tmp_path / "provider-shape.webm"
    audio_path.write_bytes(b"\x1aE\xdf\xa3synthetic")

    async def exercise(model: str, segments: object) -> tuple[dict[str, object], RecordingTranscriptionResult]:
        calls: list[dict[str, object]] = []

        async def fake_create(**kwargs: object) -> object:
            calls.append(kwargs)
            return SimpleNamespace(text="Safe synthetic transcript.", segments=segments, _request_id="req-test")

        provider = OpenAITranscriptionProvider(
            recording_settings(
                feature_openai_provider_enabled=True,
                transcription_provider_name="openai",
                transcription_model_identifier=model,
                openai_api_key="sk-test-recording-only",
            )
        )
        provider._create = fake_create
        result = await provider.transcribe_file(
            audio_path=audio_path,
            mime_type="audio/webm",
            language="en",
            duration_seconds=60,
        )
        return calls[0], result

    json_call, json_result = asyncio.run(exercise("gpt-4o-mini-transcribe", None))
    assert json_call["response_format"] == "json"
    assert "timestamp_granularities" not in json_call
    assert len(json_result.segments) == 1
    assert json_result.segments[0].speaker_label is None

    diarized_call, diarized_result = asyncio.run(
        exercise(
            "gpt-4o-transcribe-diarize",
            [{"start": 0.0, "end": 1.0, "text": "Hello", "speaker": "A"}],
        )
    )
    assert diarized_call["response_format"] == "diarized_json"
    assert diarized_call["chunking_strategy"] == "auto"
    assert diarized_result.segments[0].speaker_label == "Speaker A"


def test_recording_worker_retries_durably_without_double_charging_minutes(
    recording_client: TestClient,
) -> None:
    meeting = create_meeting(recording_client, title="Durable recording retry")
    interaction_id = str(meeting["interactionId"])
    recording = _create_recording(recording_client, interaction_id, key="durable-retry")
    recording_id = str(recording["id"])
    _start(recording_client, interaction_id, recording_id)
    _stop(recording_client, interaction_id, recording_id, duration_seconds=120)
    _upload_chunk(
        recording_client,
        interaction_id,
        recording_id,
        0,
        b"\x1aE\xdf\xa3MOCK_TRANSCRIPT:Retry succeeded safely.",
    )
    assert _finalize(recording_client, interaction_id, recording_id, last_sequence_number=0).status_code == 200  # type: ignore[attr-defined]

    class RetryOnceProvider(DeterministicMockTranscriptionProvider):
        def __init__(self) -> None:
            self.calls = 0

        async def transcribe_file(self, **kwargs: object) -> RecordingTranscriptionResult:
            self.calls += 1
            if self.calls == 1:
                raise TranscriptionTransientError
            return await super().transcribe_file(**kwargs)  # type: ignore[arg-type]

    async def exercise() -> tuple[int, int, str, int]:
        engine = create_async_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
        factory = async_sessionmaker(engine, expire_on_commit=False)
        provider = RetryOnceProvider()
        try:
            worker = RecordingWorkerService(
                factory,
                recording_settings(private_beta_transcription_retries=2),
                provider=provider,
            )
            assert await worker.run_once() is True
            assert await worker.run_once() is True
            assert await worker.run_once() is False
            async with factory() as session:
                stored = await session.get(RecordingSession, UUID(recording_id))
                usage = await session.scalar(select(RecordingUsageCounter))
                version_count = int(
                    await session.scalar(
                        select(func.count())
                        .select_from(TranscriptVersion)
                        .where(TranscriptVersion.recording_session_id == UUID(recording_id))
                    )
                    or 0
                )
                assert stored is not None and usage is not None
                assert version_count == 1
                return (
                    provider.calls,
                    stored.transcription_attempts,
                    stored.lifecycle_status,
                    usage.transcription_minutes,
                )
        finally:
            await engine.dispose()

    assert asyncio.run(exercise()) == (2, 2, "completed", 2)


def _queue_recording_for_recovery(client: TestClient, title: str) -> UUID:
    meeting = create_meeting(client, title=title)
    interaction_id = str(meeting["interactionId"])
    recording_id = str(_create_recording(client, interaction_id)["id"])
    _start(client, interaction_id, recording_id)
    _stop(client, interaction_id, recording_id, duration_seconds=120)
    _upload_chunk(
        client,
        interaction_id,
        recording_id,
        0,
        b"\x1aE\xdf\xa3MOCK_TRANSCRIPT:Customer approved the recovered proposal.",
    )
    finalised = _finalize(client, interaction_id, recording_id, last_sequence_number=0, duration_seconds=120)
    assert isinstance(finalised, Response) and finalised.status_code == 200
    completed = client.post(f"/api/v1/interactions/{interaction_id}/complete", json={})
    assert completed.status_code == 200, completed.text
    return UUID(recording_id)


@pytest.mark.parametrize("legacy_claim", [False, True], ids=["expired-lease", "legacy-no-lease"])
def test_abandoned_recording_claim_recovers_once_and_keeps_the_original_minute_charge(
    recording_client: TestClient, legacy_claim: bool
) -> None:
    recording_id = _queue_recording_for_recovery(recording_client, "Recover synthetic transcription")
    settings = recording_settings(
        feature_auto_generate_intelligence_after_transcription=True,
        private_beta_max_simultaneous_transcriptions=1,
        private_beta_transcription_retries=2,
    )
    late_result = RecordingTranscriptionResult(
        text="Superseded attempt output.",
        segments=(),
        provider_name="mock",
        provider_request_id="superseded-attempt",
        duration_seconds=120,
    )

    async def exercise() -> None:
        engine = create_async_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            original = RecordingWorkerService(factory, settings)
            restarted = RecordingWorkerService(factory, settings)
            first = await original.claim_next(PRIMARY_ORGANISATION_ID)
            assert first is not None and first.attempt == 1
            assert await restarted.claim_next(PRIMARY_ORGANISATION_ID) is None

            async with factory() as session, session.begin():
                recording = await session.get(RecordingSession, recording_id)
                assert recording is not None
                expired_at = datetime.now(UTC) - timedelta(days=2)
                recording.session_expires_at = expired_at
                recording.transcription_claim_expires_at = None if legacy_claim else expired_at

            # A stuck worker can no longer reserve, publish or fail even before the recording is reclaimed.
            assert await original._reserve_external_request(first) is False
            assert await original._persist_result(first, late_result) is None
            await original._record_failure(first, "superseded_attempt", retryable=False)
            assert await restarted.discover_eligible_organisations() == [PRIMARY_ORGANISATION_ID]
            second = await restarted.claim_next(PRIMARY_ORGANISATION_ID)
            assert second is not None and second.recording_id == recording_id and second.attempt == 2
            assert await original._persist_result(first, late_result) is None
            await original._record_failure(first, "superseded_attempt", retryable=False)

            await restarted.process(second)
            assert await restarted.run_once() is False
            scope = DraftOwnerScope(PRIMARY_ORGANISATION_ID, PRIMARY_USER_ID)
            drafts = PostConversationDraftWorkerService(factory, settings)
            assert await drafts.ensure_final_generations(scope) == 1
            assert await drafts.ensure_final_generations(scope) == 0
            async with factory() as session:
                recording = await session.get(RecordingSession, recording_id)
                usage = (await session.scalars(select(RecordingUsageCounter))).one()
                version = (
                    await session.scalars(
                        select(TranscriptVersion).where(TranscriptVersion.recording_session_id == recording_id)
                    )
                ).one()
                draft = (await session.scalars(select(ConversationDraftGeneration))).one()
                assert recording is not None
                assert recording.lifecycle_status == "completed"
                assert recording.transcription_claim_expires_at is None
                assert recording.auto_intelligence_status == "requested"
                assert usage.transcription_minutes == 2
                assert version.status == "final" and version.raw_text == "Customer approved the recovered proposal."
                assert draft.user_id == PRIMARY_USER_ID
                assert draft.transcript_version_id == version.id
        finally:
            await engine.dispose()

    asyncio.run(exercise())


def test_saved_recording_reports_failed_transcription_before_a_provider_attempt(recording_client: TestClient) -> None:
    recording_id = _queue_recording_for_recovery(recording_client, "Saved recording beyond the daily minute allowance")

    async def fail_at_minute_limit() -> UUID:
        engine = create_async_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            worker = RecordingWorkerService(
                factory, recording_settings(private_beta_max_transcription_minutes_per_day=1)
            )
            assert await worker.run_once() is False
            async with factory() as session:
                recording = await session.get(RecordingSession, recording_id)
                assert recording is not None
                assert recording.failure_code == "daily_transcription_minutes_limit_exceeded"
                assert recording.transcription_started_at is None
                assert recording.upload_completed_at is not None
                return recording.interaction_id
        finally:
            await engine.dispose()

    interaction_id = asyncio.run(fail_at_minute_limit())
    response = recording_client.get(f"/api/v1/interactions/{interaction_id}/recordings/{recording_id}/transcription")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "failed"
    assert response.json()["text"] is None
    assert response.json()["safeMessage"] == "Transcription did not complete. The uploaded audio is still saved."


def test_exhausted_abandoned_recording_claim_fails_and_unblocks_later_recordings(recording_client: TestClient) -> None:
    first_id = _queue_recording_for_recovery(recording_client, "Exhausted recording")
    second_id = _queue_recording_for_recovery(recording_client, "Recording queued behind expired claim")
    settings = recording_settings(private_beta_max_simultaneous_transcriptions=1, private_beta_transcription_retries=1)

    async def exercise() -> None:
        engine = create_async_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            original = RecordingWorkerService(factory, settings)
            claim = await original.claim_next(PRIMARY_ORGANISATION_ID)
            assert claim is not None and claim.recording_id == first_id and claim.attempt == 1
            assert await original.claim_next(PRIMARY_ORGANISATION_ID) is None
            async with factory() as session, session.begin():
                abandoned = await session.get(RecordingSession, first_id)
                assert abandoned is not None
                abandoned.transcription_claim_expires_at = datetime.now(UTC) - timedelta(seconds=1)

            restarted = RecordingWorkerService(factory, settings)
            assert await restarted.run_once() is True
            assert await restarted.run_once() is False
            async with factory() as session:
                abandoned = await session.get(RecordingSession, first_id)
                following = await session.get(RecordingSession, second_id)
                version = (await session.scalars(select(TranscriptVersion))).one()
                assert abandoned is not None and following is not None
                assert abandoned.lifecycle_status == "failed"
                assert abandoned.failure_code == "transcription_attempts_exhausted"
                assert abandoned.transcription_claim_expires_at is None
                assert abandoned.transcription_attempts == 1
                assert following.lifecycle_status == "completed"
                assert version.recording_session_id == second_id
        finally:
            await engine.dispose()

    asyncio.run(exercise())


def test_cancelled_recording_assembly_removes_the_incomplete_private_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_chunk = b"\x1aE\xdf\xa3synthetic audio"
    monkeypatch.setattr(
        recording_worker,
        "tempfile",
        SimpleNamespace(NamedTemporaryFile=partial(tempfile.NamedTemporaryFile, dir=tmp_path)),
    )

    async def exercise() -> None:
        waiting_for_chunk = asyncio.Event()

        class WaitingStorage(LocalVisualStorage):
            async def read(self, storage_key: str) -> bytes:
                if storage_key == "first":
                    return first_chunk
                waiting_for_chunk.set()
                await asyncio.Event().wait()
                raise AssertionError("The pending chunk should never return")

        engine = create_async_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
        try:
            worker = RecordingWorkerService(
                async_sessionmaker(engine), recording_settings(), storage=WaitingStorage(str(tmp_path))
            )
            claim = ClaimedRecording(
                organisation_id=PRIMARY_ORGANISATION_ID,
                recording_id=uuid4(),
                interaction_id=uuid4(),
                user_id=PRIMARY_USER_ID,
                mime_type="audio/webm",
                language="en-AU",
                duration_seconds=60,
                total_bytes=len(first_chunk) + 1,
                recording_type="live_audio_recording",
                attempt=1,
                claim_expires_at=datetime.now(UTC) + timedelta(minutes=10),
            )
            chunks = [
                RecordingChunkSource(0, len(first_chunk), hashlib.sha256(first_chunk).hexdigest(), "first"),
                RecordingChunkSource(1, 1, "0" * 64, "pending"),
            ]
            assembly = asyncio.create_task(worker._assemble(claim, chunks))
            await asyncio.wait_for(waiting_for_chunk.wait(), timeout=5)
            assert len(list(tmp_path.glob("revenueos-recording-*"))) == 1
            assembly.cancel()
            with pytest.raises(asyncio.CancelledError):
                await assembly
            assert list(tmp_path.iterdir()) == []
        finally:
            await engine.dispose()

    asyncio.run(exercise())


def test_recording_worker_rejects_malformed_provider_output_without_a_transcript(
    recording_client: TestClient,
) -> None:
    meeting = create_meeting(recording_client, title="Malformed provider response")
    interaction_id = str(meeting["interactionId"])
    recording = _create_recording(recording_client, interaction_id, key="malformed-provider")
    recording_id = str(recording["id"])
    _start(recording_client, interaction_id, recording_id)
    _stop(recording_client, interaction_id, recording_id)
    _upload_chunk(recording_client, interaction_id, recording_id, 0, b"\x1aE\xdf\xa3synthetic")
    assert _finalize(recording_client, interaction_id, recording_id, last_sequence_number=0).status_code == 200  # type: ignore[attr-defined]

    class MalformedProvider(DeterministicMockTranscriptionProvider):
        async def transcribe_file(self, **kwargs: object) -> RecordingTranscriptionResult:
            del kwargs
            return cast(RecordingTranscriptionResult, object())

    async def exercise() -> tuple[str, str | None, int]:
        engine = create_async_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            worker = RecordingWorkerService(factory, recording_settings(), provider=MalformedProvider())
            assert await worker.run_once() is True
            async with factory() as session:
                stored = await session.get(RecordingSession, UUID(recording_id))
                version_count = int(
                    await session.scalar(
                        select(func.count())
                        .select_from(TranscriptVersion)
                        .where(TranscriptVersion.recording_session_id == UUID(recording_id))
                    )
                    or 0
                )
                assert stored is not None
                return stored.lifecycle_status, stored.failure_code, version_count
        finally:
            await engine.dispose()

    assert asyncio.run(exercise()) == ("failed", "transcription_response_invalid", 0)
