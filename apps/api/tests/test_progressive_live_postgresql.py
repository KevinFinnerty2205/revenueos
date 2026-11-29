from __future__ import annotations

import asyncio
import base64
import os
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from revenueos import main as api
from revenueos.auth import AuthenticatedUser, get_current_user
from revenueos.beta_maintenance import _delete_organisation_records
from revenueos.config import Settings
from revenueos.operations import provision_organisation
from revenueos.progressive_transcription_openai import PROGRESSIVE_PCM_MIME_TYPE
from revenueos.progressive_transcription_runtime import ProgressiveTranscriptionRuntime

from .test_progressive_transcription_runtime import (
    SilentThenVoicedFixtureProvider,
    prepare_live_recording,
    synthetic_pcm,
)


def test_postgresql_progressive_live_source_survives_commits_under_rls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = os.getenv("DATABASE_URL", "")
    if not database_url.startswith(("postgresql", "postgres")):
        pytest.skip("A PostgreSQL DATABASE_URL is required for progressive Live Intelligence RLS.")

    suffix = uuid4().hex
    runtime_role = f"progressive_live_{suffix}"
    settings = Settings(
        _env_file=None,
        environment="test",
        auth_mode="mock",
        mock_auth_enabled=True,
        database_url=database_url,
        visual_storage_directory=str(tmp_path),
        ai_provider_name="mock",
        transcription_provider_name="openai",
        openai_api_key="synthetic-no-network-key",
        feature_openai_provider_enabled=True,
        private_beta_external_ai_approved=True,
        feature_recording_capture_enabled=True,
        feature_transcription_enabled=True,
        feature_progressive_transcription_enabled=True,
        feature_live_interaction_intelligence_enabled=True,
        feature_live_interaction_external_ai_enabled=False,
    )
    admin_engine = create_async_engine(database_url, poolclass=NullPool)
    admin_factory = async_sessionmaker(admin_engine, expire_on_commit=False, autoflush=False)
    runtime_engine = create_async_engine(
        database_url,
        connect_args={"server_settings": {"role": runtime_role}},
        poolclass=NullPool,
    )
    identities: list[AuthenticatedUser] = []
    role_created = False

    async def set_up() -> None:
        nonlocal role_created
        async with admin_engine.begin() as connection:
            await connection.exec_driver_sql(f'CREATE ROLE "{runtime_role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
            await connection.exec_driver_sql(f'GRANT USAGE ON SCHEMA public TO "{runtime_role}"')
            await connection.exec_driver_sql(
                f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{runtime_role}"'
            )
        role_created = True
        for label in ("owner", "other"):
            external_user = f"progressive-live-{label}-{suffix}"
            email = f"{external_user}@example.com"
            organisation = f"Synthetic progressive Live {label}"
            provisioned = await provision_organisation(
                admin_factory,
                settings,
                external_organisation_id=f"org-{external_user}",
                organisation_name=organisation,
                timezone="UTC",
                admin_external_user_id=external_user,
                admin_email=email,
                admin_display_name="Synthetic recording administrator",
                idempotency_key=f"provision-{external_user}",
                operator_reference="progressive-live-rls-test",
            )
            identities.append(
                AuthenticatedUser(
                    user_id=UUID(provisioned.user_id),
                    external_auth_id=external_user,
                    display_name="Synthetic recording administrator",
                    email=email,
                    organisation_id=UUID(provisioned.organisation_id),
                    organisation_name=organisation,
                    organisation_slug=f"progressive-live-{label}",
                    role="admin",
                    auth_mode="mock",
                )
            )

        async with runtime_engine.connect() as connection:
            role = await connection.execute(
                text(
                    "SELECT rolname, rolsuper, rolbypassrls, "
                    "row_security_active('transcript_versions'), "
                    "row_security_active('live_interaction_sessions') "
                    "FROM pg_roles WHERE rolname = current_user"
                )
            )
            assert tuple(role.one()) == (runtime_role, False, False, True, True)

    async def clean_up() -> None:
        try:
            for identity in identities:
                await _delete_organisation_records(admin_factory, settings, identity.organisation_id)
        finally:
            try:
                await runtime_engine.dispose()
                if role_created:
                    async with admin_engine.begin() as connection:
                        await connection.exec_driver_sql(f'DROP OWNED BY "{runtime_role}"')
                        await connection.exec_driver_sql(f'DROP ROLE "{runtime_role}"')
            finally:
                await admin_engine.dispose()

    try:
        asyncio.run(set_up())
        owner, other = identities
        authenticated_user = owner
        monkeypatch.setattr(api, "create_engine", lambda _settings: runtime_engine)
        app = api.create_app(settings)
        # Mock auth normally uses a fixed account. Select a provisioned identity
        # at the trusted dependency so tenant checks still run in the API.
        app.dependency_overrides[get_current_user] = lambda: authenticated_user
        provider = SilentThenVoicedFixtureProvider()
        runtime: ProgressiveTranscriptionRuntime = app.state.progressive_transcription_runtime
        runtime.provider_factory = lambda _settings: provider

        with TestClient(app) as client:
            notice = client.post("/api/v1/beta/data-notice/acknowledgements", json={"acknowledged": True})
            assert notice.status_code == 200, notice.text
            assert notice.json()["acknowledged"] is True
            interaction_id, recording_id = prepare_live_recording(client)
            interaction_path = f"/api/v1/interactions/{interaction_id}"
            live_path = f"{interaction_path}/live-intelligence"

            initial = client.get(live_path)
            assert initial.status_code == 200, initial.text
            unavailable = initial.json()
            assert unavailable["interactionId"] == interaction_id
            assert unavailable["organisationId"] == str(owner.organisation_id)
            assert unavailable["state"] == unavailable["availability"] == "unavailable"
            assert unavailable["sessionId"] is None
            assert unavailable["sourceKind"] is None
            assert unavailable["signals"] == unavailable["objectives"] == unavailable["openQuestions"] == []
            assert unavailable["reconciliation"] is None

            progressive_path = f"{interaction_path}/progressive-transcription/sessions"
            opened = client.post(
                progressive_path,
                json={
                    "recordingSessionId": recording_id,
                    "externalProcessingAcknowledged": True,
                    "idempotencyKey": "progressive-rls-start",
                },
            )
            assert opened.status_code == 200, opened.text
            progressive_id = opened.json()["sessionId"]
            assert opened.json()["interactionId"] == interaction_id
            assert opened.json()["recordingSessionId"] == recording_id
            audio = base64.b64encode(synthetic_pcm()).decode("ascii")
            for turn in (0, 1):
                submitted = client.post(
                    f"{progressive_path}/{progressive_id}/audio",
                    json={
                        "sequenceNumber": turn,
                        "startMs": turn * 100,
                        "endMs": (turn + 1) * 100,
                        "mimeType": PROGRESSIVE_PCM_MIME_TYPE,
                        "audioBase64": audio,
                        "externalProcessingAcknowledged": True,
                    },
                )
                assert submitted.status_code == 200, submitted.text
                events = submitted.json()["events"]
                if turn == 0:
                    assert events == []
                    still_unavailable = client.get(live_path)
                    assert still_unavailable.status_code == 200, still_unavailable.text
                    assert still_unavailable.json() == unavailable
                else:
                    assert [(event["kind"], event["text"]) for event in events] == [("final", "Voiced after silence.")]

            available = client.get(live_path)
            assert available.status_code == 200, available.text
            assert available.json()["interactionId"] == interaction_id
            assert available.json()["organisationId"] == str(owner.organisation_id)
            assert available.json()["availability"] == "available"
            assert available.json()["sourceKind"] == "progressive_transcript"
            assert available.json()["sessionId"] is None
            live = client.post(f"{live_path}/start", json={"externalProcessingAcknowledged": False})
            assert live.status_code == 200, live.text
            active = live.json()
            assert active["interactionId"] == interaction_id
            assert active["organisationId"] == str(owner.organisation_id)
            assert active["state"] == "active"
            assert active["sessionId"] is not None
            processed = client.post(f"{live_path}/process", json={"idempotencyKey": "process-first-rls-turn"})
            assert processed.status_code == 200, processed.text
            assert processed.json()["sessionId"] == active["sessionId"]
            assert processed.json()["interactionId"] == interaction_id
            assert processed.json()["organisationId"] == str(owner.organisation_id)
            assert processed.json()["processed"] is True
            assert processed.json()["newSegmentCount"] == 1

            authenticated_user = other
            foreign = client.get(live_path)
            assert foreign.status_code == 404, foreign.text
            assert foreign.json()["code"] == "interaction_not_found"
            authenticated_user = owner

            cancelled = client.post(
                f"{interaction_path}/recordings/{recording_id}/cancel",
                json={"idempotencyKey": "cancel-rls-recording"},
            )
            assert cancelled.status_code == 200, cancelled.text
            assert cancelled.json()["id"] == recording_id
            assert cancelled.json()["lifecycleStatus"] == "cancelled"
            assert provider.connection.close_calls == 1
            retired = client.get(live_path)
            assert retired.status_code == 200, retired.text
            assert retired.json() == unavailable
            stale = client.post(f"{live_path}/process", json={"idempotencyKey": "process-retired-rls-turn"})
            assert stale.status_code == 409, stale.text
            assert stale.json()["code"] == "live_intelligence_not_started"
    finally:
        asyncio.run(clean_up())
