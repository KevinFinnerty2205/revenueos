from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from revenueos.auth import AuthenticatedUser, get_current_user
from revenueos.beta_maintenance import _export_payload
from revenueos.interaction_contracts import InteractionUpdate
from revenueos.interaction_repositories import InteractionRecord, InteractionRepository
from revenueos.interaction_services import InteractionService
from revenueos.models import (
    CaptureSession,
    ConversationBriefingOutbox,
    ConversationDraftGeneration,
    ConversationUserWorkspace,
    Evidence,
    Interaction,
    InteractionIntelligenceSnapshot,
    InteractionMarker,
    OrganisationMembership,
    User,
)
from revenueos.tenant import TenantContext

from .conftest import (
    PRIMARY_ORGANISATION_ID,
    PRIMARY_USER_ID,
    SECONDARY_ORGANISATION_ID,
    SECONDARY_USER_ID,
    TEST_DB_URL,
)
from .test_business_api import create_company, create_contact, create_opportunity
from .test_meeting_api import cast_auth_dependency, create_meeting, secondary_user

PRIVATE_WORKSPACE_SENTINEL = "PRIVATE SENTINEL: this text must never reach an error response"


def create_interaction(
    client: TestClient,
    *,
    title: str = "Pilot workshop",
    interaction_type: str = "workshop",
    company_id: str | None = None,
    opportunity_id: str | None = None,
    contact_id: str | None = None,
    call_direction: str | None = None,
    meeting_platform: str | None = None,
    meeting_url: str | None = None,
    external_meeting_id: str | None = None,
) -> dict[str, object]:
    response = client.post(
        "/api/v1/interactions",
        json={
            "title": title,
            "interactionType": interaction_type,
            "lifecycleStatus": "planned",
            "companyId": company_id,
            "opportunityId": opportunity_id,
            **({"contactId": contact_id} if contact_id is not None else {}),
            **({"callDirection": call_direction} if call_direction is not None else {}),
            **({"meetingPlatform": meeting_platform} if meeting_platform is not None else {}),
            **({"meetingUrl": meeting_url} if meeting_url is not None else {}),
            **({"externalMeetingId": external_meeting_id} if external_meeting_id is not None else {}),
            "scheduledStartAt": "2026-08-12T09:00:00+10:00",
            "scheduledEndAt": "2026-08-12T11:00:00+10:00",
            "timezone": "Australia/Sydney",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def private_workspace_record(
    interaction_id: UUID,
    *,
    organisation_id: UUID = PRIMARY_ORGANISATION_ID,
    user_id: UUID = PRIMARY_USER_ID,
) -> ConversationUserWorkspace:
    return ConversationUserWorkspace(
        id=uuid4(),
        organisation_id=organisation_id,
        interaction_id=interaction_id,
        user_id=user_id,
        live_notes=PRIVATE_WORKSPACE_SENTINEL,
        enhanced_notes=PRIVATE_WORKSPACE_SENTINEL,
        follow_up_draft=PRIVATE_WORKSPACE_SENTINEL,
        follow_up_reviewed=False,
        lock_version=7,
    )


def private_generation_record(
    interaction_id: UUID,
    *,
    organisation_id: UUID = PRIMARY_ORGANISATION_ID,
    user_id: UUID = PRIMARY_USER_ID,
    status: str = "failed",
) -> ConversationDraftGeneration:
    return ConversationDraftGeneration(
        id=uuid4(),
        organisation_id=organisation_id,
        interaction_id=interaction_id,
        meeting_id=uuid4(),
        transcript_version_id=uuid4(),
        transcript_version=1,
        user_id=user_id,
        status=status,
        source_fingerprint="a" * 64,
        source_live_notes=PRIVATE_WORKSPACE_SENTINEL,
        source_live_notes_fingerprint="b" * 64,
        source_workspace_lock_version=7,
        input_fingerprint="c" * 64,
        draft_schema_version=1,
        enhanced_notes=PRIVATE_WORKSPACE_SENTINEL if status == "ready" else None,
        follow_up_draft=PRIVATE_WORKSPACE_SENTINEL if status == "ready" else None,
        content_fingerprint="d" * 64 if status == "ready" else None,
        attempt_count=1,
        orchestration_attempt_count=1,
        max_attempts=3,
        failure_code="private_generation_failure" if status == "failed" else None,
        completed_at=datetime.now(UTC) if status == "ready" else None,
    )


def test_personal_workspace_persists_across_sessions_and_prevents_silent_overwrite(
    app: FastAPI,
    client: TestClient,
) -> None:
    interaction = create_interaction(client, title="Private conversation workspace")
    interaction_id = str(interaction["id"])
    empty = client.get(f"/api/v1/interactions/{interaction_id}/personal-workspace")
    assert empty.status_code == 200
    assert empty.json() == {
        "exists": False,
        "interactionId": interaction_id,
        "organisationId": str(PRIMARY_ORGANISATION_ID),
        "ownerUserId": str(PRIMARY_USER_ID),
        "lockVersion": 0,
        "liveNotes": None,
        "enhancedNotes": None,
        "followUpDraft": None,
        "followUpReviewed": False,
        "generationFingerprint": None,
        "generationState": "not_started",
        "generationId": None,
        "generationTranscriptVersion": None,
        "generationFailureCode": None,
        "generationRetryAvailable": False,
        "generationUpdateAvailable": False,
        "generationPersonalNotesState": "not_included",
        "generationCompletedAt": None,
        "importedFromBrowserAt": None,
        "updatedAt": None,
    }

    legacy_notes = "x" * 20_001
    legacy_saved = client.put(
        f"/api/v1/interactions/{interaction_id}/personal-workspace",
        json={
            "expectedLockVersion": 0,
            "liveNotes": legacy_notes,
            "enhancedNotes": None,
            "followUpDraft": None,
            "followUpReviewed": False,
            "generationFingerprint": None,
        },
    )
    assert legacy_saved.status_code == 200, legacy_saved.text
    assert legacy_saved.json()["interactionId"] == interaction_id
    assert legacy_saved.json()["organisationId"] == str(PRIMARY_ORGANISATION_ID)
    assert legacy_saved.json()["ownerUserId"] == str(PRIMARY_USER_ID)
    assert legacy_saved.json()["liveNotes"] == legacy_notes
    assert client.get(f"/api/v1/interactions/{interaction_id}/personal-workspace").json()["liveNotes"] == legacy_notes

    saved = client.put(
        f"/api/v1/interactions/{interaction_id}/personal-workspace",
        json={
            "expectedLockVersion": legacy_saved.json()["lockVersion"],
            "liveNotes": "Private notes typed while capture was active.",
            "enhancedNotes": "Private edited notes from browser one.",
            "followUpDraft": "Draft only — do not send.",
            "followUpReviewed": False,
            "generationFingerprint": "a" * 64,
            "importFromBrowser": True,
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["interactionId"] == interaction_id
    assert saved.json()["organisationId"] == str(PRIMARY_ORGANISATION_ID)
    assert saved.json()["ownerUserId"] == str(PRIMARY_USER_ID)
    assert saved.json()["lockVersion"] == 2
    assert saved.json()["importedFromBrowserAt"] is not None

    second_session = client.get(f"/api/v1/interactions/{interaction_id}/personal-workspace")
    assert second_session.status_code == 200
    assert second_session.json()["interactionId"] == interaction_id
    assert second_session.json()["organisationId"] == str(PRIMARY_ORGANISATION_ID)
    assert second_session.json()["ownerUserId"] == str(PRIMARY_USER_ID)
    assert second_session.json()["liveNotes"] == "Private notes typed while capture was active."
    assert second_session.json()["enhancedNotes"] == "Private edited notes from browser one."
    stale = client.put(
        f"/api/v1/interactions/{interaction_id}/personal-workspace",
        json={
            "expectedLockVersion": 0,
            "enhancedNotes": "A stale browser must not win.",
            "followUpDraft": None,
            "followUpReviewed": False,
            "generationFingerprint": None,
        },
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "conversation_workspace_conflict"

    same_org_user_id = uuid4()

    async def seed_same_org_user() -> None:
        engine = create_async_engine(TEST_DB_URL)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            session.add_all(
                (
                    User(
                        id=same_org_user_id,
                        external_auth_id=f"same-org-{same_org_user_id}",
                        email=f"{same_org_user_id}@example.test",
                        display_name="Same Org User",
                    ),
                    OrganisationMembership(
                        organisation_id=PRIMARY_ORGANISATION_ID,
                        user_id=same_org_user_id,
                        role="member",
                    ),
                )
            )
            await session.commit()
        await engine.dispose()

    asyncio.run(seed_same_org_user())
    app.dependency_overrides[get_current_user] = cast_auth_dependency(
        AuthenticatedUser(
            user_id=same_org_user_id,
            external_auth_id=f"same-org-{same_org_user_id}",
            display_name="Same Org User",
            email=f"{same_org_user_id}@example.test",
            organisation_id=PRIMARY_ORGANISATION_ID,
            organisation_name="Example Revenue Team",
            organisation_slug="example-revenue-team",
            role="member",
            auth_mode="mock",
        )
    )
    other_user_view = client.get(f"/api/v1/interactions/{interaction_id}/personal-workspace")
    assert other_user_view.status_code == 200
    assert other_user_view.json()["exists"] is False
    assert other_user_view.json()["interactionId"] == interaction_id
    assert other_user_view.json()["organisationId"] == str(PRIMARY_ORGANISATION_ID)
    assert other_user_view.json()["ownerUserId"] == str(same_org_user_id)
    other_user_saved = client.put(
        f"/api/v1/interactions/{interaction_id}/personal-workspace",
        json={
            "expectedLockVersion": 0,
            "enhancedNotes": "Another member's private notes must not be exported.",
            "followUpDraft": None,
            "followUpReviewed": False,
            "generationFingerprint": None,
        },
    )
    assert other_user_saved.status_code == 200, other_user_saved.text
    assert other_user_saved.json()["interactionId"] == interaction_id
    assert other_user_saved.json()["organisationId"] == str(PRIMARY_ORGANISATION_ID)
    assert other_user_saved.json()["ownerUserId"] == str(same_org_user_id)
    app.dependency_overrides[get_current_user] = cast_auth_dependency(secondary_user())
    cross_tenant_view = client.get(f"/api/v1/interactions/{interaction_id}/personal-workspace")
    assert cross_tenant_view.status_code == 404
    app.dependency_overrides.pop(get_current_user, None)

    preserved = client.get(f"/api/v1/interactions/{interaction_id}/personal-workspace")
    assert preserved.json()["interactionId"] == interaction_id
    assert preserved.json()["organisationId"] == str(PRIMARY_ORGANISATION_ID)
    assert preserved.json()["ownerUserId"] == str(PRIMARY_USER_ID)
    assert preserved.json()["enhancedNotes"] == "Private edited notes from browser one."

    async def export_for_owner() -> dict[str, object]:
        async with app.state.session_factory() as session:
            return await _export_payload(
                session,
                PRIMARY_ORGANISATION_ID,
                app.state.settings,
                private_user_id=PRIMARY_USER_ID,
            )

    exported = asyncio.run(export_for_owner())
    private_workspaces = exported["privateConversationWorkspaces"]
    assert isinstance(private_workspaces, list)
    assert len(private_workspaces) == 1
    assert private_workspaces[0]["live_notes"] == "Private notes typed while capture was active."
    assert private_workspaces[0]["enhanced_notes"] == "Private edited notes from browser one."
    assert "Another member's private notes" not in str(exported)


@pytest.mark.parametrize("record_kind", ["workspace", "generation"])
@pytest.mark.parametrize("identity_field", ["interaction_id", "organisation_id", "user_id"])
def test_personal_workspace_read_rejects_miswired_private_record_identity(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    record_kind: str,
    identity_field: str,
) -> None:
    interaction = create_interaction(client, title="Fail-closed private workspace identity")
    interaction_id = UUID(str(interaction["id"]))
    record: ConversationUserWorkspace | ConversationDraftGeneration
    if record_kind == "workspace":
        record = private_workspace_record(interaction_id)
    else:
        record = private_generation_record(interaction_id)
    mismatch = {
        "interaction_id": uuid4(),
        "organisation_id": SECONDARY_ORGANISATION_ID,
        "user_id": SECONDARY_USER_ID,
    }[identity_field]
    setattr(record, identity_field, mismatch)

    if record_kind == "workspace":

        async def return_workspace(
            *_args: object,
            **_kwargs: object,
        ) -> ConversationUserWorkspace:
            assert isinstance(record, ConversationUserWorkspace)
            return record

        monkeypatch.setattr(
            InteractionRepository,
            "get_user_workspace",
            return_workspace,
        )
    else:

        async def return_generation(
            *_args: object,
            **_kwargs: object,
        ) -> ConversationDraftGeneration:
            assert isinstance(record, ConversationDraftGeneration)
            return record

        monkeypatch.setattr(
            InteractionRepository,
            "latest_draft_generation",
            return_generation,
        )

    response = client.get(f"/api/v1/interactions/{interaction_id}/personal-workspace")

    assert response.status_code == 500
    assert response.json()["code"] == "conversation_workspace_identity_mismatch"
    assert response.json()["message"] == "The private conversation workspace could not be loaded safely."
    assert PRIVATE_WORKSPACE_SENTINEL not in response.text
    assert str(mismatch) not in response.text


@pytest.mark.parametrize(
    "operation,mismatch_source",
    [
        ("save", "workspace"),
        ("save", "generation"),
        ("retry", "generation"),
        ("retry", "workspace"),
        ("apply", "generation"),
        ("apply", "workspace"),
    ],
)
def test_personal_workspace_mutation_rejects_miswired_records_before_change(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    mismatch_source: str,
) -> None:
    interaction = create_interaction(client, title="Fail-closed private workspace mutation")
    interaction_id = UUID(str(interaction["id"]))
    generation_status = "ready" if operation == "apply" else "failed"
    workspace = private_workspace_record(
        uuid4() if mismatch_source == "workspace" else interaction_id,
    )
    generation = private_generation_record(
        uuid4() if mismatch_source == "generation" else interaction_id,
        status=generation_status,
    )
    workspace_before = (
        workspace.lock_version,
        workspace.live_notes,
        workspace.enhanced_notes,
        workspace.follow_up_draft,
    )
    generation_before = (
        generation.status,
        generation.failure_code,
        generation.workspace_applied_at,
    )

    async def return_workspace(
        *_args: object,
        **_kwargs: object,
    ) -> ConversationUserWorkspace:
        return workspace

    async def return_generation(
        *_args: object,
        **_kwargs: object,
    ) -> ConversationDraftGeneration:
        return generation

    monkeypatch.setattr(
        InteractionRepository,
        "get_user_workspace",
        return_workspace,
    )
    monkeypatch.setattr(
        InteractionRepository,
        "latest_draft_generation",
        return_generation,
    )
    monkeypatch.setattr(
        InteractionRepository,
        "draft_generation_by_id",
        return_generation,
    )

    if operation == "save":
        response = client.put(
            f"/api/v1/interactions/{interaction_id}/personal-workspace",
            json={
                "expectedLockVersion": workspace.lock_version,
                "liveNotes": "A replacement that must not be applied.",
                "enhancedNotes": None,
                "followUpDraft": None,
                "followUpReviewed": False,
                "generationFingerprint": None,
            },
        )
    elif operation == "retry":
        response = client.post(
            f"/api/v1/interactions/{interaction_id}/personal-workspace/generation/retry",
        )
    else:
        response = client.post(
            f"/api/v1/interactions/{interaction_id}/personal-workspace/generation/apply",
            json={
                "generationId": str(generation.id),
                "expectedLockVersion": workspace.lock_version,
            },
        )

    assert response.status_code == 500
    assert response.json()["code"] == "conversation_workspace_identity_mismatch"
    assert response.json()["message"] == "The private conversation workspace could not be loaded safely."
    assert PRIVATE_WORKSPACE_SENTINEL not in response.text
    assert workspace_before == (
        workspace.lock_version,
        workspace.live_notes,
        workspace.enhanced_notes,
        workspace.follow_up_draft,
    )
    assert generation_before == (
        generation.status,
        generation.failure_code,
        generation.workspace_applied_at,
    )


def test_interaction_search_matches_only_the_current_users_private_notes(
    app: FastAPI,
    client: TestClient,
) -> None:
    interaction = create_interaction(client, title=f"Neutral search fixture {uuid4()}")
    interaction_id = str(interaction["id"])
    owner_tokens = {
        "liveNotes": f"owner-live-{uuid4()}",
        "enhancedNotes": f"owner-enhanced-{uuid4()}",
        "followUpDraft": f"owner-follow-up-{uuid4()}",
    }
    saved = client.put(
        f"/api/v1/interactions/{interaction_id}/personal-workspace",
        json={
            "expectedLockVersion": 0,
            **owner_tokens,
            "followUpReviewed": False,
            "generationFingerprint": None,
        },
    )
    assert saved.status_code == 200, saved.text

    for token in owner_tokens.values():
        match = client.get("/api/v1/interactions", params={"search": token})
        assert match.status_code == 200, match.text
        assert match.json()["organisationId"] == str(PRIMARY_ORGANISATION_ID)
        assert match.json()["total"] == 1
        assert [item["id"] for item in match.json()["items"]] == [interaction_id]
        assert all(private_token not in match.text for private_token in owner_tokens.values())
        assert all(private_field not in match.text for private_field in ("liveNotes", "enhancedNotes", "followUpDraft"))

    same_org_user_id = uuid4()
    same_org_user = AuthenticatedUser(
        user_id=same_org_user_id,
        external_auth_id=f"private-search-{same_org_user_id}",
        display_name="Private Search Colleague",
        email=f"{same_org_user_id}@example.test",
        organisation_id=PRIMARY_ORGANISATION_ID,
        organisation_name="Example Revenue Team",
        organisation_slug="example-revenue-team",
        role="member",
        auth_mode="mock",
    )

    async def seed_same_org_user() -> None:
        engine = create_async_engine(TEST_DB_URL)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                session.add_all(
                    (
                        User(
                            id=same_org_user_id,
                            external_auth_id=same_org_user.external_auth_id,
                            email=same_org_user.email,
                            display_name=same_org_user.display_name,
                        ),
                        OrganisationMembership(
                            organisation_id=PRIMARY_ORGANISATION_ID,
                            user_id=same_org_user_id,
                            role="member",
                        ),
                    )
                )
                await session.commit()
        finally:
            await engine.dispose()

    asyncio.run(seed_same_org_user())
    colleague_token = f"colleague-private-{uuid4()}"
    try:
        app.dependency_overrides[get_current_user] = cast_auth_dependency(same_org_user)
        for token in owner_tokens.values():
            hidden = client.get("/api/v1/interactions", params={"search": token})
            assert hidden.status_code == 200, hidden.text
            assert hidden.json()["total"] == 0

        colleague_saved = client.put(
            f"/api/v1/interactions/{interaction_id}/personal-workspace",
            json={
                "expectedLockVersion": 0,
                "liveNotes": colleague_token,
                "enhancedNotes": None,
                "followUpDraft": None,
                "followUpReviewed": False,
                "generationFingerprint": None,
            },
        )
        assert colleague_saved.status_code == 200, colleague_saved.text
        colleague_match = client.get(
            "/api/v1/interactions",
            params={"search": colleague_token},
        )
        assert colleague_match.status_code == 200, colleague_match.text
        assert colleague_match.json()["total"] == 1
        assert [item["id"] for item in colleague_match.json()["items"]] == [interaction_id]
        assert colleague_token not in colleague_match.text
        assert all(
            private_field not in colleague_match.text
            for private_field in ("liveNotes", "enhancedNotes", "followUpDraft")
        )

        app.dependency_overrides.pop(get_current_user, None)
        owner_cannot_find_colleague_note = client.get(
            "/api/v1/interactions",
            params={"search": colleague_token},
        )
        assert owner_cannot_find_colleague_note.status_code == 200
        assert owner_cannot_find_colleague_note.json()["total"] == 0

        app.dependency_overrides[get_current_user] = cast_auth_dependency(secondary_user())
        for token in (*owner_tokens.values(), colleague_token):
            cross_tenant = client.get("/api/v1/interactions", params={"search": token})
            assert cross_tenant.status_code == 200, cross_tenant.text
            assert cross_tenant.json()["total"] == 0
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def test_phone_call_metadata_contact_tenant_safety_outcomes_and_duration(client: TestClient) -> None:
    company_id = str(create_company(client, name="Phone account")["id"])
    contact_id = str(create_contact(client, company_id, first_name="Priya")["id"])
    opportunity_id = str(create_opportunity(client, company_id, name="Phone opportunity")["id"])
    call = create_interaction(
        client,
        title="Pricing follow-up call",
        interaction_type="phone_call",
        company_id=company_id,
        opportunity_id=opportunity_id,
        contact_id=contact_id,
        call_direction="outbound",
    )
    call_id = str(call["id"])
    assert call["contactId"] == contact_id
    assert call["callDirection"] == "outbound"
    assert call["callOutcome"] is None
    assert call["recordingAvailable"] is False
    assert call["captureMethods"] == []

    inbound = client.patch(
        f"/api/v1/interactions/{call_id}",
        json={"callDirection": "inbound"},
    )
    assert inbound.status_code == 200, inbound.text
    assert inbound.json()["callDirection"] == "inbound"
    unknown = client.patch(
        f"/api/v1/interactions/{call_id}",
        json={"callDirection": "unknown"},
    )
    assert unknown.status_code == 200, unknown.text
    assert unknown.json()["callDirection"] == "unknown"

    started = client.post(
        f"/api/v1/interactions/{call_id}/start",
        json={"actualStartAt": "2026-08-12T09:00:00+10:00"},
    )
    assert started.status_code == 200, started.text
    completed = client.post(
        f"/api/v1/interactions/{call_id}/complete",
        json={
            "actualEndAt": "2026-08-12T09:02:30+10:00",
            "callOutcome": "connected",
        },
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["durationSeconds"] == 150
    assert completed.json()["callOutcome"] == "connected"

    invalid_non_call = client.post(
        "/api/v1/interactions",
        json={
            "title": "Not a phone call",
            "interactionType": "workshop",
            "contactId": contact_id,
            "callDirection": "inbound",
        },
    )
    assert invalid_non_call.status_code == 422
    assert invalid_non_call.json()["code"] == "invalid_phone_metadata"


def test_phone_contact_company_consistency_and_cross_tenant_hiding(
    app: FastAPI,
    client: TestClient,
) -> None:
    company_id = str(create_company(client, name="Primary phone company")["id"])
    opportunity_id = str(create_opportunity(client, company_id, name="Primary phone opportunity")["id"])
    other_company_id = str(create_company(client, name="Different phone company")["id"])
    other_contact_id = str(create_contact(client, other_company_id, first_name="Morgan")["id"])
    mismatch = client.post(
        "/api/v1/interactions",
        json={
            "title": "Mismatched contact call",
            "interactionType": "phone_call",
            "companyId": company_id,
            "opportunityId": opportunity_id,
            "contactId": other_contact_id,
            "callDirection": "unknown",
        },
    )
    assert mismatch.status_code == 422
    assert mismatch.json()["code"] == "inconsistent_relationship"

    app.dependency_overrides[get_current_user] = cast_auth_dependency(secondary_user())
    hidden_company_id = str(create_company(client, name="Hidden phone company")["id"])
    hidden_contact_id = str(create_contact(client, hidden_company_id, first_name="Hidden")["id"])
    app.dependency_overrides.pop(get_current_user)
    hidden = client.post(
        "/api/v1/interactions",
        json={
            "title": "Cross-tenant phone contact",
            "interactionType": "phone_call",
            "contactId": hidden_contact_id,
            "callDirection": "unknown",
        },
    )
    assert hidden.status_code == 404
    assert hidden.json()["code"] == "contact_not_found"


@pytest.mark.parametrize("outcome", ["no_answer", "voicemail", "cancelled"])
def test_phone_non_connection_outcomes_remain_events_without_intelligence(
    client: TestClient,
    outcome: str,
) -> None:
    interaction = create_interaction(
        client,
        title=f"Phone call {outcome}",
        interaction_type="phone_call",
        call_direction="unknown",
    )

    completed = client.post(
        f"/api/v1/interactions/{interaction['id']}/complete",
        json={"callOutcome": outcome},
    )

    assert completed.status_code == 200, completed.text
    assert completed.json()["callOutcome"] == outcome
    assert completed.json()["intelligenceState"] == "not_applicable"


def test_interaction_mutations_return_the_aggregate_in_the_tenant_transaction(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_read = InteractionRepository.get_interaction

    async def read_in_transaction(
        repository: InteractionRepository,
        organisation_id: UUID,
        interaction_id: UUID,
        *,
        for_update: bool = False,
    ) -> InteractionRecord | None:
        # The authenticated PostgreSQL tenant setting applies only until commit.
        assert repository.session.in_transaction()
        return await original_read(repository, organisation_id, interaction_id, for_update=for_update)

    monkeypatch.setattr(InteractionRepository, "get_interaction", read_in_transaction)
    created = create_interaction(client, title="Conversation mutation readback", interaction_type="online_meeting")
    meeting_id = created["meetingId"]
    assert meeting_id is not None
    updates = (
        client.patch(f"/api/v1/interactions/{created['id']}", json={"title": "Renamed conversation"}),
        client.post(f"/api/v1/interactions/{created['id']}/start", json={}),
        client.post(f"/api/v1/interactions/{created['id']}/complete", json={}),
    )
    for response, status in zip(updates, ("planned", "in_progress", "completed"), strict=True):
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["id"] == created["id"]
        assert body["organisationId"] == str(PRIMARY_ORGANISATION_ID)
        assert body["meetingId"] == meeting_id
        assert body["title"] == "Renamed conversation"
        assert body["lifecycleStatus"] == status


def test_in_person_conversation_has_a_stable_tenant_scoped_meeting_without_crm_or_schedule(
    app: FastAPI,
    client: TestClient,
) -> None:
    created = client.post(
        "/api/v1/interactions",
        json={"title": "In-person conversation", "interactionType": "face_to_face_meeting"},
    )
    assert created.status_code == 201, created.text
    interaction = created.json()
    interaction_path = f"/api/v1/interactions/{interaction['id']}"
    meeting_id = interaction["meetingId"]
    assert meeting_id is not None
    assert interaction["organisationId"] == str(PRIMARY_ORGANISATION_ID)
    assert interaction["createdByUserId"] == str(PRIMARY_USER_ID)
    for field in (
        "companyId",
        "opportunityId",
        "scheduledStartAt",
        "scheduledEndAt",
        "meetingPlatform",
        "meetingUrl",
        "externalMeetingId",
        "ingestionState",
    ):
        assert interaction[field] is None

    meeting_path = f"/api/v1/meetings/{meeting_id}"
    meeting = client.get(meeting_path)
    assert meeting.status_code == 200, meeting.text
    assert meeting.json()["id"] == meeting_id
    assert meeting.json()["interactionId"] == interaction["id"]
    assert meeting.json()["organisationId"] == str(PRIMARY_ORGANISATION_ID)
    assert meeting.json()["ownerUserId"] == str(PRIMARY_USER_ID)
    assert meeting.json()["meetingType"] == "in_person"
    assert meeting.json()["status"] == "scheduled"
    assert meeting.json()["companyId"] is None and meeting.json()["opportunityId"] is None
    history = client.get(f"{meeting_path}/history")
    assert history.status_code == 200, history.text
    assert [
        (event["action"], event["entityType"], event["entityId"], event["actorUserId"]) for event in history.json()
    ] == [("created", "meeting", meeting_id, str(PRIMARY_USER_ID))]

    for action, expected_status in (("start", "in_progress"), ("complete", "completed")):
        updated = client.post(f"{interaction_path}/{action}", json={})
        assert updated.status_code == 200, updated.text
        assert updated.json()["meetingId"] == meeting_id
        assert updated.json()["scheduledStartAt"] is None
        assert updated.json()["lifecycleStatus"] == expected_status

    completed_meeting = client.get(meeting_path)
    assert completed_meeting.status_code == 200, completed_meeting.text
    assert completed_meeting.json()["status"] == "completed"
    incompatible = client.patch(interaction_path, json={"interactionType": "workshop"})
    assert incompatible.status_code == 422
    assert incompatible.json()["code"] == "incompatible_interaction_type"

    app.dependency_overrides[get_current_user] = cast_auth_dependency(secondary_user())
    try:
        assert client.get(meeting_path).status_code == 404
        assert client.get(interaction_path).status_code == 404
    finally:
        app.dependency_overrides.pop(get_current_user)


@pytest.mark.parametrize("interaction_type", ["manual_interaction", "phone_call", "conference_interaction", "workshop"])
def test_non_meeting_conversation_creation_does_not_create_a_meeting(
    client: TestClient,
    interaction_type: str,
) -> None:
    interaction = create_interaction(client, interaction_type=interaction_type)
    assert interaction["meetingId"] is None


def test_existing_standalone_conversations_keep_their_missing_meeting_and_type_flexibility(client: TestClient) -> None:
    interaction = create_interaction(client, interaction_type="manual_interaction")
    path = f"/api/v1/interactions/{interaction['id']}"
    for interaction_type in ("face_to_face_meeting", "workshop"):
        updated = client.patch(path, json={"interactionType": interaction_type})
        assert updated.status_code == 200, updated.text
        assert updated.json()["interactionType"] == interaction_type
        assert updated.json()["meetingId"] is None


def test_interaction_crud_filters_completion_and_terminal_lifecycle(client: TestClient) -> None:
    empty = client.get("/api/v1/interactions")
    assert empty.status_code == 200, empty.text
    assert empty.json()["items"] == []
    assert empty.json()["organisationId"] == str(PRIMARY_ORGANISATION_ID)

    company_id = str(create_company(client)["id"])
    opportunity_id = str(create_opportunity(client, company_id)["id"])
    interaction = create_interaction(
        client,
        title="Customer pilot workshop",
        company_id=company_id,
        opportunity_id=opportunity_id,
    )
    interaction_id = str(interaction["id"])
    assert interaction["organisationId"] == str(PRIMARY_ORGANISATION_ID)
    assert interaction["creationOrigin"] == "manual"
    assert interaction["meetingId"] is None
    assert interaction["createdByUserId"] == str(PRIMARY_USER_ID)

    listed = client.get(
        "/api/v1/interactions",
        params={
            "search": "pilot",
            "opportunityId": opportunity_id,
            "interactionType": "workshop",
            "status": "planned",
            "dateFrom": "2026-08-01T00:00:00Z",
            "dateTo": "2026-08-31T23:59:59Z",
        },
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["organisationId"] == str(PRIMARY_ORGANISATION_ID)
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["id"] == interaction_id

    relationship_search = client.get(
        "/api/v1/interactions",
        params={"search": "Acme Australia"},
    )
    assert relationship_search.status_code == 200, relationship_search.text
    assert relationship_search.json()["organisationId"] == str(PRIMARY_ORGANISATION_ID)
    assert interaction_id in {item["id"] for item in relationship_search.json()["items"]}

    started = client.patch(
        f"/api/v1/interactions/{interaction_id}",
        json={
            "lifecycleStatus": "in_progress",
            "actualStartAt": "2026-08-12T09:05:00+10:00",
        },
    )
    assert started.status_code == 200, started.text
    assert started.json()["lifecycleStatus"] == "in_progress"

    completed = client.post(
        f"/api/v1/interactions/{interaction_id}/complete",
        json={"actualEndAt": "2026-08-12T10:45:00+10:00"},
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["lifecycleStatus"] == "completed"
    assert completed.json()["actualEndAt"] == "2026-08-12T00:45:00Z"

    repeated = client.post(f"/api/v1/interactions/{interaction_id}/complete", json={})
    assert repeated.status_code == 200
    assert repeated.json()["actualEndAt"] == completed.json()["actualEndAt"]

    invalid = client.patch(
        f"/api/v1/interactions/{interaction_id}",
        json={"lifecycleStatus": "planned"},
    )
    assert invalid.status_code == 409
    assert invalid.json()["code"] == "invalid_lifecycle_transition"


def test_companion_start_and_markers_are_idempotent_immutable_and_not_evidence(client: TestClient) -> None:
    interaction = create_interaction(client, interaction_type="face_to_face_meeting")
    interaction_id = str(interaction["id"])

    started = client.post(f"/api/v1/interactions/{interaction_id}/start", json={})
    assert started.status_code == 200, started.text
    assert started.json()["lifecycleStatus"] == "in_progress"
    actual_start_at = started.json()["actualStartAt"]
    repeated_start = client.post(f"/api/v1/interactions/{interaction_id}/start", json={})
    assert repeated_start.status_code == 200
    assert repeated_start.json()["actualStartAt"] == actual_start_at

    payload = {
        "markerType": "buying_signal",
        "recordingOffsetMs": 12_000,
        "idempotencyKey": "companion-marker-1",
    }
    created = client.post(f"/api/v1/interactions/{interaction_id}/companion/markers", json=payload)
    assert created.status_code == 201, created.text
    marker_id = created.json()["id"]
    assert created.json()["markerType"] == "buying_signal"
    assert created.json()["recordingOffsetMs"] == 12_000

    repeated = client.post(f"/api/v1/interactions/{interaction_id}/companion/markers", json=payload)
    assert repeated.status_code == 201
    assert repeated.json()["id"] == marker_id
    conflict = client.post(
        f"/api/v1/interactions/{interaction_id}/companion/markers",
        json={**payload, "markerType": "risk"},
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "idempotency_conflict"
    assert (
        client.post(
            f"/api/v1/interactions/{interaction_id}/companion/markers",
            json={"markerType": "unsupported", "idempotencyKey": "invalid-marker"},
        ).status_code
        == 422
    )

    listed = client.get(f"/api/v1/interactions/{interaction_id}/companion/markers")
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()] == [marker_id]

    async def verify_not_evidence() -> None:
        engine = create_async_engine(TEST_DB_URL)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            markers = list(
                (
                    await session.scalars(
                        select(InteractionMarker).where(InteractionMarker.interaction_id == UUID(interaction_id))
                    )
                ).all()
            )
            snapshots = list(
                (
                    await session.scalars(
                        select(InteractionIntelligenceSnapshot).where(
                            InteractionIntelligenceSnapshot.interaction_id == UUID(interaction_id)
                        )
                    )
                ).all()
            )
            assert [str(item.id) for item in markers] == [marker_id]
            assert snapshots == []
        await engine.dispose()

    asyncio.run(verify_not_evidence())
    assert client.delete(f"/api/v1/interactions/{interaction_id}/companion/markers/{marker_id}").status_code == 200
    assert client.get(f"/api/v1/interactions/{interaction_id}/companion/markers").json() == []

    second = client.post(
        f"/api/v1/interactions/{interaction_id}/companion/markers",
        json={"markerType": "risk", "idempotencyKey": "companion-marker-2"},
    )
    assert second.status_code == 201
    assert client.post(f"/api/v1/interactions/{interaction_id}/complete", json={}).status_code == 200
    immutable = client.delete(f"/api/v1/interactions/{interaction_id}/companion/markers/{second.json()['id']}")
    assert immutable.status_code == 409
    assert immutable.json()["code"] == "marker_immutable"


def test_meeting_and_interaction_compatibility_stays_transactionally_aligned(client: TestClient) -> None:
    meeting = create_meeting(client, title="Compatibility discovery")
    meeting_id = str(meeting["id"])
    interaction_id = str(meeting["interactionId"])

    interaction = client.get(f"/api/v1/interactions/{interaction_id}")
    assert interaction.status_code == 200
    assert interaction.json()["meetingId"] == meeting_id
    assert interaction.json()["interactionType"] == "online_meeting"
    assert interaction.json()["title"] == "Compatibility discovery"

    updated_interaction = client.patch(
        f"/api/v1/interactions/{interaction_id}",
        json={
            "title": "Compatibility phone call",
            "interactionType": "phone_call",
            "lifecycleStatus": "in_progress",
            "scheduledStartAt": "2026-08-03T08:30:00Z",
        },
    )
    assert updated_interaction.status_code == 200, updated_interaction.text
    projected_meeting = client.get(f"/api/v1/meetings/{meeting_id}").json()
    assert projected_meeting["id"] == meeting_id
    assert projected_meeting["interactionId"] == interaction_id
    assert projected_meeting["title"] == "Compatibility phone call"
    assert projected_meeting["meetingType"] == "phone"
    assert projected_meeting["status"] == "scheduled"

    completed = client.post(f"/api/v1/interactions/{interaction_id}/complete", json={})
    assert completed.status_code == 200
    assert client.get(f"/api/v1/meetings/{meeting_id}").json()["status"] == "completed"

    incompatible = client.patch(
        f"/api/v1/interactions/{interaction_id}",
        json={"interactionType": "site_visit"},
    )
    assert incompatible.status_code == 422
    assert incompatible.json()["code"] == "incompatible_interaction_type"

    assert client.delete(f"/api/v1/meetings/{meeting_id}").status_code == 204
    assert client.get(f"/api/v1/interactions/{interaction_id}").status_code == 404

    async def verify_soft_delete() -> None:
        engine = create_async_engine(TEST_DB_URL)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            stored = await session.scalar(select(Interaction).where(Interaction.id == UUID(interaction_id)))
            assert stored is not None and stored.deleted_at is not None
        await engine.dispose()

    asyncio.run(verify_soft_delete())


def test_interactions_are_tenant_scoped_and_relationship_spoofing_is_hidden(
    app: FastAPI,
    client: TestClient,
) -> None:
    app.dependency_overrides[get_current_user] = cast_auth_dependency(secondary_user())
    other_company_id = str(create_company(client, name="Other interaction company")["id"])
    other_interaction_id = str(create_interaction(client, company_id=other_company_id)["id"])
    app.dependency_overrides.pop(get_current_user)

    assert client.get(f"/api/v1/interactions/{other_interaction_id}").status_code == 404
    assert client.post(f"/api/v1/interactions/{other_interaction_id}/start", json={}).status_code == 404
    assert client.get(f"/api/v1/interactions/{other_interaction_id}/companion/markers").status_code == 404
    assert (
        client.patch(
            f"/api/v1/interactions/{other_interaction_id}",
            json={"title": "Cross-tenant overwrite"},
        ).status_code
        == 404
    )
    spoofed = client.post(
        "/api/v1/interactions",
        json={
            "title": "Cross-tenant link",
            "interactionType": "site_visit",
            "companyId": other_company_id,
            "organisationId": str(SECONDARY_ORGANISATION_ID),
        },
    )
    assert spoofed.status_code == 422
    assert spoofed.json()["code"] == "invalid_request"

    hidden_relationship = client.post(
        "/api/v1/interactions",
        json={
            "title": "Cross-tenant link",
            "interactionType": "site_visit",
            "companyId": other_company_id,
        },
    )
    assert hidden_relationship.status_code == 404
    assert hidden_relationship.json()["code"] == "company_not_found"


def test_interaction_api_requires_an_active_local_membership(
    app: FastAPI,
    client: TestClient,
) -> None:
    unprovisioned = AuthenticatedUser(
        user_id=uuid4(),
        external_auth_id="user_unprovisioned_interactions",
        display_name="Unprovisioned Interaction User",
        email="unprovisioned-interaction@example.test",
        organisation_id=PRIMARY_ORGANISATION_ID,
        organisation_name="Example Revenue Team",
        organisation_slug="example-revenue-team",
        role="member",
        auth_mode="mock",
    )
    app.dependency_overrides[get_current_user] = cast_auth_dependency(unprovisioned)
    response = client.get("/api/v1/interactions")
    app.dependency_overrides.pop(get_current_user)

    assert response.status_code == 403
    assert response.json()["code"] == "forbidden"


def test_evidence_and_capture_foundations_preserve_provenance_without_raw_content(client: TestClient) -> None:
    interaction_id = UUID(str(create_interaction(client)["id"]))
    capture_session_id = uuid4()
    evidence_id = uuid4()

    async def scenario() -> None:
        engine = create_async_engine(TEST_DB_URL)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            await session.execute(text("PRAGMA foreign_keys=ON"))
            session.add(
                CaptureSession(
                    id=capture_session_id,
                    organisation_id=PRIMARY_ORGANISATION_ID,
                    interaction_id=interaction_id,
                    capture_type="manual_notes",
                    status="completed",
                    started_by_user_id=PRIMARY_USER_ID,
                    started_at=datetime(2026, 8, 12, 1, tzinfo=UTC),
                    completed_at=datetime(2026, 8, 12, 1, 5, tzinfo=UTC),
                )
            )
            session.add(
                Evidence(
                    id=evidence_id,
                    organisation_id=PRIMARY_ORGANISATION_ID,
                    interaction_id=interaction_id,
                    capture_session_id=capture_session_id,
                    evidence_type="user_observation",
                    origin_class="salesperson_reported",
                    support_class="reported",
                    validation_state="unreviewed",
                    captured_by_user_id=PRIMARY_USER_ID,
                    lifecycle_status="available",
                )
            )
            await session.commit()
            evidence = await session.get(Evidence, evidence_id)
            assert evidence is not None
            evidence.validation_state = "verified"
            await session.commit()
            await session.refresh(evidence)
            assert evidence.validation_state == "verified"
            assert evidence.origin_class == "salesperson_reported"

            session.add(
                Evidence(
                    organisation_id=PRIMARY_ORGANISATION_ID,
                    interaction_id=uuid4(),
                    evidence_type="system_metadata",
                    origin_class="system_metadata",
                    support_class="direct",
                    validation_state="not_applicable",
                )
            )
            with pytest.raises(IntegrityError):
                await session.commit()
            await session.rollback()

            session.add(
                Evidence(
                    organisation_id=PRIMARY_ORGANISATION_ID,
                    interaction_id=interaction_id,
                    evidence_type="unsupported_source",
                    origin_class="system_metadata",
                    support_class="direct",
                    validation_state="not_applicable",
                )
            )
            with pytest.raises(IntegrityError):
                await session.commit()
            await session.rollback()
        await engine.dispose()

    asyncio.run(scenario())
    evidence_columns = set(Evidence.__table__.columns.keys())
    assert not {"raw_text", "content", "body", "blob", "storage_url"} & evidence_columns
    assert not {"raw_text", "content", "body", "blob"} & set(CaptureSession.__table__.columns.keys())


def test_interaction_validation_rejects_unknown_types_and_bad_ranges(client: TestClient) -> None:
    unknown = client.post(
        "/api/v1/interactions",
        json={"title": "Unknown", "interactionType": "voice_journal"},
    )
    assert unknown.status_code == 422

    bad_range = client.post(
        "/api/v1/interactions",
        json={
            "title": "Bad range",
            "interactionType": "presentation",
            "scheduledStartAt": "2026-08-12T11:00:00Z",
            "scheduledEndAt": "2026-08-12T10:00:00Z",
        },
    )
    assert bad_range.status_code == 422

    naive = client.post(
        "/api/v1/interactions",
        json={
            "title": "Naive time",
            "interactionType": "phone_call",
            "scheduledStartAt": "2026-08-12T10:00:00",
        },
    )
    assert naive.status_code == 422

    assert str(SECONDARY_USER_ID) not in client.get("/api/v1/interactions").text


def test_colleague_reschedule_supersedes_creator_private_briefing(
    app: FastAPI,
    client: TestClient,
) -> None:
    interaction = create_interaction(client, title="Shared reschedule")
    interaction_id = UUID(str(interaction["id"]))
    editor_user_id = uuid4()
    outbox_id = uuid4()

    async def scenario() -> str:
        async with app.state.session_factory() as session:
            session.add_all(
                [
                    User(
                        id=editor_user_id,
                        external_auth_id=f"user_editor_{editor_user_id.hex}",
                        email=f"editor-{editor_user_id.hex}@example.test",
                        display_name="Synthetic colleague",
                    ),
                    OrganisationMembership(
                        organisation_id=PRIMARY_ORGANISATION_ID,
                        user_id=editor_user_id,
                        role="member",
                    ),
                    ConversationBriefingOutbox(
                        id=outbox_id,
                        organisation_id=PRIMARY_ORGANISATION_ID,
                        user_id=PRIMARY_USER_ID,
                        interaction_id=interaction_id,
                        kind="pre_meeting",
                        status="queued",
                        deduplication_key=f"shared-reschedule-{outbox_id.hex}",
                        source_fingerprint="a" * 64,
                        subject="Synthetic preparation",
                        body_text="Review-only synthetic briefing.",
                        href=f"/interactions/{interaction_id}",
                        prepared_for_at=datetime(2026, 8, 11, 23, 0, tzinfo=UTC),
                    ),
                ]
            )
            await session.commit()
            service = InteractionService(
                session,
                TenantContext(
                    organisation_id=PRIMARY_ORGANISATION_ID,
                    user_id=editor_user_id,
                    role="member",
                ),
            )
            await service.update_interaction(
                interaction_id,
                InteractionUpdate(
                    scheduled_start_at=datetime(2026, 8, 12, 1, 0, tzinfo=UTC) + timedelta(hours=1),
                    scheduled_end_at=datetime(2026, 8, 12, 3, 0, tzinfo=UTC) + timedelta(hours=1),
                ),
            )
            row = await session.get(ConversationBriefingOutbox, outbox_id)
            assert row is not None
            return row.status

    assert asyncio.run(scenario()) == "superseded"
