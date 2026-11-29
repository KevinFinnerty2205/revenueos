import { expect, test } from "@playwright/test";
import type { RecordingSession } from "@revenueos/shared";

test.use({
  launchOptions: {
    args: [
      "--use-fake-device-for-media-stream",
      "--use-fake-ui-for-media-stream",
    ],
  },
});

const interactionId = "interaction-live";
const stoppedLiveMessage =
  "Live Intelligence is stopped and its provisional state is frozen for final review.";

const plannedInteraction = {
  id: interactionId,
  organisationId: "organisation-1",
  companyId: "company-1",
  opportunityId: "opportunity-1",
  contactId: null,
  meetingId: "meeting-live",
  interactionType: "face_to_face_meeting",
  lifecycleStatus: "planned",
  title: "Synthetic expansion review",
  scheduledStartAt: "2026-08-15T01:00:00Z",
  scheduledEndAt: "2026-08-15T02:00:00Z",
  actualStartAt: null,
  actualEndAt: null,
  timezone: "Australia/Sydney",
  creationOrigin: "manual",
  callDirection: null,
  callOutcome: null,
  meetingPlatform: null,
  meetingUrl: null,
  externalMeetingId: null,
  captureSource: null,
  ingestionState: null,
  durationSeconds: null,
  captureMethods: [],
  intelligenceState: "not_ready",
  recordingAvailable: false,
  createdByUserId: "user-1",
  briefState: "completed",
  briefGeneratedAt: "2026-08-15T00:30:00Z",
  createdAt: "2026-08-15T00:00:00Z",
  updatedAt: "2026-08-15T00:00:00Z",
};

const source = {
  transcriptVersionId: "transcript-version-live",
  sequenceStart: 4,
  sequenceEnd: 4,
};

const buyingSignal = {
  id: "signal-buying",
  signalType: "buying_signal",
  statement: "The customer said the team is ready to move forward.",
  lifecycleStatus: "detected",
  provisional: true,
  priority: "high",
  evidenceStrength: "customer_attributed",
  resolutionStatus: "pending",
  source,
  detectedAt: "2026-08-15T01:15:00Z",
  lastUpdatedAt: "2026-08-15T01:15:00Z",
  supersededBy: null,
};

const riskSignal = {
  id: "signal-risk",
  signalType: "risk",
  statement: "Security review may take four weeks.",
  lifecycleStatus: "detected",
  provisional: true,
  priority: "high",
  evidenceStrength: "speaker_uncertain",
  resolutionStatus: "pending",
  source: { ...source, sequenceStart: 5, sequenceEnd: 5 },
  detectedAt: "2026-08-15T01:16:00Z",
  lastUpdatedAt: "2026-08-15T01:16:00Z",
  supersededBy: null,
};

function liveResponse(
  state: "available" | "active" | "completed",
  options: { processed?: boolean; reconciled?: boolean } = {},
) {
  const active = state !== "available";
  const signals = options.processed ? [buyingSignal, riskSignal] : [];
  return {
    interactionId,
    organisationId: plannedInteraction.organisationId,
    availability: "available",
    state,
    safeMessage:
      state === "available"
        ? "An authorised progressive transcript is available. Live Intelligence is optional and provisional."
        : state === "active"
          ? "Live signals are provisional, may change and need post-interaction review."
          : "Final intelligence is authoritative; live signals are retained only for reconciliation.",
    sourceKind: "progressive_transcript",
    sessionId: active ? "live-session-1" : null,
    signals: options.reconciled
      ? [
          {
            ...buyingSignal,
            lifecycleStatus: "promoted_candidate",
            resolutionStatus: "confirmed",
          },
          { ...riskSignal, resolutionStatus: "unsupported" },
        ]
      : signals,
    objectives: active
      ? [
          {
            itemType: "objective",
            itemIndex: 0,
            label: "Agree the rollout plan.",
            progressStatus: options.processed
              ? "possibly_addressed"
              : "unresolved",
          },
        ]
      : [],
    openQuestions: active
      ? [
          {
            itemType: "open_question",
            itemIndex: 0,
            label: "Who owns security approval?",
            progressStatus: "unresolved",
          },
        ]
      : [],
    reconciliation: options.reconciled
      ? { confirmed: 1, revised: 0, unsupported: 1, unresolved: 0 }
      : null,
    generatedAt: options.processed ? "2026-08-15T01:16:00Z" : null,
    updatedAt: active ? "2026-08-15T01:16:00Z" : null,
    nextPollSeconds: 5,
  };
}

