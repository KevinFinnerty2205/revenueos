"use client";

import type {
  ActionItemsContent,
  BuyingSignalsContent,
  DecisionsContent,
  ExecutiveSummaryContent,
  FollowUpEmailContent,
  FollowUpEmailTone,
  MeetingIntelligenceCapability,
  MeetingIntelligenceCapabilityName,
  MeetingIntelligenceCapabilityState,
  MeetingIntelligenceGenerationResponse,
  MeetingIntelligenceOverallState,
  MeetingIntelligenceResponse,
  MeResponse,
  NextBestActionContent,
  OpenQuestionsContent,
  ObjectionsCompetitiveSignalsContent,
  RisksBlockersContent,
  StakeholderIntelligenceContent,
} from "@revenueos/shared";
import {
  type ReactNode,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { ConversationWorkspaceConflictRecovery } from "@/components/conversation-workspace-conflict-recovery";
import { apiRequest } from "@/lib/api";
import { humanise } from "@/lib/business-entities";
import { formatMeetingDate } from "@/lib/meetings";
import { useConversationWorkspace } from "@/lib/use-conversation-workspace";

const POLLING_INTERVAL_MS = 3_000;
const MEETING_IDENTITY_ERROR =
  "Meeting Intelligence could not be verified for this meeting. Try again.";
const tones: FollowUpEmailTone[] = ["professional", "friendly", "executive"];
const FOLLOW_UP_CONFLICT_FIELDS = [
  {
    key: "followUpDraft" as const,
    label: "Latest saved follow-up draft",
    emptyLabel: "The latest saved version has no follow-up draft.",
  },
] as const;

const capabilityEndpoints: Record<MeetingIntelligenceCapabilityName, string> = {
  executive_summary: "executive-summary",
  buying_signals: "buying-signals",
  objections_competitive_signals: "objections-competitive-signals",
  stakeholder_intelligence: "stakeholders",
  next_best_action: "next-best-action",
  decisions: "decisions",
  action_items: "action-items",
  risks_blockers: "risks-blockers",
  open_questions: "open-questions",
  follow_up_email: "follow-up-email",
};

const overallLabels: Record<MeetingIntelligenceOverallState, string> = {
  unavailable: "Unavailable",
  not_started: "Not started",
  partially_generated: "Partially ready",
  queued: "Queued",
  processing: "Generating",
  completed: "Ready",
  completed_with_empty_results: "Ready — some sections are empty",
  partially_failed: "Partially ready",
  failed: "Generation failed",
};

function verifiedMeetingResponse<TResponse extends MeetingIntelligenceResponse>(
  response: TResponse,
  meetingId: string,
): TResponse {
  if (response.meetingId !== meetingId) {
    throw new Error(MEETING_IDENTITY_ERROR);
  }
  return response;
}

interface MeetingIntelligenceWorkspaceProps {
  meetingId: string;
  interactionId?: string;
  privateFollowUpManagedExternally?: boolean;
  workspaceRefreshKey?: number;
}

export function MeetingIntelligenceWorkspace(
  props: MeetingIntelligenceWorkspaceProps,
) {
  return (
    <StatefulMeetingIntelligenceWorkspace
      key={`${props.meetingId}:${props.interactionId ?? "legacy"}`}
      {...props}
    />
  );
}

function StatefulMeetingIntelligenceWorkspace({
  meetingId,
  interactionId,
  privateFollowUpManagedExternally = false,
  workspaceRefreshKey = 0,
}: MeetingIntelligenceWorkspaceProps) {
  const [workspace, setWorkspace] =
    useState<MeetingIntelligenceResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [generating, setGenerating] = useState(false);
  const [capabilityBusy, setCapabilityBusy] =
    useState<MeetingIntelligenceCapabilityName | null>(null);
  const [tone, setTone] = useState<FollowUpEmailTone>("professional");
  const [copyStatus, setCopyStatus] = useState<string | null>(null);
  const [refreshKey, setRefreshKey] = useState(0);
  const requestSequence = useRef(0);
  const operationInFlight = useRef(false);
  const actionController = useRef<AbortController | null>(null);
  const observedOverallState = useRef<MeetingIntelligenceOverallState | null>(
    null,
  );
  const pollingEvent = useRef<"started" | "continued" | null>(null);

  useEffect(() => {
    observedOverallState.current = null;
    pollingEvent.current = null;
  }, [meetingId]);

  useEffect(() => {
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let controller: AbortController | undefined;

    async function load() {
      if (operationInFlight.current) {
        timer = setTimeout(() => void load(), POLLING_INTERVAL_MS);
        return;
      }
      operationInFlight.current = true;
      controller = new AbortController();
      const sequence = ++requestSequence.current;
      const requestPollingEvent = pollingEvent.current;
      const query = new URLSearchParams();
      if (observedOverallState.current) {
        query.set("previousOverallState", observedOverallState.current);
      }
      if (requestPollingEvent) {
        query.set("pollingEvent", requestPollingEvent);
        pollingEvent.current = "continued";
      }
      const queryString = query.size > 0 ? `?${query.toString()}` : "";
      try {
        let next = verifiedMeetingResponse(
          await apiRequest<MeetingIntelligenceResponse>(
            `/api/v1/meetings/${meetingId}/intelligence${queryString}`,
            { signal: controller.signal },
          ),
          meetingId,
        );
        if (stopped || sequence !== requestSequence.current) return;

        if (shouldQueueComposers(next)) {
          next = verifiedMeetingResponse(
            await apiRequest<MeetingIntelligenceGenerationResponse>(
              `/api/v1/meetings/${meetingId}/intelligence/generate`,
              { method: "POST", signal: controller.signal },
            ),
            meetingId,
          );
        }
        if (stopped || sequence !== requestSequence.current) return;
        observedOverallState.current = next.overallState;
        setWorkspace(next);
        if (next.followUpEmail.tone) setTone(next.followUpEmail.tone);
        setError(null);
        setLoading(false);
        if (isActive(next)) {
          if (requestPollingEvent === null) pollingEvent.current = "started";
          timer = setTimeout(() => void load(), POLLING_INTERVAL_MS);
        } else {
          pollingEvent.current = null;
        }
      } catch (requestError: unknown) {
        if (stopped || controller.signal.aborted) return;
        pollingEvent.current = null;
        setError(
          requestError instanceof Error
            ? requestError.message
            : "Meeting Intelligence could not be loaded.",
        );
        setLoading(false);
      } finally {
        if (sequence === requestSequence.current) {
          operationInFlight.current = false;
        }
      }
    }

    void load();
    return () => {
      stopped = true;
      if (timer) clearTimeout(timer);
      controller?.abort();
      requestSequence.current += 1;
      operationInFlight.current = false;
    };
  }, [meetingId, refreshKey]);

  useEffect(
    () => () => {
      actionController.current?.abort();
    },
    [],
  );

  async function orchestrate() {
    if (operationInFlight.current || generating) return;
    operationInFlight.current = true;
    setGenerating(true);
    setError(null);
    setCopyStatus(null);
    const controller = new AbortController();
    actionController.current = controller;
    const sequence = ++requestSequence.current;
    try {
      const next = verifiedMeetingResponse(
        await apiRequest<MeetingIntelligenceGenerationResponse>(
          `/api/v1/meetings/${meetingId}/intelligence/generate`,
          { method: "POST", signal: controller.signal },
        ),
        meetingId,
      );
      if (sequence !== requestSequence.current) return;
      setWorkspace(next);
      observedOverallState.current = next.overallState;
      pollingEvent.current = isActive(next) ? "started" : null;
      if (next.followUpEmail.tone) setTone(next.followUpEmail.tone);
      setRefreshKey((value) => value + 1);
    } catch (requestError: unknown) {
      if (controller.signal.aborted) return;
      pollingEvent.current = null;
      setError(
        requestError instanceof Error
          ? requestError.message
          : "Meeting Intelligence generation could not be requested.",
      );
    } finally {
      if (sequence === requestSequence.current) {
        operationInFlight.current = false;
        setGenerating(false);
      }
    }
  }

  async function requestCapability(name: MeetingIntelligenceCapabilityName) {
    if (operationInFlight.current || capabilityBusy) return;
    operationInFlight.current = true;
    setCapabilityBusy(name);
    setError(null);
    setCopyStatus(null);
    const controller = new AbortController();
    actionController.current = controller;
    const sequence = ++requestSequence.current;
    try {
      await apiRequest<unknown>(
        `/api/v1/meetings/${meetingId}/intelligence/${capabilityEndpoints[name]}`,
        {
          method: "POST",
          signal: controller.signal,
          ...(name === "follow_up_email"
            ? { body: JSON.stringify({ tone }) }
            : {}),
        },
      );
      if (sequence !== requestSequence.current) return;
      pollingEvent.current = "started";
      setRefreshKey((value) => value + 1);
    } catch (requestError: unknown) {
      if (controller.signal.aborted) return;
      setError(
        requestError instanceof Error
          ? requestError.message
          : `${humanise(name)} generation could not be requested.`,
      );
    } finally {
      if (sequence === requestSequence.current) {
        operationInFlight.current = false;
        setCapabilityBusy(null);
      }
    }
  }

  async function copyEmail(content: string) {
    setCopyStatus(null);
    try {
      await navigator.clipboard.writeText(content);
      setCopyStatus("Email copied to clipboard.");
    } catch {
      setCopyStatus(
        "The email could not be copied. Select the text and copy it manually.",
      );
    }
  }

  function retryWorkspace() {
    pollingEvent.current = null;
    setError(null);
    if (!workspace) setLoading(true);
    setRefreshKey((value) => value + 1);
  }

  if (loading && !workspace) {
    return (
      <div role="status" className="form-card min-h-48">
        Loading Meeting Intelligence…
      </div>
    );
  }

  if (!workspace) {
    return (
      <div role="alert" className="form-card border-rose-200 bg-rose-50">
        <h2 className="form-legend text-rose-950">
          Meeting Intelligence could not be loaded
        </h2>
        <p className="mt-3 text-sm text-rose-900">
          {error ?? "The workspace is temporarily unavailable."}
        </p>
        <button
          type="button"
          className="mt-5 rounded-lg bg-rose-900 px-4 py-2 text-sm font-bold text-white"
          onClick={retryWorkspace}
        >
          Try again
        </button>
      </div>
    );
  }

  const failedCount = workspace.progress.failed;

  return (
    <section aria-labelledby="meeting-intelligence-title" className="space-y-6">
      <header className="overflow-hidden rounded-2xl border border-slate-200 bg-brand-primary p-6 text-white shadow-sm sm:p-8">
        <div className="flex flex-col gap-6 lg:flex-row lg:items-end lg:justify-between">
          <div className="max-w-3xl">
            <div className="flex flex-wrap items-center gap-3">
              <h2
                id="meeting-intelligence-title"
                className="text-2xl font-semibold tracking-tight sm:text-3xl"
              >
                Meeting Intelligence
              </h2>
              <span className="rounded-full border border-white/20 bg-white/10 px-3 py-1 text-xs font-bold">
                {overallLabels[workspace.overallState]}
              </span>
            </div>
            <p className="mt-3 max-w-2xl text-sm leading-6 text-slate-300">
              Turn the current meeting transcript into a clear summary, buying
              signals, objections, competitive context, decisions, actions,
              stakeholder context, risks, open questions, a recommended next
              move and a review-only follow-up draft.
            </p>
            <div className="mt-5 flex flex-wrap items-center gap-x-4 gap-y-2 text-sm">
              <p role="status" aria-live="polite" className="font-bold">
                {workspace.progress.summary}
              </p>
              {workspace.lastUpdatedAt ? (
                <p className="text-slate-400">
                  Last updated {formatMeetingDate(workspace.lastUpdatedAt)}
                </p>
              ) : null}
            </div>
          </div>
          <div className="flex flex-wrap gap-3">
            <button
              type="button"
              className="rounded-lg bg-white px-4 py-2.5 text-sm font-bold text-slate-950 transition hover:bg-slate-100 disabled:cursor-not-allowed disabled:opacity-50"
              disabled={
                !workspace.generationAvailable ||
                workspace.retryAvailable ||
                generating
              }
              onClick={() => void orchestrate()}
            >
              {generating ? "Requesting…" : "Generate Meeting Intelligence"}
            </button>
            {workspace.retryAvailable ? (
              <button
                type="button"
                className="rounded-lg border border-white/30 px-4 py-2.5 text-sm font-bold text-white transition hover:bg-white/10 disabled:opacity-50"
                disabled={generating}
                onClick={() => void orchestrate()}
              >
                {generating
                  ? "Requesting…"
                  : `Retry failed section${failedCount === 1 ? "" : "s"}`}
              </button>
            ) : null}
          </div>
        </div>
        {error ? (
          <div
            role="alert"
            className="mt-5 flex flex-col gap-3 rounded-xl border border-rose-300/40 bg-rose-950/70 p-3 text-sm text-rose-100 sm:flex-row sm:items-center sm:justify-between"
          >
            <p>{error} Completed verified sections remain available below.</p>
            <button
              type="button"
              className="shrink-0 rounded-lg border border-rose-200/60 px-3 py-2 font-bold text-white transition hover:bg-white/10"
              onClick={retryWorkspace}
            >
              Try again
            </button>
          </div>
        ) : null}
      </header>

      <CapabilitySection
        id="executive-summary"
        title="Executive Summary"
        capability={workspace.executiveSummary}
        busy={capabilityBusy === "executive_summary"}
        onRequest={() => void requestCapability("executive_summary")}
      >
        <ExecutiveSummaryView content={workspace.executiveSummary.content} />
      </CapabilitySection>

      <CapabilitySection
        id="buying-signals"
        title="Buying Signals & Deal Momentum"
        capability={workspace.buyingSignals}
        busy={capabilityBusy === "buying_signals"}
        notGeneratedMessage="Buying signals have not been analysed for this meeting."
        onRequest={() => void requestCapability("buying_signals")}
      >
        <BuyingSignalsView content={workspace.buyingSignals.content} />
      </CapabilitySection>

      <CapabilitySection
        id="objections-competitive-signals"
        title="Objections & Competitive Signals"
        capability={workspace.objectionsCompetitiveSignals}
        busy={capabilityBusy === "objections_competitive_signals"}
        notGeneratedMessage="Objections and competitive signals have not been analysed for this meeting."
        onRequest={() =>
          void requestCapability("objections_competitive_signals")
        }
      >
        <ObjectionsCompetitiveSignalsView
          content={workspace.objectionsCompetitiveSignals.content}
        />
      </CapabilitySection>

      <CapabilitySection
        id="stakeholders"
        title="Stakeholders"
        capability={workspace.stakeholderIntelligence}
        busy={capabilityBusy === "stakeholder_intelligence"}
        notGeneratedMessage="Stakeholder roles have not been analysed for this meeting."
        onRequest={() => void requestCapability("stakeholder_intelligence")}
      >
        <StakeholderIntelligenceView
          content={workspace.stakeholderIntelligence.content}
        />
      </CapabilitySection>

      <CapabilitySection
        id="next-best-action"
        title="Next Best Action"
        capability={workspace.nextBestAction}
        busy={capabilityBusy === "next_best_action"}
        notGeneratedMessage="The recommendation will be composed after all validated Meeting Intelligence inputs are ready."
        onRequest={() => void requestCapability("next_best_action")}
        showRequest={false}
      >
        <NextBestActionView content={workspace.nextBestAction.content} />
      </CapabilitySection>

      <div className="grid items-start gap-6 lg:grid-cols-2">
        <CapabilitySection
          id="decisions"
          title="Key Decisions"
          capability={workspace.decisions}
          busy={capabilityBusy === "decisions"}
          onRequest={() => void requestCapability("decisions")}
        >
          <DecisionsView content={workspace.decisions.content} />
        </CapabilitySection>
        <CapabilitySection
          id="action-items"
          title="Action Items"
          capability={workspace.actionItems}
          busy={capabilityBusy === "action_items"}
          onRequest={() => void requestCapability("action_items")}
        >
          <ActionItemsView content={workspace.actionItems.content} />
        </CapabilitySection>
      </div>

      <div className="grid items-start gap-6 lg:grid-cols-2">
        <CapabilitySection
          id="risks-blockers"
          title="Risks & Blockers"
          capability={workspace.risksBlockers}
          busy={capabilityBusy === "risks_blockers"}
          onRequest={() => void requestCapability("risks_blockers")}
        >
          <RisksBlockersView content={workspace.risksBlockers.content} />
        </CapabilitySection>
        <CapabilitySection
          id="open-questions"
          title="Open Questions"
          capability={workspace.openQuestions}
          busy={capabilityBusy === "open_questions"}
          onRequest={() => void requestCapability("open_questions")}
        >
          <OpenQuestionsView content={workspace.openQuestions.content} />
        </CapabilitySection>
      </div>

      <CapabilitySection
        id="follow-up-email"
        title="Follow-up Email"
        capability={workspace.followUpEmail}
        busy={capabilityBusy === "follow_up_email"}
        onRequest={() => void requestCapability("follow_up_email")}
      >
        <FollowUpEmailView
          meetingId={meetingId}
          interactionId={interactionId}
          privateFollowUpManagedExternally={privateFollowUpManagedExternally}
          workspaceRefreshKey={workspaceRefreshKey}
          content={workspace.followUpEmail.content}
          tone={tone}
          busy={capabilityBusy === "follow_up_email"}
          copyStatus={copyStatus}
          onToneChange={setTone}
          onCopy={copyEmail}
          onRegenerate={() => void requestCapability("follow_up_email")}
        />
      </CapabilitySection>
    </section>
  );
}

function CapabilitySection({
  id,
  title,
  capability,
  busy,
  notGeneratedMessage,
  onRequest,
  showRequest = true,
  children,
}: {
  id: string;
  title: string;
  capability: MeetingIntelligenceCapability<unknown>;
  busy: boolean;
  notGeneratedMessage?: string;
  onRequest: () => void;
  showRequest?: boolean;
  children: ReactNode;
}) {
  const active =
    capability.state === "queued" || capability.state === "processing";
  const requestAvailable =
    capability.generationAvailable &&
    capability.state !== "completed" &&
    !active;
  return (
    <article
      className={`form-card min-w-0 ${
        capability.state === "failed" || capability.state === "cancelled"
          ? "border-amber-200 bg-amber-50"
          : ""
      }`}
      aria-labelledby={`${id}-heading`}
      aria-busy={active}
    >
      <div className="flex flex-wrap items-start justify-between gap-3 border-b border-slate-100 pb-4">
        <div className="flex flex-wrap items-center gap-3">
          <h3 id={`${id}-heading`} className="form-legend">
            {title}
          </h3>
          <StatusLabel
            state={capability.state}
            empty={capability.emptyResult}
          />
        </div>
        {capability.generatedAt ? (
          <p className="text-xs font-medium text-slate-500">
            Generated {formatMeetingDate(capability.generatedAt)}
          </p>
        ) : null}
      </div>

      {capability.state === "completed" ? children : null}
      {capability.state === "unavailable" ? (
        <StateMessage>
          {capability.message ?? "This section is unavailable."}
        </StateMessage>
      ) : null}
      {capability.state === "not_generated" ? (
        <StateMessage>
          {notGeneratedMessage ?? "This section has not been generated yet."}
        </StateMessage>
      ) : null}
      {capability.state === "queued" ? (
        <StateMessage role="status">This section is queued.</StateMessage>
      ) : null}
      {capability.state === "processing" ? (
        <StateMessage role="status">
          This section is being generated…
        </StateMessage>
      ) : null}
      {capability.state === "failed" || capability.state === "cancelled" ? (
        <p role="alert" className="mt-5 text-sm leading-6 text-amber-900">
          {capability.message ?? "This section could not be completed."}
        </p>
      ) : null}

      {requestAvailable && showRequest ? (
        <button
          type="button"
          className="secondary-button mt-5"
          disabled={busy}
          onClick={onRequest}
        >
          {busy
            ? "Requesting…"
            : capability.state === "not_generated"
              ? `Generate ${title}`
              : `Retry ${title}`}
        </button>
      ) : null}
    </article>
  );
}

function StatusLabel({
  state,
  empty,
}: {
  state: MeetingIntelligenceCapabilityState;
  empty: boolean;
}) {
  const label =
    state === "completed" && empty ? "Ready — no results" : humanise(state);
  const classes =
    state === "completed"
      ? "border-emerald-200 bg-emerald-50 text-emerald-800"
      : state === "failed" || state === "cancelled"
        ? "border-amber-300 bg-amber-100 text-amber-900"
        : state === "queued" || state === "processing"
          ? "border-sky-200 bg-sky-50 text-sky-800"
          : "border-slate-200 bg-slate-100 text-slate-700";
  return (
    <span
      className={`rounded-full border px-2.5 py-1 text-xs font-bold ${classes}`}
    >
      {label}
    </span>
  );
}

function StateMessage({
  role,
  children,
}: {
  role?: "status";
  children: ReactNode;
}) {
  return (
    <p role={role} className="mt-5 text-sm leading-6 text-slate-600">
      {children}
    </p>
  );
}

export function ExecutiveSummaryView({
  content,
}: {
  content: ExecutiveSummaryContent | null;
}) {
  if (!content) return <MissingContent />;
  return (
    <div className="mt-5">
      <p className="max-w-4xl whitespace-pre-wrap text-base leading-7 text-slate-800">
        {content.executiveSummary}
      </p>
      <dl className="mt-6 grid gap-4 border-t border-slate-100 pt-5 sm:grid-cols-3">
        <Detail label="Meeting type">{humanise(content.meetingType)}</Detail>
        <Detail label="Sentiment">{humanise(content.sentiment)}</Detail>
        <Detail label="Confidence">
          {formatConfidence(content.confidence)}
        </Detail>
      </dl>
    </div>
  );
}

export function BuyingSignalsView({
  content,
}: {
  content: BuyingSignalsContent | null;
}) {
  if (!content) return <MissingContent />;
  const insufficient = content.overallMomentum === "insufficient_evidence";
  return (
    <div className="mt-5">
      <dl className="grid gap-4 sm:grid-cols-2">
        <Detail label="Current meeting momentum">
          {humanise(content.overallMomentum)}
        </Detail>
        <Detail label="Assessment confidence">
          {formatConfidence(content.confidence)}
        </Detail>
      </dl>
      <div className="mt-5 rounded-xl border border-slate-200 bg-slate-50 p-4 sm:p-5">
        <h4 className="text-xs font-bold uppercase tracking-wide text-slate-500">
          Momentum summary
        </h4>
        <p className="mt-2 text-sm leading-6 text-slate-800">
          {content.momentumSummary}
        </p>
      </div>
      {insufficient ? null : content.signals.length === 0 ? (
        <EmptyResult>
          No transcript-supported buying signals were identified in this
          meeting.
        </EmptyResult>
      ) : (
        <ol className="mt-3 divide-y divide-slate-100">
          {content.signals.map((signal, index) => (
            <li
              key={`${index}-${signal.signalType}`}
              className="py-5 first:pt-3 last:pb-0"
            >
              <div className="flex flex-wrap items-start justify-between gap-3">
                <p className="text-sm font-bold leading-6 text-slate-950">
                  {humanise(signal.signalType)}
                </p>
                <span
                  className={`rounded-full border px-2.5 py-1 text-xs font-bold ${signalPolarityClasses[signal.polarity]}`}
                >
                  {humanise(signal.polarity)} signal
                </span>
              </div>
              <dl className="mt-3 grid gap-3 sm:grid-cols-2">
                <Detail label="Strength">{humanise(signal.strength)}</Detail>
                <Detail label="Confidence">
                  {formatConfidence(signal.confidence)}
                </Detail>
              </dl>
              <Evidence>{signal.evidence}</Evidence>
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}

export function ObjectionsCompetitiveSignalsView({
  content,
}: {
  content: ObjectionsCompetitiveSignalsContent | null;
}) {
  if (!content) return <MissingContent />;
  const empty =
    content.objections.length === 0 && content.competitors.length === 0;
  return (
    <div className="mt-5">
      <dl className="grid gap-4 sm:grid-cols-2">
        <Detail label="Current meeting objection pressure">
          {humanise(content.overallObjectionPressure)}
        </Detail>
      </dl>
      <div className="mt-5 rounded-xl border border-slate-200 bg-slate-50 p-4 sm:p-5">
        <h4 className="text-xs font-bold uppercase tracking-wide text-slate-500">
          Summary
        </h4>
        <p className="mt-2 text-sm leading-6 text-slate-800">
          {content.summary}
        </p>
      </div>
      {empty ? (
        content.summary ===
        "No objections or competitive signals were identified in this meeting." ? null : (
          <EmptyResult>
            No objections or competitive signals were identified in this
            meeting.
          </EmptyResult>
        )
      ) : (
        <div className="mt-6 grid gap-7 xl:grid-cols-2">
          <section aria-labelledby="meeting-objections-heading">
            <h4
              id="meeting-objections-heading"
              className="text-sm font-bold text-slate-950"
            >
              Objections
            </h4>
            {content.objections.length === 0 ? (
              <p className="mt-3 text-sm text-slate-600">
                No objections were identified.
              </p>
            ) : (
              <ol className="mt-2 divide-y divide-slate-100">
                {content.objections.map((item, index) => (
                  <li
                    key={`${index}-${item.objection}`}
                    className="py-5 first:pt-3 last:pb-0"
                  >
                    <p className="text-sm font-bold leading-6 text-slate-950">
                      {item.objection}
                    </p>
                    <dl className="mt-3 grid gap-3 sm:grid-cols-2">
                      <Detail label="Category">
                        {humanise(item.category)}
                      </Detail>
                      <Detail label="Status">{humanise(item.status)}</Detail>
                      <Detail label="Strength">
                        {humanise(item.strength)}
                      </Detail>
                      {item.owner ? (
                        <Detail label="Owner">{item.owner}</Detail>
                      ) : null}
                      <Detail label="Confidence">
                        {formatConfidence(item.confidence)}
                      </Detail>
                    </dl>
                    <Evidence>{item.evidence}</Evidence>
                  </li>
                ))}
              </ol>
            )}
          </section>
          <section aria-labelledby="meeting-competitors-heading">
            <h4
              id="meeting-competitors-heading"
              className="text-sm font-bold text-slate-950"
            >
              Competitors
            </h4>
            {content.competitors.length === 0 ? (
              <p className="mt-3 text-sm text-slate-600">
                No competitors were identified.
              </p>
            ) : (
              <ol className="mt-2 divide-y divide-slate-100">
                {content.competitors.map((item, index) => (
                  <li
                    key={`${index}-${item.name}`}
                    className="py-5 first:pt-3 last:pb-0"
                  >
                    <p className="text-sm font-bold leading-6 text-slate-950">
                      {item.name}
                    </p>
                    <dl className="mt-3 grid gap-3 sm:grid-cols-2">
                      <Detail label="Position">
                        {humanise(item.position)}
                      </Detail>
                      <Detail label="Confidence">
                        {formatConfidence(item.confidence)}
                      </Detail>
                    </dl>
                    <Evidence>{item.evidence}</Evidence>
                  </li>
                ))}
              </ol>
            )}
          </section>
        </div>
      )}
    </div>
  );
}

const signalPolarityClasses = {
  positive: "border-emerald-200 bg-emerald-50 text-emerald-800",
  neutral: "border-slate-200 bg-slate-100 text-slate-700",
  negative: "border-amber-300 bg-amber-100 text-amber-900",
} as const;

const stakeholderCoverageFields = [
  ["economicBuyer", "Economic Buyer"],
  ["decisionMaker", "Decision Maker"],
  ["champion", "Champion"],
  ["technicalBuyer", "Technical Buyer"],
  ["procurement", "Procurement"],
  ["legalSecurity", "Legal / Security"],
] as const;

export function StakeholderIntelligenceView({
  content,
}: {
  content: StakeholderIntelligenceContent | null;
}) {
  if (!content) return <MissingContent />;
  return (
    <div className="mt-5">
      <div className="rounded-xl border border-slate-200 bg-slate-50 p-4 sm:p-5">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <h4 className="text-xs font-bold uppercase tracking-wide text-slate-500">
            Stakeholder summary
          </h4>
          <p className="text-xs font-medium text-slate-600">
            Current meeting evidence · {formatConfidence(content.confidence)}
            confidence
          </p>
        </div>
        <p className="mt-2 text-sm leading-6 text-slate-800">
          {content.stakeholderSummary}
        </p>
      </div>

      <section
        className="mt-6"
        aria-labelledby="stakeholder-role-coverage-heading"
      >
        <h4
          id="stakeholder-role-coverage-heading"
          className="text-sm font-bold text-slate-950"
        >
          Role Coverage
        </h4>
        <dl className="mt-3 grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
          {stakeholderCoverageFields.map(([field, label]) => (
            <div
              key={field}
              className="rounded-lg border border-slate-200 bg-white p-3"
            >
              <dt className="text-xs font-bold uppercase tracking-wide text-slate-500">
                {label}
              </dt>
              <dd className="mt-1 text-sm text-slate-800">
                {stakeholderCoverageLabel(content.roleCoverage[field])}
              </dd>
            </div>
          ))}
        </dl>
      </section>

      {content.stakeholders.length > 0 ? (
        <section className="mt-7" aria-labelledby="stakeholder-list-heading">
          <h4
            id="stakeholder-list-heading"
            className="text-sm font-bold text-slate-950"
          >
            Stakeholders
          </h4>
          <ol className="mt-2 divide-y divide-slate-100">
            {content.stakeholders.map((stakeholder, index) => (
              <li
                key={`${index}-${stakeholder.name}`}
                className="py-5 first:pt-3 last:pb-0"
              >
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div>
                    <p className="text-sm font-bold leading-6 text-slate-950">
                      {stakeholder.name}
                    </p>
                    {stakeholder.organisation ? (
                      <p className="mt-1 text-sm text-slate-600">
                        {stakeholder.organisation}
                      </p>
                    ) : null}
                  </div>
                  <span className="rounded-full border border-slate-300 bg-slate-100 px-2.5 py-1 text-xs font-bold text-slate-800">
                    {stakeholderRoleLabel(stakeholder.role)}
                  </span>
                </div>
                <dl className="mt-4 grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
                  <Detail label="Influence">
                    {humanise(stakeholder.influence)}
                  </Detail>
                  <Detail label="Stance">{humanise(stakeholder.stance)}</Detail>
                  <Detail label="Engagement">
                    {humanise(stakeholder.engagement)}
                  </Detail>
                  <Detail label="Confidence">
                    {formatConfidence(stakeholder.confidence)}
                  </Detail>
                </dl>
                <Evidence>{stakeholder.evidence}</Evidence>
              </li>
            ))}
          </ol>
        </section>
      ) : null}
    </div>
  );
}

function stakeholderCoverageLabel(
  state: StakeholderIntelligenceContent["roleCoverage"][keyof StakeholderIntelligenceContent["roleCoverage"]],
) {
  if (state === "identified") return "Identified in current meeting";
  if (state === "not_identified") return "Not identified";
  if (state === "not_discussed") return "Role not discussed";
  return "Unclear from current meeting";
}

function stakeholderRoleLabel(
  role: StakeholderIntelligenceContent["stakeholders"][number]["role"],
) {
  if (role === "participant" || role === "unknown") return humanise(role);
  return `Likely ${humanise(role)}`;
}

export function NextBestActionView({
  content,
}: {
  content: NextBestActionContent | null;
}) {
  if (!content) return <MissingContent />;
  return (
    <div className="mt-5">
      <div className="rounded-xl border border-emerald-200 bg-emerald-50 p-4 sm:p-5">
        <h4 className="text-xs font-bold uppercase tracking-wide text-emerald-800">
          Overall Recommendation
        </h4>
        <p className="mt-2 text-lg font-bold leading-7 text-slate-950">
          {content.overallRecommendation}
        </p>
        <dl className="mt-4 grid gap-3 sm:grid-cols-2">
          <Detail label="Priority">{humanise(content.priority)}</Detail>
          <Detail label="Confidence">
            {formatConfidence(content.confidence)}
          </Detail>
        </dl>
      </div>

      <section className="mt-6" aria-labelledby="recommendation-reasoning">
        <h4
          id="recommendation-reasoning"
          className="text-sm font-bold text-slate-950"
        >
          Reasoning
        </h4>
        <ul className="mt-3 list-disc space-y-2 pl-5 text-sm leading-6 text-slate-700">
          {content.reasoning.map((reason, index) => (
            <li key={`${index}-${reason}`}>{reason}</li>
          ))}
        </ul>
      </section>

      <section className="mt-7" aria-labelledby="recommended-actions">
        <h4
          id="recommended-actions"
          className="text-sm font-bold text-slate-950"
        >
          Recommended Actions
        </h4>
        <ol className="mt-2 divide-y divide-slate-100">
          {content.recommendedActions.map((recommendation, index) => (
            <li
              key={`${index}-${recommendation.action}`}
              className="py-5 first:pt-3 last:pb-0"
            >
              <div className="flex flex-wrap items-start justify-between gap-3">
                <p className="text-sm font-bold leading-6 text-slate-950">
                  {recommendation.action}
                </p>
                <span className="rounded-full border border-slate-300 bg-slate-100 px-2.5 py-1 text-xs font-bold text-slate-800">
                  {humanise(recommendation.priority)} priority
                </span>
              </div>
              <p className="mt-3 text-sm leading-6 text-slate-700">
                {recommendation.reason}
              </p>
              <dl className="mt-3 grid gap-3 sm:grid-cols-2">
                <Detail label="Confidence">
                  {formatConfidence(recommendation.confidence)}
                </Detail>
                <Detail label="Depends on">
                  {recommendation.dependsOn
                    .map((dependency) => humanise(dependency))
                    .join(", ")}
                </Detail>
              </dl>
            </li>
          ))}
        </ol>
      </section>
    </div>
  );
}

export function DecisionsView({
  content,
}: {
  content: DecisionsContent | null;
}) {
  if (!content) return <MissingContent />;
  if (content.decisions.length === 0)
    return (
      <EmptyResult>No decisions were identified in this meeting.</EmptyResult>
    );
  return (
    <ol className="mt-2 divide-y divide-slate-100">
      {content.decisions.map((item, index) => (
        <li
          key={`${index}-${item.decision}`}
          className="py-5 first:pt-3 last:pb-0"
        >
          <p className="text-sm font-bold leading-6 text-slate-950">
            {item.decision}
          </p>
          <dl className="mt-3 grid gap-3 sm:grid-cols-3">
            {item.owner ? <Detail label="Owner">{item.owner}</Detail> : null}
            <Detail label="Status">{humanise(item.status)}</Detail>
            <Detail label="Confidence">
              {formatConfidence(item.confidence)}
            </Detail>
          </dl>
          <Evidence>{item.evidence}</Evidence>
        </li>
      ))}
    </ol>
  );
}

export function ActionItemsView({
  content,
}: {
  content: ActionItemsContent | null;
}) {
  if (!content) return <MissingContent />;
  if (content.actionItems.length === 0)
    return (
      <EmptyResult>
        No action items were identified in this meeting.
      </EmptyResult>
    );
  return (
    <ol className="mt-2 divide-y divide-slate-100">
      {content.actionItems.map((item, index) => (
        <li key={`${index}-${item.task}`} className="py-5 first:pt-3 last:pb-0">
          <p className="text-sm font-bold leading-6 text-slate-950">
            {item.task}
          </p>
          <dl className="mt-3 grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
            {item.owner ? <Detail label="Owner">{item.owner}</Detail> : null}
            {item.dueDate ? (
              <Detail label="Due date">{formatDueDate(item.dueDate)}</Detail>
            ) : null}
            <Detail label="Priority">{humanise(item.priority)}</Detail>
            <Detail label="Status">{humanise(item.status)}</Detail>
            <Detail label="Confidence">
              {formatConfidence(item.confidence)}
            </Detail>
          </dl>
          <Evidence>{item.evidence}</Evidence>
        </li>
      ))}
    </ol>
  );
}

export function RisksBlockersView({
  content,
}: {
  content: RisksBlockersContent | null;
}) {
  if (!content) return <MissingContent />;
  if (content.risks.length === 0)
    return (
      <EmptyResult>
        No risks or blockers were identified in this meeting.
      </EmptyResult>
    );
  return (
    <ol className="mt-2 divide-y divide-slate-100">
      {content.risks.map((item, index) => (
        <li key={`${index}-${item.risk}`} className="py-5 first:pt-3 last:pb-0">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <p className="text-sm font-bold leading-6 text-slate-950">
              {item.risk}
            </p>
            <span className="rounded-full border border-slate-300 bg-slate-100 px-2.5 py-1 text-xs font-bold text-slate-800">
              {humanise(item.severity)} severity
            </span>
          </div>
          <dl className="mt-3 grid gap-3 sm:grid-cols-3">
            <Detail label="Category">{humanise(item.category)}</Detail>
            {item.owner ? <Detail label="Owner">{item.owner}</Detail> : null}
            <Detail label="Confidence">
              {formatConfidence(item.confidence)}
            </Detail>
          </dl>
          <Evidence>{item.evidence}</Evidence>
        </li>
      ))}
    </ol>
  );
}

export function OpenQuestionsView({
  content,
}: {
  content: OpenQuestionsContent | null;
}) {
  if (!content) return <MissingContent />;
  if (content.openQuestions.length === 0)
    return (
      <EmptyResult>
        No open questions were identified in this meeting.
      </EmptyResult>
    );
  return (
    <ol className="mt-2 divide-y divide-slate-100">
      {content.openQuestions.map((item, index) => (
        <li
          key={`${index}-${item.question}`}
          className="py-5 first:pt-3 last:pb-0"
        >
          <p className="text-sm font-bold leading-6 text-slate-950">
            {item.question}
          </p>
          <dl className="mt-3 grid gap-3 sm:grid-cols-3">
            <Detail label="Importance">{humanise(item.importance)}</Detail>
            {item.owner ? <Detail label="Owner">{item.owner}</Detail> : null}
            <Detail label="Confidence">
              {formatConfidence(item.confidence)}
            </Detail>
          </dl>
          <Evidence>{item.evidence}</Evidence>
        </li>
      ))}
    </ol>
  );
}

function FollowUpEmailView({
  meetingId,
  interactionId,
  privateFollowUpManagedExternally,
  workspaceRefreshKey,
  content,
  tone,
  busy,
  copyStatus,
  onToneChange,
  onCopy,
  onRegenerate,
}: {
  meetingId: string;
  interactionId?: string;
  privateFollowUpManagedExternally: boolean;
  workspaceRefreshKey: number;
  content: FollowUpEmailContent | null;
  tone: FollowUpEmailTone;
  busy: boolean;
  copyStatus: string | null;
  onToneChange: (tone: FollowUpEmailTone) => void;
  onCopy: (content: string) => Promise<void>;
  onRegenerate: () => void;
}) {
  if (privateFollowUpManagedExternally) {
    if (!content) return <MissingContent />;
    const renderedSource = renderFollowUpEmail(content);
    return (
      <div className="mt-5">
        <p className="text-sm leading-6 text-slate-700">
          The editable private follow-up draft is kept with Conversation notes
          above. This completed transcript result remains visible here as a
          read-only source version.
        </p>
        <pre
          aria-label="Generated transcript follow-up source"
          className="mt-4 whitespace-pre-wrap rounded-xl border border-slate-200 bg-slate-50 p-4 font-sans text-sm leading-6 text-slate-800"
        >
          {renderedSource}
        </pre>
        <p className="mt-3 text-xs leading-5 text-slate-600">
          Regenerating prepares a new read-only transcript source. It does not
          replace the private draft or any edits in Conversation notes.
        </p>
        {copyStatus ? (
          <p role="status" className="mt-3 text-sm text-slate-700">
            {copyStatus}
          </p>
        ) : null}
        <div className="mt-4 flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
          <label className="text-sm font-bold text-slate-800">
            Tone
            <select
              className="form-control mt-2 block min-w-44"
              value={tone}
              onChange={(event) =>
                onToneChange(event.target.value as FollowUpEmailTone)
              }
            >
              {tones.map((value) => (
                <option key={value} value={value}>
                  {humanise(value)}
                </option>
              ))}
            </select>
          </label>
          <div className="flex flex-wrap gap-3">
            <button
              type="button"
              className="secondary-button"
              onClick={() => void onCopy(renderedSource)}
            >
              Copy source
            </button>
            <button
              type="button"
              className="primary-button"
              disabled={busy}
              onClick={onRegenerate}
            >
              {busy ? "Requesting…" : "Regenerate source"}
            </button>
          </div>
        </div>
      </div>
    );
  }
  if (interactionId) {
    return (
      <PersistedFollowUpEmailView
        meetingId={meetingId}
        interactionId={interactionId}
        workspaceRefreshKey={workspaceRefreshKey}
        content={content}
        tone={tone}
        busy={busy}
        copyStatus={copyStatus}
        onToneChange={onToneChange}
        onCopy={onCopy}
        onRegenerate={onRegenerate}
      />
    );
  }
  return (
    <LegacyFollowUpEmailView
      meetingId={meetingId}
      content={content}
      tone={tone}
      busy={busy}
      copyStatus={copyStatus}
      onToneChange={onToneChange}
      onCopy={onCopy}
      onRegenerate={onRegenerate}
    />
  );
}

function LegacyFollowUpEmailView({
  meetingId,
  content,
  tone,
  busy,
  copyStatus,
  onToneChange,
  onCopy,
  onRegenerate,
}: {
  meetingId: string;
  content: FollowUpEmailContent | null;
  tone: FollowUpEmailTone;
  busy: boolean;
  copyStatus: string | null;
  onToneChange: (tone: FollowUpEmailTone) => void;
  onCopy: (content: string) => Promise<void>;
  onRegenerate: () => void;
}) {
  const generatedDraft = content ? renderFollowUpEmail(content) : "";
  const [draftSource, setDraftSource] = useState(generatedDraft);
  const [draft, setDraft] = useState(generatedDraft);
  const [saved, setSaved] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [approved, setApproved] = useState(false);
  const [ownerUserId, setOwnerUserId] = useState<string | null>(null);
  const [identityChecking, setIdentityChecking] = useState(false);
  const [ownershipError, setOwnershipError] = useState<string | null>(null);
  const [legacyRecoveryAvailable, setLegacyRecoveryAvailable] = useState(false);
  const [legacyOwnershipBlocked, setLegacyOwnershipBlocked] = useState(false);
  const draftRevision = useRef(0);
  const draftKey = `revenueos:follow-up-draft:${meetingId}`;

  if (draftSource !== generatedDraft) {
    setDraftSource(generatedDraft);
    setDraft(generatedDraft);
    setApproved(false);
    setSaved(false);
    setDirty(false);
  }

  // An action waiting for ownership must still belong to the committed source.
  useLayoutEffect(
    () => () => {
      draftRevision.current += 1;
    },
    [draftKey, generatedDraft],
  );

  useEffect(() => {
    let active = true;
    window.queueMicrotask(() => {
      if (!active) return;
      setLegacyRecoveryAvailable(
        window.localStorage.getItem(draftKey) !== null,
      );
    });
    return () => {
      active = false;
    };
  }, [draftKey, generatedDraft]);

  if (!content) return <MissingContent />;

  async function verifyOwner(): Promise<string | null> {
    if (ownerUserId) return ownerUserId;
    setIdentityChecking(true);
    setOwnershipError(null);
    try {
      const response = await apiRequest<MeResponse>("/api/v1/me");
      if (!response.user?.id) {
        throw new Error("The active user identity is unavailable.");
      }
      setOwnerUserId(response.user.id);
      return response.user.id;
    } catch (reason: unknown) {
      setOwnershipError(
        reason instanceof Error
          ? reason.message
          : "The active user identity could not be verified.",
      );
      return null;
    } finally {
      setIdentityChecking(false);
    }
  }

  async function recoverBrowserDraft() {
    const revisionAtStart = draftRevision.current;
    const verifiedOwnerUserId = await verifyOwner();
    if (!verifiedOwnerUserId || revisionAtStart !== draftRevision.current)
      return;
    const stored = window.localStorage.getItem(draftKey);
    if (!stored) {
      setLegacyRecoveryAvailable(false);
      return;
    }
    try {
      const value = JSON.parse(stored) as {
        draft?: unknown;
        approved?: unknown;
        ownerUserId?: unknown;
      };
      if (
        value.ownerUserId !== verifiedOwnerUserId ||
        typeof value.draft !== "string"
      ) {
        throw new Error("owner_mismatch");
      }
      draftRevision.current += 1;
      setDraft(value.draft);
      setApproved(value.approved === true);
      setSaved(true);
      setDirty(false);
      setLegacyRecoveryAvailable(false);
      setLegacyOwnershipBlocked(false);
    } catch {
      setLegacyRecoveryAvailable(false);
      setLegacyOwnershipBlocked(true);
    }
  }

  async function saveDraft(nextApproved = approved) {
    const revisionAtStart = draftRevision.current;
    const verifiedOwnerUserId = await verifyOwner();
    if (!verifiedOwnerUserId || revisionAtStart !== draftRevision.current)
      return;
    if (window.localStorage.getItem(draftKey) !== null && !saved) {
      setLegacyRecoveryAvailable(true);
      setOwnershipError(
        "Verify and load the existing browser draft before replacing it.",
      );
      return;
    }
    window.localStorage.setItem(
      draftKey,
      JSON.stringify({
        draft,
        approved: nextApproved,
        ownerUserId: verifiedOwnerUserId,
      }),
    );
    setApproved(nextApproved);
    setSaved(true);
    setDirty(false);
  }

  function exportDraft() {
    const url = URL.createObjectURL(new Blob([draft], { type: "text/plain" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = "oryntela-follow-up-draft.txt";
    link.click();
    URL.revokeObjectURL(url);
  }

  return (
    <div className="mt-5">
      <p className="text-xs font-medium text-slate-500">
        {humanise(content.tone)} tone · {formatConfidence(content.confidence)}{" "}
        confidence
      </p>
      {legacyRecoveryAvailable && !saved ? (
        <div className="mt-3 rounded-xl border border-amber-200 bg-amber-50 p-4 text-sm text-amber-950">
          <p>
            A browser draft exists. Its contents stay hidden until Oryntela
            verifies that it belongs to your authenticated user.
          </p>
          <button
            type="button"
            className="secondary-button mt-3"
            disabled={identityChecking}
            onClick={() => void recoverBrowserDraft()}
          >
            {identityChecking ? "Verifying…" : "Verify and load browser draft"}
          </button>
        </div>
      ) : null}
      <p className="mt-3 rounded-xl border border-amber-200 bg-amber-50 p-4 text-sm leading-6 text-amber-950">
        Advisory draft only. Review every statement before customer use. Saving
        keeps this edited draft in this browser under your verified user ID; it
        does not send an email. If this meeting is later linked to an
        interaction, export it first if you need to carry it across safely.
      </p>
      {legacyOwnershipBlocked ? (
        <p role="alert" className="mt-3 text-sm text-amber-900">
          An older browser draft exists, but its owner cannot be verified. It
          has not been displayed or assigned to you.
        </p>
      ) : null}
      {ownershipError ? (
        <p role="alert" className="mt-3 text-sm text-rose-700">
          Browser saving is unavailable because your identity could not be
          verified. You can still copy or export this generated draft.
        </p>
      ) : null}
      <label className="mt-4 block text-sm font-bold text-slate-800">
        Editable follow-up draft
        <textarea
          className="form-control mt-2 min-h-80 py-3 font-mono text-sm leading-6"
          value={draft}
          onChange={(event) => {
            draftRevision.current += 1;
            setDraft(event.target.value);
            setDirty(true);
            setApproved(false);
          }}
        />
      </label>
      <p
        role="status"
        aria-live="polite"
        className="mt-3 text-xs font-semibold text-slate-500"
      >
        Review status: {draft.trim() && approved ? "Reviewed" : "Needs review"}
        {dirty
          ? " · Unsaved edits"
          : saved
            ? " · Saved locally"
            : " · Generated draft not yet saved"}
      </p>
      {copyStatus ? (
        <p role="status" className="mt-4 text-sm text-slate-700">
          {copyStatus}
        </p>
      ) : null}
      <div className="mt-5 flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
        <label className="text-sm font-bold text-slate-800">
          Tone
          <select
            className="form-control mt-2 block min-w-44"
            value={tone}
            onChange={(event) =>
              onToneChange(event.target.value as FollowUpEmailTone)
            }
          >
            {tones.map((value) => (
              <option key={value} value={value}>
                {humanise(value)}
              </option>
            ))}
          </select>
        </label>
        <div className="flex flex-wrap gap-3">
          <button
            type="button"
            className="secondary-button"
            onClick={() => void onCopy(draft)}
          >
            Copy
          </button>
          <button
            type="button"
            className="secondary-button"
            disabled={identityChecking}
            onClick={() => void saveDraft()}
          >
            Save draft
          </button>
          <button
            type="button"
            className="secondary-button"
            disabled={identityChecking || !draft.trim() || approved}
            onClick={() => void saveDraft(true)}
          >
            Mark reviewed
          </button>
          <button
            type="button"
            className="secondary-button"
            onClick={exportDraft}
          >
            Export .txt
          </button>
          <button
            type="button"
            className="primary-button"
            disabled={busy}
            onClick={onRegenerate}
          >
            {busy ? "Requesting…" : "Regenerate"}
          </button>
        </div>
      </div>
    </div>
  );
}

function PersistedFollowUpEmailView({
  meetingId,
  interactionId,
  workspaceRefreshKey,
  content,
  tone,
  busy,
  copyStatus,
  onToneChange,
  onCopy,
  onRegenerate,
}: {
  meetingId: string;
  interactionId: string;
  workspaceRefreshKey: number;
  content: FollowUpEmailContent | null;
  tone: FollowUpEmailTone;
  busy: boolean;
  copyStatus: string | null;
  onToneChange: (tone: FollowUpEmailTone) => void;
  onCopy: (content: string) => Promise<void>;
  onRegenerate: () => void;
}) {
  const generatedDraft = content ? renderFollowUpEmail(content) : "";
  const workspace = useConversationWorkspace({
    interactionId,
    initialFollowUpDraft: generatedDraft,
    refreshKey: workspaceRefreshKey,
  });
  const previousGeneratedDraft = useRef<string | null>(null);
  const [regeneratedDraft, setRegeneratedDraft] = useState<string | null>(null);
  const legacyKey = `revenueos:follow-up-draft:${meetingId}`;
  const [legacyRecoveryAvailable, setLegacyRecoveryAvailable] = useState(false);
  const [legacyOwnershipBlocked, setLegacyOwnershipBlocked] = useState(false);

  useEffect(() => {
    if (!content) return;
    if (previousGeneratedDraft.current === null) {
      previousGeneratedDraft.current = generatedDraft;
      return;
    }
    if (previousGeneratedDraft.current !== generatedDraft) {
      previousGeneratedDraft.current = generatedDraft;
      setRegeneratedDraft(generatedDraft);
    }
  }, [content, generatedDraft]);

  useEffect(() => {
    let active = true;
    window.queueMicrotask(() => {
      if (!active || workspace.workspace === null) return;
      const stored = window.localStorage.getItem(legacyKey);
      if (stored === null) return;
      try {
        const parsed = JSON.parse(stored) as { ownerUserId?: unknown };
        const owned = parsed.ownerUserId === workspace.workspace.ownerUserId;
        setLegacyRecoveryAvailable(owned);
        setLegacyOwnershipBlocked(!owned);
      } catch {
        setLegacyOwnershipBlocked(true);
      }
    });
    return () => {
      active = false;
    };
  }, [legacyKey, workspace.workspace]);

  if (!content) return <MissingContent />;

  async function recoverLegacyDraft() {
    const stored = window.localStorage.getItem(legacyKey);
    if (!stored) return;
    try {
      const parsed = JSON.parse(stored) as {
        draft?: unknown;
        approved?: unknown;
        ownerUserId?: unknown;
      };
      if (
        typeof parsed.draft !== "string" ||
        parsed.ownerUserId !== workspace.workspace?.ownerUserId
      )
        return;
      workspace.setValues((current) => ({
        ...current,
        followUpDraft: parsed.draft as string,
        followUpReviewed: parsed.approved === true,
      }));
      const saved = await workspace.save(
        {
          followUpDraft: parsed.draft,
          followUpReviewed: parsed.approved === true,
        },
        { importFromBrowser: true },
      );
      if (saved) {
        clearLegacyRecovery();
      }
    } catch {
      // Keep malformed legacy content isolated in the browser for manual recovery.
    }
  }

  function clearLegacyRecovery() {
    window.localStorage.removeItem(legacyKey);
    setLegacyRecoveryAvailable(false);
    setLegacyOwnershipBlocked(false);
  }

  function exportDraft() {
    const url = URL.createObjectURL(
      new Blob([workspace.values.followUpDraft], { type: "text/plain" }),
    );
    const link = document.createElement("a");
    link.href = url;
    link.download = "oryntela-follow-up-draft.txt";
    link.click();
    URL.revokeObjectURL(url);
  }

  const workspaceActionDisabled =
    workspace.loading ||
    workspace.saveState === "saving" ||
    workspace.saveState === "conflict" ||
    workspace.conflictRecovery.state !== "idle";
  const followUpHasContent = workspace.values.followUpDraft.trim().length > 0;
  const followUpReviewed =
    followUpHasContent && workspace.values.followUpReviewed;

  return (
    <div className="mt-5">
      <p className="text-xs font-medium text-slate-500">
        {humanise(content.tone)} tone · {formatConfidence(content.confidence)}{" "}
        confidence
      </p>
      <p className="mt-3 rounded-xl border border-amber-200 bg-amber-50 p-4 text-sm leading-6 text-amber-950">
        Advisory draft only. Review every statement before customer use. Saving
        keeps this draft private to your Oryntela user; it never sends an email.
      </p>
      <label className="mt-4 block text-sm font-bold text-slate-800">
        Editable follow-up draft
        <textarea
          className="form-control mt-2 min-h-80 py-3 font-mono text-sm leading-6"
          disabled={workspace.loading}
          value={workspace.values.followUpDraft}
          onChange={(event) =>
            workspace.setValues((current) => ({
              ...current,
              followUpDraft: event.target.value,
              followUpReviewed: false,
            }))
          }
        />
      </label>
      <p
        role="status"
        aria-live="polite"
        className="mt-3 text-xs font-semibold text-slate-500"
      >
        Review status: {followUpReviewed ? "Reviewed" : "Needs review"}
        {workspace.saveState === "saving"
          ? " · Saving…"
          : workspace.saveState === "saved"
            ? " · Saved privately"
            : " · Save required"}
      </p>
      {legacyRecoveryAvailable ? (
        <button
          type="button"
          className="secondary-button mt-3"
          disabled={
            workspace.loading ||
            workspace.saveState === "saving" ||
            workspace.saveState === "conflict"
          }
          onClick={() => void recoverLegacyDraft()}
        >
          Import earlier browser draft
        </button>
      ) : null}
      {legacyOwnershipBlocked ? (
        <p className="mt-3 text-sm text-amber-900">
          An older browser-only draft exists, but its owner cannot be verified,
          so Oryntela will not import or display it. Use Export .txt in the
          browser-only view before linking if you need a manual recovery copy.
        </p>
      ) : null}
      {regeneratedDraft !== null ? (
        <div
          role="status"
          className="mt-3 rounded-xl border border-sky-200 bg-sky-50 p-4 text-sm text-sky-950"
        >
          <p>
            A regenerated version is ready. Your current draft has not been
            replaced.
          </p>
          <button
            type="button"
            className="secondary-button mt-3"
            disabled={workspace.loading || workspace.workspace === null}
            onClick={() => {
              if (workspace.loading || workspace.workspace === null) return;
              workspace.setValues((current) => ({
                ...current,
                followUpDraft: regeneratedDraft,
                followUpReviewed: false,
              }));
              setRegeneratedDraft(null);
            }}
          >
            Use regenerated draft
          </button>
        </div>
      ) : null}
      <ConversationWorkspaceConflictRecovery
        idPrefix={`intelligence-follow-up-conflict-${interactionId}`}
        controller={workspace}
        fields={FOLLOW_UP_CONFLICT_FIELDS}
        reviewedValues={{
          followUpDraft: workspace.values.followUpDraft,
          followUpReviewed: workspace.values.followUpReviewed,
        }}
        saveLabel="Save reviewed follow-up"
        latestLabel="Use latest saved draft"
        onSaved={() => {
          if (workspace.conflictRecovery.importFromBrowser) {
            clearLegacyRecovery();
          }
        }}
      />
      {workspace.error && workspace.saveState !== "conflict" ? (
        <div role="alert" className="mt-3 text-sm text-rose-800">
          <p>{workspace.error}</p>
        </div>
      ) : null}
      {copyStatus ? (
        <p role="status" className="mt-4 text-sm text-slate-700">
          {copyStatus}
        </p>
      ) : null}
      <div className="mt-5 flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
        <label className="text-sm font-bold text-slate-800">
          Tone
          <select
            className="form-control mt-2 block min-w-44"
            value={tone}
            onChange={(event) =>
              onToneChange(event.target.value as FollowUpEmailTone)
            }
          >
            {tones.map((value) => (
              <option key={value} value={value}>
                {humanise(value)}
              </option>
            ))}
          </select>
        </label>
        <div className="flex flex-wrap gap-3">
          <button
            type="button"
            className="secondary-button"
            onClick={() => void onCopy(workspace.values.followUpDraft)}
          >
            Copy
          </button>
          <button
            type="button"
            className="secondary-button"
            disabled={workspaceActionDisabled}
            onClick={() => void workspace.save()}
          >
            Save draft
          </button>
          <button
            type="button"
            className="secondary-button"
            disabled={
              workspaceActionDisabled || !followUpHasContent || followUpReviewed
            }
            onClick={() => void workspace.save({ followUpReviewed: true })}
          >
            Mark reviewed
          </button>
          <button
            type="button"
            className="secondary-button"
            onClick={exportDraft}
          >
            Export .txt
          </button>
          <button
            type="button"
            className="primary-button"
            disabled={busy}
            onClick={onRegenerate}
          >
            {busy ? "Requesting…" : "Regenerate"}
          </button>
        </div>
      </div>
    </div>
  );
}

function Detail({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div>
      <dt className="text-xs font-bold uppercase tracking-wide text-slate-500">
        {label}
      </dt>
      <dd className="mt-1 text-sm text-slate-800">{children}</dd>
    </div>
  );
}

function Evidence({ children }: { children: ReactNode }) {
  return (
    <p className="mt-4 text-sm leading-6 text-slate-600">
      <span className="font-bold text-slate-700">Evidence: </span>
      {children}
    </p>
  );
}

function EmptyResult({ children }: { children: ReactNode }) {
  return <p className="mt-5 text-sm text-slate-700">{children}</p>;
}

function MissingContent() {
  return (
    <p role="alert" className="mt-5 text-sm text-rose-800">
      Completed content is unavailable. Try refreshing the workspace.
    </p>
  );
}

function EmailList({ title, items }: { title: string; items: string[] }) {
  if (items.length === 0) return null;
  return (
    <section className="mt-5" aria-label={title}>
      <h4 className="font-bold text-slate-950">{title}</h4>
      <ul className="mt-2 list-disc space-y-1 pl-5">
        {items.map((item, index) => (
          <li key={`${index}-${item}`}>{item}</li>
        ))}
      </ul>
    </section>
  );
}

function shouldQueueComposers(workspace: MeetingIntelligenceResponse) {
  const followUpEmailReady =
    workspace.followUpEmail.state === "not_generated" &&
    workspace.followUpEmail.generationAvailable &&
    [
      workspace.executiveSummary,
      workspace.decisions,
      workspace.actionItems,
      workspace.openQuestions,
    ].every((capability) => capability.state === "completed");
  const nextBestActionReady =
    workspace.nextBestAction.state === "not_generated" &&
    workspace.nextBestAction.generationAvailable &&
    [
      workspace.executiveSummary,
      workspace.buyingSignals,
      workspace.objectionsCompetitiveSignals,
      workspace.stakeholderIntelligence,
      workspace.decisions,
      workspace.actionItems,
      workspace.risksBlockers,
      workspace.openQuestions,
    ].every((capability) => capability.state === "completed");
  return followUpEmailReady || nextBestActionReady;
}

function isActive(workspace: MeetingIntelligenceResponse) {
  return workspace.progress.queued > 0 || workspace.progress.processing > 0;
}

function formatConfidence(value: number) {
  return `${Math.round(value * 100)}%`;
}

function formatDueDate(value: string) {
  return new Intl.DateTimeFormat("en-AU", {
    dateStyle: "medium",
    timeZone: "UTC",
  }).format(new Date(`${value}T00:00:00Z`));
}

function renderFollowUpEmail(content: FollowUpEmailContent) {
  const sections = [
    `Subject: ${content.subject}`,
    content.greeting,
    content.summary,
    renderPlainTextList("Decisions", content.decisions),
    renderPlainTextList("Action Items", content.actionItems),
    renderPlainTextList("Open Questions", content.openQuestions),
    content.closing,
  ];
  return sections.filter((section) => section.length > 0).join("\n\n");
}

function renderPlainTextList(title: string, items: string[]) {
  if (items.length === 0) return "";
  return `${title}:\n${items.map((item) => `- ${item}`).join("\n")}`;
}
