from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from revenueos.business_repositories import PageResult
from revenueos.database import set_private_user_database_context
from revenueos.domain import (
    CallDirection,
    InteractionAuditAction,
    InteractionLifecycleStatus,
    InteractionType,
    OnlineMeetingPlatform,
)
from revenueos.errors import PublicAPIError
from revenueos.interaction_compatibility import (
    interaction_transition_is_allowed,
    meeting_type_for_interaction,
    project_interaction_to_meeting,
)
from revenueos.interaction_contracts import (
    ConversationDraftGenerationApply,
    ConversationWorkspaceResponse,
    ConversationWorkspaceUpdate,
    InteractionComplete,
    InteractionCreate,
    InteractionStart,
    InteractionUpdate,
)
from revenueos.interaction_repositories import InteractionRecord, InteractionRepository
from revenueos.models import (
    CONVERSATION_DRAFT_PRIVATE_NOTES_WORKER_FENCE_AT,
    Contact,
    ConversationBriefingOutbox,
    ConversationDraftGeneration,
    ConversationUserWorkspace,
    IntegrationConnection,
    Interaction,
    InteractionAuditEvent,
    LiveInteractionSession,
    Meeting,
    MeetingAuditEvent,
    OnlineMeetingMetadata,
    Opportunity,
    ProviderCalendarEvent,
)
from revenueos.online_meeting_provider import UnsafeMeetingReference, normalize_meeting_reference
from revenueos.progressive_transcription_registry import ProgressiveTranscriptionRegistry
from revenueos.recording_lifecycle import require_live_recording_finished
from revenueos.tenant import TenantContext

logger = logging.getLogger("revenueos.interactions")