function emptyWorkspace() {
  return {
    exists: false,
    interactionId,
    organisationId: plannedInteraction.organisationId,
    ownerUserId: plannedInteraction.createdByUserId,
    lockVersion: 0,
    liveNotes: null,
    enhancedNotes: null,
    followUpDraft: null,
    followUpReviewed: false,
    generationFingerprint: null,
    generationState: "not_started",
    generationId: null,
    generationTranscriptVersion: null,
    generationPersonalNotesState: "not_included",
    generationFailureCode: null,
    generationRetryAvailable: false,
    generationUpdateAvailable: false,
    generationCompletedAt: null,
    importedFromBrowserAt: null,
    updatedAt: null,
  };
}

test("optional Live Companion progresses and reconciles without exposing raw source data", async ({
  page,
}) => {
  let interaction: Record<string, unknown> = { ...plannedInteraction };
  let live = liveResponse("available");
  let liveIdentityAvailable = false;
  let markers: Array<Record<string, unknown>> = [];

  await page.route("http://localhost:8000/api/v1/me", async (route) => {
    await route.fulfill({
      json: {
        organisation: { id: "organisation-1" },
        user: { id: "user-1" },
      },
    });
  });
  await page.route(
    "http://localhost:8000/api/v1/beta/capabilities",
    async (route) => {
      await route.fulfill({
        json: {
          featureFlags: {
            aiCompanion: true,
            aiDebrief: true,
            voiceJournal: true,
            visualEvidence: false,
            recordingCapture: false,
            onlineMeetingCapture: false,
            liveInteractionIntelligence: true,
          },
          noticeVersion: 1,
          maxTranscriptCharacters: 200000,
        },
      });
    },
  );
  await page.route(
    `http://localhost:8000/api/v1/interactions/${interactionId}**`,
    async (route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      if (path.endsWith("/companion/brief")) {
        await route.fulfill({ json: completedBrief() });
        return;
      }
      if (path.endsWith("/personal-workspace")) {
        await route.fulfill({ json: emptyWorkspace() });
        return;
      }
      if (path.endsWith("/companion/markers")) {
        if (request.method() === "POST") {
          const marker = {
            id: "marker-live-1",
            interactionId,
            createdByUserId: "user-1",
            markerType: request.postDataJSON().markerType,
            recordingOffsetMs: null,
            createdAt: "2026-08-15T01:17:00Z",
          };
          markers = [marker];
          await route.fulfill({
            status: 201,
            json: { ...marker, createdByUserId: "unverified-user" },
          });
        } else {
          await route.fulfill({ json: markers });
        }
        return;
      }
      if (path.endsWith("/live-intelligence/start")) {
        live = liveResponse("active");
        await route.fulfill({ json: live });
        return;
      }
      if (path.endsWith("/live-intelligence/process")) {
        live = liveResponse("active", { processed: true });
        await route.fulfill({
          json: { ...live, processed: true, newSegmentCount: 2 },
        });
        return;
      }
      if (path.endsWith("/live-intelligence/reconcile")) {
        live = liveResponse("completed", { processed: true, reconciled: true });
        await route.fulfill({ json: { ...live, reconciled: true } });
        return;
      }
      if (path.endsWith("/live-intelligence")) {
        const json = !liveIdentityAvailable
          ? {
              ...live,
              organisationId: "different-organisation",
              safeMessage: "Foreign Live Intelligence fixture",
            }
          : live;
        await route.fulfill({ json });
        return;
      }
      if (path.endsWith("/start")) {
        interaction = {
          ...interaction,
          lifecycleStatus: "in_progress",
          actualStartAt: "2026-08-15T01:00:00Z",
        };
        await route.fulfill({ json: interaction });
        return;
      }
      if (path.endsWith("/complete")) {
        interaction = {
          ...interaction,
          lifecycleStatus: "completed",
          actualEndAt: "2026-08-15T02:00:00Z",
        };
        if (live.state === "active") {
          live = {
            ...live,
            state: "completed",
            safeMessage: stoppedLiveMessage,
          };
        }
        await route.fulfill({ json: interaction });
        return;
      }
      await route.fulfill({ json: interaction });
    },
  );

  await page.goto(`/conversations/${interactionId}/workspace`);
  const liveRetry = page.getByRole("button", {
    name: "Try again",
    exact: true,
  });
  await expect(liveRetry).toBeVisible();
  await expect(page.getByText("Foreign Live Intelligence fixture")).toHaveCount(
    0,
  );
  if (process.env.CAPTURE_LIVE_IDENTITY_RECOVERY_SCREENSHOT === "1") {
    await page.screenshot({
      path: "../../docs/07-sprints/assets/live-intelligence-identity-recovery.png",
      fullPage: true,
    });
  }
  liveIdentityAvailable = true;
  await liveRetry.click();
  await expect(page.getByText("Live Intelligence is available")).toBeVisible();
  await page.getByRole("button", { name: "Start interaction" }).click();
  await page
    .getByRole("button", { name: "Continue without recording" })
    .click();
  await page.getByRole("button", { name: "Enable Live Intelligence" }).click();

  const companion = page.getByRole("region", { name: "Live Companion" });
  await expect(companion.getByText("Provisional · needs review")).toBeVisible();
  await expect(companion.getByText("Suggested next question")).toBeVisible();
  await expect(
    companion.getByText(/Who owns security approval/).first(),
  ).toBeVisible();
  await expect(
    companion.getByText("Agree the rollout plan. — Possibly addressed"),
  ).toBeVisible({ timeout: 12_000 });
  await expect(companion.getByText("Possible buying signal")).toBeVisible();
  await expect(companion.getByText("Possible risk")).toBeVisible();
  await expect(
    companion.getByText(/speaker identity is uncertain/i),
  ).toBeVisible();

  await page.getByRole("button", { name: "Add marker" }).click();
  await page.getByRole("button", { name: "Important" }).click();
  const markerRecovery = page.getByRole("button", { name: "Refresh markers" });
  await expect(markerRecovery).toBeVisible();
  const notes = page.getByLabel("Private live notes");
  await expect(notes).toBeEnabled();
  await expect(
    page.getByText(/The marker change could not be confirmed/),
  ).toBeVisible();
  const savedMarker = page.getByRole("button", {
    name: "Remove Important Moment marker",
  });
  await expect(savedMarker).toHaveCount(0);
  if (process.env.CAPTURE_COMPANION_MARKER_RECOVERY_SCREENSHOT === "1") {
    await page.screenshot({
      path: "../../docs/07-sprints/assets/companion-marker-recovery.png",
      fullPage: true,
    });
  }
  await markerRecovery.click();
  await expect(savedMarker).toBeVisible();
  await expect(notes).toBeEnabled();
  await page.getByRole("button", { name: "End interaction" }).click();
  await expect(companion.getByText(stoppedLiveMessage)).toBeVisible();
  await page
    .getByRole("button", { name: "Compare with final intelligence" })
    .click();
  await expect(
    companion.getByText(
      "1 confirmed · 0 revised · 1 unsupported · 0 unresolved",
    ),
  ).toBeVisible();
  await expect(companion.getByText("Final review: confirmed")).toBeVisible();
  await expect(companion.getByText("Final review: unsupported")).toBeVisible();

  for (const prohibited of [
    "raw transcript",
    "provider request",
    "confidence",
    "deal score",
  ]) {
    await expect(page.getByText(new RegExp(prohibited, "i"))).toHaveCount(0);
  }

  await page.getByRole("button", { name: "Collapse" }).click();
  await expect(
    companion.getByRole("heading", { name: "Emerging" }),
  ).toHaveCount(0);
  await page.getByRole("button", { name: "Show" }).click();
  await expect(
    companion.getByRole("heading", { name: "Emerging" }),
  ).toBeVisible();

  if (process.env.CAPTURE_WO_020_SCREENSHOT === "1") {
    await page.screenshot({
      path: "../../docs/07-sprints/assets/wo-020-live-interaction-intelligence.png",
      fullPage: true,
    });
  }

  await page.reload();
  await expect(
    page.getByText("1 confirmed · 0 revised · 1 unsupported · 0 unresolved"),
  ).toBeVisible();
});

test("offers explicit enablement after the first final turn and clears it after confirmed cancellation", async ({
  page,
}) => {
  const prefix = `/api/v1/interactions/${interactionId}`;
  const recordingId = "recording-live-source";
  const sessionId = "progressive-live-source";
  const startedAt = plannedInteraction.scheduledStartAt;
  const recording: RecordingSession = {
    id: recordingId,
    interactionId,
    captureSessionId: "capture-live-source",
    recordingType: "live_audio_recording",
    recordingSource: null,
    lifecycleStatus: "created",
    consentState: "acknowledged",
    startedAt: null,
    stoppedAt: null,
    durationSeconds: null,
    expectedMimeType: "audio/webm",
    finalMimeType: null,
    totalBytes: 0,
    chunkCount: 0,
    uploadCompletedAt: null,
    transcriptionStatus: "disabled",
    transcriptionAttempts: 0,
    failureCode: null,
    autoIntelligenceStatus: "disabled",
    sessionExpiresAt: "2099-11-18T03:00:00Z",
    providerMode: "mock",
    externalProcessing: false,
    createdAt: startedAt,
    updatedAt: startedAt,
  };
  let interactionStarted = false;
  let nextAudioSequence = 0;
  let releaseFinal = false;
  let sourceAvailable = false;
  let liveStarts = 0;
  let recordingCancelled = false;

  await page.route("http://localhost:8000/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/api/v1/me") {
      return route.fulfill({
        json: {
          organisation: { id: plannedInteraction.organisationId },
          user: { id: plannedInteraction.createdByUserId },
        },
      });
    }
    if (path === "/api/v1/beta/capabilities") {
      return route.fulfill({
        json: {
          featureFlags: {
            aiCompanion: true,
            recordingCapture: true,
            progressiveTranscription: true,
            liveInteractionIntelligence: true,
          },
          noticeVersion: 1,
          maxTranscriptCharacters: 200000,
        },
      });
    }
    if (path === `${prefix}/personal-workspace`) {
      return route.fulfill({ json: emptyWorkspace() });
    }
    if (path === `${prefix}/companion/brief`) {
      return route.fulfill({ json: completedBrief() });
    }
    if (path === `${prefix}/companion/markers`) {
      return route.fulfill({ json: [] });
    }
    if (path === `${prefix}/recordings`) {
      return request.method() === "POST"
        ? route.fulfill({ status: 201, json: recording })
        : route.fulfill({ json: [] });
    }
    if (path === `${prefix}/recordings/${recordingId}/start`) {
      return route.fulfill({
        json: { ...recording, lifecycleStatus: "recording", startedAt },
      });
    }
    if (path === `${prefix}/recordings/${recordingId}/cancel`) {
      recordingCancelled = true;
      sourceAvailable = false;
      return route.fulfill({
        json: { ...recording, lifecycleStatus: "cancelled", startedAt },
      });
    }
    if (path.startsWith(`${prefix}/progressive-transcription/sessions`)) {
      if (path.endsWith("/audio")) {
        const { sequenceNumber } = request.postDataJSON() as {
          sequenceNumber: number;
        };
        nextAudioSequence = sequenceNumber + 1;
      }
      const audioReceived = nextAudioSequence > 0;
      sourceAvailable = audioReceived && releaseFinal && !recordingCancelled;
      return route.fulfill({
        json: {
          sessionId,
          interactionId,
          recordingSessionId: recordingId,
          lifecycle: path.endsWith("/cancel") ? "cancelled" : "capturing",
          nextAudioSequence,
          events: audioReceived
            ? [
                {
                  eventId: sourceAvailable ? "final-turn" : "partial-turn",
                  streamId: sessionId,
                  providerName: "synthetic-fixture",
                  itemId: "turn",
                  sourceAudioSequence: 0,
                  itemIndex: 0,
                  revision: sourceAvailable ? 2 : 1,
                  kind: sourceAvailable ? "final" : "partial",
                  text: sourceAvailable ? "First final turn." : "Partial turn",
                  startMs: 0,
                  endMs: 4_000,
                  speakerLabel: null,
                },
              ]
            : [],
        },
      });
    }
    if (path === `${prefix}/live-intelligence`) {
      return route.fulfill({
        json: sourceAvailable
          ? liveResponse("available")
          : {
              ...liveResponse("available"),
              availability: "unavailable",
              state: "unavailable",
              sourceKind: null,
              safeMessage: recordingCancelled
                ? "Live Intelligence is unavailable without an authorised progressive source. Use Debrief afterwards."
                : "Waiting for an authorised progressive source.",
            },
      });
    }
    if (path === `${prefix}/live-intelligence/start`) {
      liveStarts += 1;
      return route.fulfill({
        json: liveResponse("active", { processed: true }),
      });
    }
    if (path === `${prefix}/start`) interactionStarted = true;
    if (path === prefix || path === `${prefix}/start`) {
      return route.fulfill({
        json: interactionStarted
          ? {
              ...plannedInteraction,
              lifecycleStatus: "in_progress",
              actualStartAt: startedAt,
            }
          : plannedInteraction,
      });
    }
    return route.fulfill({ status: 404, json: {} });
  });

  await page.goto(`/conversations/${interactionId}/workspace`);
  const unavailable = page.getByRole("heading", {
    name: "Live Intelligence unavailable",
  });
  await expect(unavailable).toBeVisible();
  await page.getByRole("button", { name: "Start interaction" }).click();
  await page.getByRole("button", { name: "Record interaction" }).click();
  await page.getByRole("checkbox", { name: /I confirm participants/ }).check();
  await page.getByRole("button", { name: "Start recording" }).click();
  await expect(page.getByText("Partial turn", { exact: true })).toBeVisible({
    timeout: 12_000,
  });
  await expect(unavailable).toBeVisible();
  const enable = page.getByRole("button", {
    name: "Enable Live Intelligence",
  });
  await expect(enable).toHaveCount(0);

  releaseFinal = true;
  await expect(
    page.getByText("First final turn.", { exact: true }),
  ).toBeVisible();
  await expect(enable).toBeVisible();
  expect(liveStarts).toBe(0);

  if (process.env.CAPTURE_LIVE_SOURCE_HANDOFF_SCREENSHOT === "1") {
    await page
      .getByRole("region", { name: "Live Intelligence is available" })
      .screenshot({
        path: "../../docs/07-sprints/assets/live-intelligence-first-source.png",
      });
  }

  await enable.click();
  await expect(
    page.getByRole("region", { name: "Live Companion" }),
  ).toBeVisible();
  expect(liveStarts).toBe(1);

  const notes = page.getByLabel("Private live notes");
  await notes.fill("Private note that survives cancellation.");
  await page.getByRole("button", { name: "Cancel recording" }).click();
  await expect(unavailable).toBeVisible();
  await expect(
    page.getByRole("region", { name: "Live Companion" }),
  ).toHaveCount(0);
  await expect(notes).toHaveValue("Private note that survives cancellation.");
  expect(liveStarts).toBe(1);

  if (process.env.CAPTURE_LIVE_SOURCE_RETIREMENT_SCREENSHOT === "1") {
    await page
      .getByRole("region", { name: "Live Intelligence unavailable" })
      .screenshot({
        path: "../../docs/07-sprints/assets/live-intelligence-source-retired.png",
      });
  }
});