class InteractionService:
    def __init__(
        self,
        session: AsyncSession,
        tenant: TenantContext,
        *,
        progressive_runtime: ProgressiveTranscriptionRegistry | None = None,
    ) -> None:
        self.session = session
        self.repository = InteractionRepository(session)
        self.tenant = tenant
        self.progressive_runtime = progressive_runtime

    async def list_interactions(
        self,
        *,
        page: int,
        page_size: int,
        search: str | None,
        company_id: UUID | None,
        opportunity_id: UUID | None,
        interaction_type: str | None,
        lifecycle_status: str | None,
        date_from: datetime | None,
        date_to: datetime | None,
        sort_by: str,
        sort_order: str,
    ) -> PageResult[InteractionRecord]:
        if date_from and date_to and date_from > date_to:
            raise PublicAPIError("invalid_date_range", "dateFrom must be before or equal to dateTo.", 422)
        if company_id is not None:
            await self._require_company(company_id)
        if opportunity_id is not None:
            await self._require_opportunity(opportunity_id)
        return await self.repository.list_interactions(
            self.tenant.organisation_id,
            self.tenant.user_id,
            page=page,
            page_size=page_size,
            search=search,
            company_id=company_id,
            opportunity_id=opportunity_id,
            interaction_type=interaction_type,
            lifecycle_status=lifecycle_status,
            date_from=date_from,
            date_to=date_to,
            sort_by=sort_by,
            sort_order=sort_order,
        )

    async def get_personal_workspace(self, interaction_id: UUID) -> ConversationWorkspaceResponse:
        await self.get_interaction(interaction_id)
        workspace = await self.repository.get_user_workspace(
            self.tenant.organisation_id,
            interaction_id,
            self.tenant.user_id,
        )
        self._verified_workspace_response_identity(interaction_id, workspace, None)
        generation = await self.repository.latest_draft_generation(
            self.tenant.organisation_id,
            interaction_id,
            self.tenant.user_id,
        )
        self._verified_workspace_response_identity(interaction_id, workspace, generation)
        return self._workspace_response(interaction_id, workspace, generation)

    async def save_personal_workspace(
        self,
        interaction_id: UUID,
        request: ConversationWorkspaceUpdate,
    ) -> ConversationWorkspaceResponse:
        await self.get_interaction(interaction_id)
        workspace = await self.repository.get_user_workspace(
            self.tenant.organisation_id,
            interaction_id,
            self.tenant.user_id,
            for_update=True,
        )
        self._verified_workspace_response_identity(interaction_id, workspace, None)
        generation = await self.repository.latest_draft_generation(
            self.tenant.organisation_id,
            interaction_id,
            self.tenant.user_id,
        )
        self._verified_workspace_response_identity(interaction_id, workspace, generation)
        if workspace is None:
            if request.expected_lock_version != 0:
                raise self._workspace_conflict()
            workspace = ConversationUserWorkspace(
                id=uuid4(),
                organisation_id=self.tenant.organisation_id,
                interaction_id=interaction_id,
                user_id=self.tenant.user_id,
                lock_version=1,
            )
            self.session.add(workspace)
        else:
            if request.expected_lock_version != workspace.lock_version:
                raise self._workspace_conflict()
            workspace.lock_version += 1
        prior_enhanced = workspace.enhanced_notes
        prior_follow_up = workspace.follow_up_draft
        # SQLAlchemy applies the column default during INSERT, so a freshly
        # constructed workspace can still expose ``None`` here. Treat that as
        # the default false value; saving only live notes is not a draft edit.
        prior_follow_up_reviewed = bool(workspace.follow_up_reviewed)
        workspace.live_notes = request.live_notes
        workspace.enhanced_notes = request.enhanced_notes
        workspace.follow_up_draft = request.follow_up_draft
        workspace.follow_up_reviewed = request.follow_up_reviewed
        workspace.generation_fingerprint = request.generation_fingerprint
        if (
            self._draft_text_changed(prior_enhanced, request.enhanced_notes)
            or self._draft_text_changed(
                prior_follow_up,
                request.follow_up_draft,
            )
            or prior_follow_up_reviewed != request.follow_up_reviewed
        ):
            workspace.user_edited_at = datetime.now(UTC)
        if request.import_from_browser:
            workspace.imported_from_browser_at = datetime.now(UTC)
        try:
            await self.session.flush()
            await self.session.refresh(workspace)
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise self._workspace_conflict() from exc
        return self._workspace_response(interaction_id, workspace, generation)

    async def retry_personal_workspace_generation(
        self,
        interaction_id: UUID,
    ) -> ConversationWorkspaceResponse:
        await self.get_interaction(interaction_id)
        generation = await self.repository.latest_draft_generation(
            self.tenant.organisation_id,
            interaction_id,
            self.tenant.user_id,
            for_update=True,
        )
        if generation is None:
            raise PublicAPIError(
                "conversation_draft_generation_not_found",
                "No post-conversation draft generation is available to retry.",
                404,
            )
        self._verified_workspace_response_identity(interaction_id, None, generation)
        try:
            workspace = await self.repository.get_user_workspace(
                self.tenant.organisation_id,
                interaction_id,
                self.tenant.user_id,
            )
        except SQLAlchemyError as exc:
            await self.session.rollback()
            raise PublicAPIError(
                "conversation_draft_retry_failed",
                "The post-conversation draft retry could not be queued.",
                500,
            ) from exc
        self._verified_workspace_response_identity(interaction_id, workspace, generation)
        if generation.status != "failed":
            raise PublicAPIError(
                "conversation_draft_generation_not_retryable",
                "Only a failed post-conversation draft can be retried.",
                409,
            )
        if generation.attempt_count >= generation.max_attempts:
            raise PublicAPIError(
                "conversation_draft_retry_exhausted",
                "This post-conversation draft has reached its retry limit.",
                409,
            )
        generation.status = "pending"
        generation.failure_code = None
        generation.completed_at = None
        generation.worker_id = None
        generation.lease_mode = None
        generation.lease_expires_at = None
        generation.next_attempt_at = (
            CONVERSATION_DRAFT_PRIVATE_NOTES_WORKER_FENCE_AT
            if generation.source_live_notes_fingerprint is not None
            else None
        )
        try:
            await self.session.commit()
        except SQLAlchemyError as exc:
            await self.session.rollback()
            raise PublicAPIError(
                "conversation_draft_retry_failed",
                "The post-conversation draft retry could not be queued.",
                500,
            ) from exc
        return self._workspace_response(interaction_id, workspace, generation)

    async def apply_personal_workspace_generation(
        self,
        interaction_id: UUID,
        request: ConversationDraftGenerationApply,
    ) -> ConversationWorkspaceResponse:
        await self.get_interaction(interaction_id)
        generation = await self.repository.draft_generation_by_id(
            self.tenant.organisation_id,
            interaction_id,
            self.tenant.user_id,
            request.generation_id,
            for_update=True,
        )
        if generation is None:
            raise PublicAPIError(
                "conversation_draft_generation_not_ready",
                "The selected post-conversation draft version is not ready.",
                409,
            )
        self._verified_workspace_response_identity(interaction_id, None, generation)
        if generation.status != "ready":
            raise PublicAPIError(
                "conversation_draft_generation_not_ready",
                "The selected post-conversation draft version is not ready.",
                409,
            )
        assert generation.enhanced_notes is not None
        assert generation.follow_up_draft is not None
        assert generation.content_fingerprint is not None
        workspace = await self.repository.get_user_workspace(
            self.tenant.organisation_id,
            interaction_id,
            self.tenant.user_id,
            for_update=True,
        )
        self._verified_workspace_response_identity(interaction_id, workspace, generation)
        if workspace is None:
            if request.expected_lock_version != 0:
                raise self._workspace_conflict()
            workspace = ConversationUserWorkspace(
                id=uuid4(),
                organisation_id=self.tenant.organisation_id,
                interaction_id=interaction_id,
                user_id=self.tenant.user_id,
                lock_version=1,
            )
            self.session.add(workspace)
        elif request.expected_lock_version != workspace.lock_version:
            raise self._workspace_conflict()
        elif (
            workspace.generation_fingerprint == generation.content_fingerprint
            and generation.workspace_applied_at is not None
        ):
            return self._workspace_response(interaction_id, workspace, generation)
        else:
            workspace.lock_version += 1
        workspace.enhanced_notes = generation.enhanced_notes
        workspace.follow_up_draft = generation.follow_up_draft
        workspace.follow_up_reviewed = False
        workspace.generation_fingerprint = generation.content_fingerprint
        workspace.user_edited_at = None
        generation.workspace_applied_at = datetime.now(UTC)
        try:
            await self.session.flush()
            await self.session.refresh(workspace)
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise self._workspace_conflict() from exc
        return self._workspace_response(interaction_id, workspace, generation)

    async def get_interaction(self, interaction_id: UUID) -> InteractionRecord:
        record = await self.repository.get_interaction(self.tenant.organisation_id, interaction_id)
        if record is None:
            raise self._not_found()
        return record

    async def create_interaction(self, request: InteractionCreate) -> InteractionRecord:
        self._validate_phone_metadata(
            request.interaction_type.value,
            request.contact_id,
            request.call_direction.value if request.call_direction is not None else None,
            request.call_outcome.value if request.call_outcome is not None else None,
        )
        await self._validate_relationships(request.company_id, request.opportunity_id, request.contact_id)
        self._validate_lifecycle_times(request.lifecycle_status.value, request.actual_end_at)
        interaction = Interaction(
            id=uuid4(),
            organisation_id=self.tenant.organisation_id,
            company_id=request.company_id,
            opportunity_id=request.opportunity_id,
            contact_id=request.contact_id,
            interaction_type=request.interaction_type.value,
            lifecycle_status=request.lifecycle_status.value,
            title=request.title,
            scheduled_start_at=request.scheduled_start_at,
            scheduled_end_at=request.scheduled_end_at,
            actual_start_at=request.actual_start_at,
            actual_end_at=request.actual_end_at,
            timezone=request.timezone,
            creation_origin="manual",
            call_direction=(
                (request.call_direction or CallDirection.UNKNOWN).value
                if request.interaction_type == InteractionType.PHONE_CALL
                else None
            ),
            call_outcome=request.call_outcome.value if request.call_outcome is not None else None,
            created_by_user_id=self.tenant.user_id,
        )
        self.session.add(interaction)
        if request.interaction_type == InteractionType.ONLINE_MEETING:
            platform = request.meeting_platform or OnlineMeetingPlatform.OTHER
            safe_url, meeting_host = self._safe_meeting_reference(platform, request.meeting_url)
            self.session.add_all(
                (
                    OnlineMeetingMetadata(
                        id=uuid4(),
                        organisation_id=self.tenant.organisation_id,
                        interaction_id=interaction.id,
                        meeting_platform=platform.value,
                        safe_meeting_url=safe_url,
                        meeting_host=meeting_host,
                        external_meeting_id=request.external_meeting_id,
                        ingestion_state="not_started",
                    ),
                    Meeting(
                        id=uuid4(),
                        organisation_id=self.tenant.organisation_id,
                        interaction_id=interaction.id,
                        title=interaction.title,
                        description=None,
                        meeting_date=(
                            interaction.scheduled_start_at or interaction.actual_start_at or datetime.now(UTC)
                        ),
                        meeting_type="remote",
                        status=(
                            "completed"
                            if interaction.lifecycle_status == InteractionLifecycleStatus.COMPLETED.value
                            else (
                                "cancelled"
                                if interaction.lifecycle_status == InteractionLifecycleStatus.CANCELLED.value
                                else "scheduled"
                            )
                        ),
                        company_id=interaction.company_id,
                        opportunity_id=interaction.opportunity_id,
                        owner_user_id=self.tenant.user_id,
                        created_by=self.tenant.user_id,
                        updated_by=self.tenant.user_id,
                    ),
                )
            )
        await self._flush()
        self.session.add(self._audit(interaction.id, InteractionAuditAction.CREATED, self._create_fields()))
        if request.interaction_type == InteractionType.ONLINE_MEETING:
            self.session.add(
                self._audit(
                    interaction.id,
                    InteractionAuditAction.MEETING_LINKED,
                    ["meeting_id"],
                )
            )
            linked = await self.repository.get_interaction(self.tenant.organisation_id, interaction.id)
            if linked is not None and linked.meeting_id is not None:
                self.session.add(
                    MeetingAuditEvent(
                        id=uuid4(),
                        organisation_id=self.tenant.organisation_id,
                        meeting_id=linked.meeting_id,
                        actor_user_id=self.tenant.user_id,
                        action="created",
                        entity_type="meeting",
                        entity_id=linked.meeting_id,
                        changed_fields=[
                            "company_id",
                            "meeting_date",
                            "meeting_type",
                            "opportunity_id",
                            "owner_user_id",
                            "status",
                            "title",
                        ],
                    )
                )
        saved = await self._commit_interaction(interaction)
        logger.info(
            "phone_call_created" if interaction.interaction_type == "phone_call" else "interaction_created",
            extra={
                "organisation_id": str(self.tenant.organisation_id),
                "interaction_id": str(interaction.id),
                "interaction_type": interaction.interaction_type,
                "lifecycle_status": interaction.lifecycle_status,
                "call_direction": interaction.call_direction,
                "call_outcome": interaction.call_outcome,
            },
        )
        return saved

    async def update_interaction(self, interaction_id: UUID, request: InteractionUpdate) -> InteractionRecord:
        record = await self._get_for_update(interaction_id)
        interaction = record.interaction
        values = request.model_dump(exclude_unset=True)
        online_values = {
            field_name: values.pop(field_name)
            for field_name in ("meeting_platform", "meeting_url", "external_meeting_id")
            if field_name in values
        }
        for enum_field in ("interaction_type", "lifecycle_status", "call_direction", "call_outcome"):
            if enum_field in values and values[enum_field] is not None:
                values[enum_field] = values[enum_field].value
        retire_progressive_sessions = values.get("lifecycle_status") == InteractionLifecycleStatus.CANCELLED.value
        if "lifecycle_status" in values:
            self._require_transition(interaction.lifecycle_status, values["lifecycle_status"])
            if (
                values["lifecycle_status"] == InteractionLifecycleStatus.COMPLETED.value
                and interaction.lifecycle_status != InteractionLifecycleStatus.COMPLETED.value
            ):
                await require_live_recording_finished(self.session, self.tenant.organisation_id, interaction.id)
        company_id = values.get("company_id", interaction.company_id)
        opportunity_id = values.get("opportunity_id", interaction.opportunity_id)
        contact_id = values.get("contact_id", interaction.contact_id)
        target_type = values.get("interaction_type", interaction.interaction_type)
        await self._apply_online_meeting_update(record, target_type, online_values)
        if target_type == InteractionType.PHONE_CALL.value:
            if values.get("call_direction", interaction.call_direction) is None:
                values["call_direction"] = CallDirection.UNKNOWN.value
        else:
            values.update({"contact_id": None, "call_direction": None, "call_outcome": None})
            contact_id = None
        self._validate_phone_metadata(
            target_type,
            contact_id,
            values.get("call_direction", interaction.call_direction),
            values.get("call_outcome", interaction.call_outcome),
        )
        if any(field in values for field in ("company_id", "opportunity_id", "contact_id")):
            changed = (
                company_id != interaction.company_id
                or opportunity_id != interaction.opportunity_id
                or contact_id != interaction.contact_id
            )
            if changed and await self.repository.intelligence_exists(self.tenant.organisation_id, interaction_id):
                raise PublicAPIError(
                    "interaction_intelligence_locked",
                    "Associations cannot change after final interaction intelligence has been created.",
                    409,
                )
        await self._validate_relationships(company_id, opportunity_id, contact_id)
        merged = {
            "scheduled_start_at": interaction.scheduled_start_at,
            "scheduled_end_at": interaction.scheduled_end_at,
            "actual_start_at": interaction.actual_start_at,
            "actual_end_at": interaction.actual_end_at,
            **values,
        }
        self._validate_ranges(merged)
        self._validate_lifecycle_times(
            values.get("lifecycle_status", interaction.lifecycle_status),
            merged["actual_end_at"],
        )
        if record.meeting_id is not None:
            candidate_type = values.get("interaction_type", interaction.interaction_type)
            if meeting_type_for_interaction(candidate_type) is None:
                raise PublicAPIError(
                    "incompatible_interaction_type",
                    "A Meeting-linked interaction must retain a Meeting-compatible type.",
                    422,
                )
        scheduled_start_changed = "scheduled_start_at" in values and self._delivery_source_value_changed(
            interaction.scheduled_start_at,
            values["scheduled_start_at"],
        )
        provider_schedule_is_authoritative = False
        if scheduled_start_changed:
            provider_schedule_is_authoritative = (
                await self.session.scalar(
                    select(ProviderCalendarEvent.id)
                    .join(
                        IntegrationConnection,
                        and_(
                            IntegrationConnection.organisation_id == ProviderCalendarEvent.organisation_id,
                            IntegrationConnection.id == ProviderCalendarEvent.connection_id,
                        ),
                    )
                    .where(
                        ProviderCalendarEvent.organisation_id == self.tenant.organisation_id,
                        ProviderCalendarEvent.interaction_id == interaction.id,
                        IntegrationConnection.created_by_user_id == interaction.created_by_user_id,
                    )
                    .limit(1)
                )
                is not None
            )
        delivery_source_changed = any(
            field_name in values
            and self._delivery_source_value_changed(
                getattr(interaction, field_name),
                values[field_name],
            )
            for field_name in (
                "title",
                "company_id",
                "opportunity_id",
            )
        ) or (scheduled_start_changed and not provider_schedule_is_authoritative)
        for field_name, value in values.items():
            setattr(interaction, field_name, value)
        now = datetime.now(UTC)
        interaction.updated_at = now
        meeting: Meeting | None = None
        if target_type == InteractionType.ONLINE_MEETING.value and record.meeting_id is None:
            meeting = Meeting(
                id=uuid4(),
                organisation_id=self.tenant.organisation_id,
                interaction_id=interaction.id,
                title=interaction.title,
                description=None,
                meeting_date=interaction.scheduled_start_at or interaction.actual_start_at or now,
                meeting_type="remote",
                status=(
                    "completed"
                    if interaction.lifecycle_status == InteractionLifecycleStatus.COMPLETED.value
                    else (
                        "cancelled"
                        if interaction.lifecycle_status == InteractionLifecycleStatus.CANCELLED.value
                        else "scheduled"
                    )
                ),
                company_id=interaction.company_id,
                opportunity_id=interaction.opportunity_id,
                owner_user_id=self.tenant.user_id,
                created_by=self.tenant.user_id,
                updated_by=self.tenant.user_id,
            )
            self.session.add(meeting)
            self.session.add(
                self._audit(
                    interaction.id,
                    InteractionAuditAction.MEETING_LINKED,
                    ["meeting_id"],
                )
            )
        elif record.meeting_id is not None:
            meeting = await self.repository.get_meeting_for_update(self.tenant.organisation_id, record.meeting_id)
            if meeting is None:
                raise PublicAPIError("compatibility_conflict", "The linked Meeting is unavailable.", 409)
        if meeting is not None:
            project_interaction_to_meeting(
                interaction,
                meeting,
                updated_by=self.tenant.user_id,
                updated_at=now,
            )
        action = (
            InteractionAuditAction.CANCELLED
            if values.get("lifecycle_status") == InteractionLifecycleStatus.CANCELLED.value
            else InteractionAuditAction.UPDATED
        )
        self.session.add(self._audit(interaction.id, action, [*values, *online_values]))
        briefing_status = (
            "cancelled"
            if values.get("lifecycle_status") == InteractionLifecycleStatus.CANCELLED.value
            else ("superseded" if delivery_source_changed else None)
        )
        if briefing_status is not None:
            # The interaction creator is the only user who can prepare a briefing
            # for this interaction. Derive that owner from the locked row and use
            # the private RLS context only for this bounded reconciliation.
            await set_private_user_database_context(self.session, interaction.created_by_user_id)
            try:
                await self.session.execute(
                    update(ConversationBriefingOutbox)
                    .where(
                        ConversationBriefingOutbox.organisation_id == self.tenant.organisation_id,
                        ConversationBriefingOutbox.user_id == interaction.created_by_user_id,
                        ConversationBriefingOutbox.interaction_id == interaction.id,
                        ConversationBriefingOutbox.kind == "pre_meeting",
                        or_(
                            ConversationBriefingOutbox.status == "queued",
                            and_(
                                ConversationBriefingOutbox.status == "sending",
                                ConversationBriefingOutbox.submission_started_at.is_(None),
                            ),
                            ConversationBriefingOutbox.status == "cancelled",
                            and_(
                                ConversationBriefingOutbox.status == "failed",
                                or_(
                                    ConversationBriefingOutbox.failure_code.is_(None),
                                    ConversationBriefingOutbox.failure_code.not_in(
                                        ("delivery_outcome_unknown", "provider_outcome_unknown")
                                    ),
                                ),
                            ),
                        ),
                    )
                    .values(
                        status=briefing_status,
                        worker_id=None,
                        lease_expires_at=None,
                        connection_id=None,
                        submission_started_at=None,
                        attempt_count=0,
                        next_attempt_at=None,
                        failed_at=None,
                        failure_code=None,
                        updated_at=now,
                    )
                )
            finally:
                await set_private_user_database_context(self.session, self.tenant.user_id)
        saved = await self._commit_interaction(interaction)
        if retire_progressive_sessions and self.progressive_runtime is not None:
            await self.progressive_runtime.retire_interaction_sessions(
                self.tenant.organisation_id,
                interaction.id,
            )
        return saved

    async def complete_interaction(
        self,
        interaction_id: UUID,
        request: InteractionComplete,
    ) -> InteractionRecord:
        record = await self._get_for_update(interaction_id)
        interaction = record.interaction
        if interaction.lifecycle_status == InteractionLifecycleStatus.COMPLETED.value:
            return record
        self._require_transition(interaction.lifecycle_status, InteractionLifecycleStatus.COMPLETED.value)
        await require_live_recording_finished(self.session, self.tenant.organisation_id, interaction.id)
        actual_end_at = request.actual_end_at or datetime.now(UTC)
        if interaction.actual_start_at is not None and actual_end_at < self._aware(interaction.actual_start_at):
            raise PublicAPIError("invalid_time_range", "actualEndAt cannot be before actualStartAt.", 422)
        interaction.lifecycle_status = InteractionLifecycleStatus.COMPLETED.value
        interaction.actual_end_at = actual_end_at
        if request.call_outcome is not None:
            if interaction.interaction_type != InteractionType.PHONE_CALL.value:
                raise PublicAPIError(
                    "invalid_phone_metadata",
                    "callOutcome is available only for phone-call interactions.",
                    422,
                )
            interaction.call_outcome = request.call_outcome.value
        interaction.updated_at = datetime.now(UTC)
        live_session = await self.session.scalar(
            select(LiveInteractionSession)
            .where(
                LiveInteractionSession.organisation_id == self.tenant.organisation_id,
                LiveInteractionSession.interaction_id == interaction.id,
                LiveInteractionSession.status.in_(("active", "processing")),
            )
            .with_for_update()
        )
        if live_session is not None:
            live_session.status = "stopped"
            live_session.stopped_at = interaction.updated_at
            live_session.failure_code = None
        if record.meeting_id is not None:
            meeting = await self.repository.get_meeting_for_update(self.tenant.organisation_id, record.meeting_id)
            if meeting is None:
                raise PublicAPIError("compatibility_conflict", "The linked Meeting is unavailable.", 409)
            project_interaction_to_meeting(
                interaction,
                meeting,
                updated_by=self.tenant.user_id,
                updated_at=interaction.updated_at,
            )
        self.session.add(
            self._audit(
                interaction.id,
                InteractionAuditAction.COMPLETED,
                [
                    "actual_end_at",
                    "lifecycle_status",
                    *(["call_outcome"] if request.call_outcome is not None else []),
                ],
            )
        )
        saved = await self._commit_interaction(interaction)
        logger.info(
            "call_completed" if interaction.interaction_type == "phone_call" else "interaction_completed",
            extra={
                "organisation_id": str(self.tenant.organisation_id),
                "interaction_id": str(interaction.id),
                "lifecycle_status": interaction.lifecycle_status,
                "call_outcome": interaction.call_outcome,
            },
        )
        return saved

    async def start_interaction(
        self,
        interaction_id: UUID,
        request: InteractionStart,
    ) -> InteractionRecord:
        record = await self._get_for_update(interaction_id)
        interaction = record.interaction
        if interaction.lifecycle_status == InteractionLifecycleStatus.IN_PROGRESS.value:
            return record
        self._require_transition(interaction.lifecycle_status, InteractionLifecycleStatus.IN_PROGRESS.value)
        actual_start_at = request.actual_start_at or datetime.now(UTC)
        interaction.lifecycle_status = InteractionLifecycleStatus.IN_PROGRESS.value
        interaction.actual_start_at = interaction.actual_start_at or actual_start_at
        interaction.actual_end_at = None
        interaction.updated_at = datetime.now(UTC)
        if record.meeting_id is not None:
            meeting = await self.repository.get_meeting_for_update(self.tenant.organisation_id, record.meeting_id)
            if meeting is None:
                raise PublicAPIError("compatibility_conflict", "The linked Meeting is unavailable.", 409)
            project_interaction_to_meeting(
                interaction,
                meeting,
                updated_by=self.tenant.user_id,
                updated_at=interaction.updated_at,
            )
        self.session.add(
            self._audit(
                interaction.id,
                InteractionAuditAction.UPDATED,
                ["actual_start_at", "lifecycle_status"],
            )
        )
        saved = await self._commit_interaction(interaction)
        logger.info(
            "call_started" if interaction.interaction_type == "phone_call" else "interaction_started",
            extra={
                "organisation_id": str(self.tenant.organisation_id),
                "interaction_id": str(interaction.id),
                "interaction_type": interaction.interaction_type,
            },
        )
        return saved

    async def _get_for_update(self, interaction_id: UUID) -> InteractionRecord:
        record = await self.repository.get_interaction(
            self.tenant.organisation_id,
            interaction_id,
        )
        if record is None:
            raise self._not_found()
        if record.meeting_id is not None:
            meeting = await self.repository.get_meeting_for_update(
                self.tenant.organisation_id,
                record.meeting_id,
            )
            if meeting is None:
                raise PublicAPIError(
                    "compatibility_conflict",
                    "The linked Meeting is unavailable.",
                    409,
                )
        locked = await self.repository.get_interaction(
            self.tenant.organisation_id,
            interaction_id,
            for_update=True,
        )
        if locked is None:
            raise self._not_found()
        return locked

    async def _validate_relationships(
        self,
        company_id: UUID | None,
        opportunity_id: UUID | None,
        contact_id: UUID | None,
    ) -> None:
        if company_id is not None:
            await self._require_company(company_id)
        opportunity = await self._require_opportunity(opportunity_id) if opportunity_id is not None else None
        if (
            opportunity is not None
            and company_id is not None
            and opportunity.company_id is not None
            and company_id != opportunity.company_id
        ):
            raise PublicAPIError(
                "inconsistent_relationship",
                "The interaction and opportunity must refer to the same company.",
                422,
            )
        if contact_id is None:
            return
        contact = await self._require_contact(contact_id)
        relationship_company_id = company_id or (opportunity.company_id if opportunity is not None else None)
        if relationship_company_id is not None and contact.company_id != relationship_company_id:
            raise PublicAPIError(
                "inconsistent_relationship",
                "The phone-call Person, company and opportunity must refer to the same company.",
                422,
            )

    async def _require_company(self, company_id: UUID) -> None:
        if await self.repository.get_company(self.tenant.organisation_id, company_id) is None:
            raise PublicAPIError("company_not_found", "The requested company was not found.", 404)

    async def _require_opportunity(self, opportunity_id: UUID) -> Opportunity:
        opportunity = await self.repository.get_opportunity(self.tenant.organisation_id, opportunity_id)
        if opportunity is None:
            raise PublicAPIError("opportunity_not_found", "The requested opportunity was not found.", 404)
        return opportunity

    async def _require_contact(self, contact_id: UUID) -> Contact:
        contact = await self.repository.get_contact(self.tenant.organisation_id, contact_id)
        if contact is None:
            raise PublicAPIError("contact_not_found", "The requested Person was not found.", 404)
        return contact

    @staticmethod
    def _validate_phone_metadata(
        interaction_type: str,
        contact_id: UUID | None,
        call_direction: str | None,
        call_outcome: str | None,
    ) -> None:
        if interaction_type != InteractionType.PHONE_CALL.value and any(
            value is not None for value in (contact_id, call_direction, call_outcome)
        ):
            raise PublicAPIError(
                "invalid_phone_metadata",
                "Person, call direction and call outcome are available only for phone calls.",
                422,
            )

    async def _apply_online_meeting_update(
        self,
        record: InteractionRecord,
        target_type: str,
        values: dict[str, Any],
    ) -> None:
        metadata = record.online_meeting_metadata
        if target_type != InteractionType.ONLINE_MEETING.value:
            if any(value is not None for value in values.values()):
                raise PublicAPIError(
                    "invalid_online_meeting_metadata",
                    "Online-meeting metadata is available only for online meetings.",
                    422,
                )
            if metadata is not None:
                await self.session.delete(metadata)
            return
        platform_value = values.get(
            "meeting_platform",
            metadata.meeting_platform if metadata is not None else OnlineMeetingPlatform.OTHER.value,
        )
        if hasattr(platform_value, "value"):
            platform_value = platform_value.value
        platform = OnlineMeetingPlatform(platform_value)
        meeting_url = values.get(
            "meeting_url",
            metadata.safe_meeting_url if metadata is not None else None,
        )
        safe_url, meeting_host = self._safe_meeting_reference(platform, meeting_url)
        if metadata is None:
            metadata = OnlineMeetingMetadata(
                id=uuid4(),
                organisation_id=self.tenant.organisation_id,
                interaction_id=record.interaction.id,
                meeting_platform=platform.value,
                ingestion_state="not_started",
            )
            self.session.add(metadata)
        metadata.meeting_platform = platform.value
        metadata.safe_meeting_url = safe_url
        metadata.meeting_host = meeting_host
        if "external_meeting_id" in values:
            metadata.external_meeting_id = values["external_meeting_id"]
        metadata.updated_at = datetime.now(UTC)

    @staticmethod
    def _safe_meeting_reference(
        platform: OnlineMeetingPlatform,
        meeting_url: str | None,
    ) -> tuple[str | None, str | None]:
        if meeting_url is None:
            return None, None
        try:
            normalised = normalize_meeting_reference(platform, meeting_url)
        except UnsafeMeetingReference as exc:
            raise PublicAPIError("unsafe_meeting_url", str(exc), 422) from exc
        return normalised.safe_url, normalised.host

    @staticmethod
    def _require_transition(current: str, target: str) -> None:
        if not interaction_transition_is_allowed(current, target):
            raise PublicAPIError(
                "invalid_lifecycle_transition",
                f"An interaction cannot move from {current} to {target}.",
                409,
            )

    @staticmethod
    def _validate_ranges(values: dict[str, Any]) -> None:
        scheduled_start = values["scheduled_start_at"]
        scheduled_end = values["scheduled_end_at"]
        actual_start = values["actual_start_at"]
        actual_end = values["actual_end_at"]
        if scheduled_start is not None and scheduled_end is not None:
            if InteractionService._aware(scheduled_end) < InteractionService._aware(scheduled_start):
                raise PublicAPIError("invalid_time_range", "scheduledEndAt cannot be before scheduledStartAt.", 422)
        if actual_start is not None and actual_end is not None:
            if InteractionService._aware(actual_end) < InteractionService._aware(actual_start):
                raise PublicAPIError("invalid_time_range", "actualEndAt cannot be before actualStartAt.", 422)

    @staticmethod
    def _validate_lifecycle_times(lifecycle_status: str, actual_end_at: datetime | None) -> None:
        if lifecycle_status == InteractionLifecycleStatus.IN_PROGRESS.value and actual_end_at is not None:
            raise PublicAPIError(
                "invalid_lifecycle_time",
                "An in-progress interaction cannot have an actual end time.",
                422,
            )

    @staticmethod
    def _aware(value: datetime) -> datetime:
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)

    @classmethod
    def _delivery_source_value_changed(cls, previous: object, current: object) -> bool:
        if isinstance(previous, datetime) and isinstance(current, datetime):
            return cls._aware(previous).astimezone(UTC) != cls._aware(current).astimezone(UTC)
        return previous != current

    def _audit(
        self,
        interaction_id: UUID,
        action: InteractionAuditAction,
        changed_fields: list[str],
    ) -> InteractionAuditEvent:
        return InteractionAuditEvent(
            organisation_id=self.tenant.organisation_id,
            interaction_id=interaction_id,
            actor_user_id=self.tenant.user_id,
            action=action.value,
            changed_fields=sorted(changed_fields),
        )

    async def _flush(self) -> None:
        try:
            await self.session.flush()
        except IntegrityError as exc:
            await self.session.rollback()
            raise PublicAPIError("conflict", "The interaction conflicts with related data.", 409) from exc

    async def _commit_interaction(self, interaction: Interaction) -> InteractionRecord:
        try:
            await self.session.flush()
            await self.session.refresh(interaction)
            # Read while the transaction-local tenant context still applies.
            saved = await self.get_interaction(interaction.id)
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise PublicAPIError("conflict", "The interaction conflicts with related data.", 409) from exc
        return saved

    @staticmethod
    def _create_fields() -> list[str]:
        return [
            "actual_end_at",
            "actual_start_at",
            "company_id",
            "contact_id",
            "call_direction",
            "call_outcome",
            "interaction_type",
            "lifecycle_status",
            "opportunity_id",
            "scheduled_end_at",
            "scheduled_start_at",
            "timezone",
            "title",
        ]

    @staticmethod
    def _not_found() -> PublicAPIError:
        return PublicAPIError("interaction_not_found", "The requested interaction was not found.", 404)

    def _workspace_response(
        self,
        interaction_id: UUID,
        workspace: ConversationUserWorkspace | None,
        generation: ConversationDraftGeneration | None = None,
    ) -> ConversationWorkspaceResponse:
        response_interaction_id, response_organisation_id, response_owner_user_id = (
            self._verified_workspace_response_identity(
                interaction_id,
                workspace,
                generation,
            )
        )
        generation_state: Literal["not_started", "pending", "processing", "failed", "ready"]
        if generation is None:
            generation_state = "not_started"
        elif generation.status == "cancelled":
            generation_state = "failed"
        else:
            generation_state = cast(
                Literal["pending", "processing", "failed", "ready"],
                generation.status,
            )
        generation_id = generation.id if generation is not None else None
        generation_transcript_version = generation.transcript_version if generation is not None else None
        generation_failure_code = generation.failure_code if generation is not None else None
        generation_retry_available = (
            generation is not None
            and generation.status == "failed"
            and generation.attempt_count < generation.max_attempts
        )
        generation_update_available = (
            generation is not None and generation.status == "ready" and generation.workspace_applied_at is None
        )
        generation_personal_notes_state: Literal["not_included", "current", "changed"] = "not_included"
        if generation is not None and generation.source_live_notes_fingerprint is not None:
            current_notes = workspace.live_notes if workspace is not None else None
            current_fingerprint = (
                hashlib.sha256(current_notes.encode("utf-8")).hexdigest()
                if current_notes is not None and current_notes.strip()
                else None
            )
            generation_personal_notes_state = (
                "current" if current_fingerprint == generation.source_live_notes_fingerprint else "changed"
            )
        generation_completed_at = generation.completed_at if generation is not None else None
        if workspace is None:
            return ConversationWorkspaceResponse(
                exists=False,
                interaction_id=response_interaction_id,
                organisation_id=response_organisation_id,
                owner_user_id=response_owner_user_id,
                lock_version=0,
                generation_state=generation_state,
                generation_id=generation_id,
                generation_transcript_version=generation_transcript_version,
                generation_failure_code=generation_failure_code,
                generation_retry_available=generation_retry_available,
                generation_update_available=generation_update_available,
                generation_personal_notes_state=generation_personal_notes_state,
                generation_completed_at=generation_completed_at,
            )
        return ConversationWorkspaceResponse(
            exists=True,
            interaction_id=response_interaction_id,
            organisation_id=response_organisation_id,
            owner_user_id=response_owner_user_id,
            lock_version=workspace.lock_version,
            live_notes=workspace.live_notes,
            enhanced_notes=workspace.enhanced_notes,
            follow_up_draft=workspace.follow_up_draft,
            follow_up_reviewed=workspace.follow_up_reviewed,
            generation_fingerprint=workspace.generation_fingerprint,
            imported_from_browser_at=workspace.imported_from_browser_at,
            updated_at=workspace.updated_at,
            generation_state=generation_state,
            generation_id=generation_id,
            generation_transcript_version=generation_transcript_version,
            generation_failure_code=generation_failure_code,
            generation_retry_available=generation_retry_available,
            generation_update_available=generation_update_available,
            generation_personal_notes_state=generation_personal_notes_state,
            generation_completed_at=generation_completed_at,
        )

    def _verified_workspace_response_identity(
        self,
        interaction_id: UUID,
        workspace: ConversationUserWorkspace | None,
        generation: ConversationDraftGeneration | None,
    ) -> tuple[UUID, UUID, UUID]:
        expected_identity = (
            interaction_id,
            self.tenant.organisation_id,
            self.tenant.user_id,
        )
        for record in (workspace, generation):
            if record is None:
                continue
            record_identity = (
                record.interaction_id,
                record.organisation_id,
                record.user_id,
            )
            if record_identity != expected_identity:
                raise self._workspace_identity_mismatch()

        if workspace is not None:
            return (
                workspace.interaction_id,
                workspace.organisation_id,
                workspace.user_id,
            )
        if generation is not None:
            return (
                generation.interaction_id,
                generation.organisation_id,
                generation.user_id,
            )
        return expected_identity

    @staticmethod
    def _draft_text_changed(previous: str | None, current: str | None) -> bool:
        return (previous or "") != (current or "")

    @staticmethod
    def _workspace_conflict() -> PublicAPIError:
        return PublicAPIError(
            "conversation_workspace_conflict",
            "This conversation draft changed in another session. Reload before saving so no work is overwritten.",
            409,
        )

    @staticmethod
    def _workspace_identity_mismatch() -> PublicAPIError:
        return PublicAPIError(
            "conversation_workspace_identity_mismatch",
            "The private conversation workspace could not be loaded safely.",
            500,
        )