function completedBrief() {
  return {
    interactionId,
    state: "completed",
    generationAvailable: true,
    unavailableReason: null,
    safeMessage: null,
    generatedAt: "2026-08-15T00:30:00Z",
    reviewed: true,
    reviewedAt: "2026-08-15T00:35:00Z",
    priorVersions: [],
    sourceLabels: ["Interaction details", "Opportunity record"],
    brief: {
      interactionId,
      interactionType: "face_to_face_meeting",
      briefVersion: 1,
      headline: "Agree a safe rollout path.",
      accountContext: "Synthetic evaluation-stage account.",
      recentChanges: [],
      objectives: [
        {
          objective: "Agree the rollout plan.",
          priority: "high",
          reason: "The date is unresolved.",
        },
      ],
      questionsToAsk: [
        {
          question: "Who owns security approval?",
          purpose: "Clarify ownership.",
          priority: "high",
        },
      ],
      stakeholderFocus: [],
      openCommitments: [],
      risksToWatch: [
        { risk: "Security timing may delay rollout.", severity: "high" },
      ],
      successCriteria: ["A rollout owner and date are agreed."],
      interactionGuidance: "Use the authorised progressive source only.",
      confidence: 0.82,
      companyName: "Synthetic Account",
      opportunityName: "Expansion",
      participants: [],
      nextBestAction: "Confirm the rollout owner.",
    },
  };
}
