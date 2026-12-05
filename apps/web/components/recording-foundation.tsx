"use client";

import type {
  InteractionLifecycleStatus,
  InteractionType,
  RecordingChunkUpload,
  RecordingMimeType,
  RecordingSession,
  RecordingTranscription,
} from "@revenueos/shared";
import Link from "next/link";
import {
  type MouseEvent as ReactMouseEvent,
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { apiRequest, apiUpload } from "@/lib/api";
import {
  acquireBrowserAudioCapture,
  BrowserAudioCaptureError,
  browserAudioCaptureSupport,
  type BrowserAudioCaptureMode,
  type BrowserAudioCaptureSession,
  type BrowserAudioCaptureSupport,
  type BrowserAudioInterruptionReason,
  type BrowserAudioSourceState,
} from "@/lib/browser-audio-capture";
import {
  type ProgressiveTranscriptEvent,
  type ProgressiveTranscriptionCapture,
  startProgressiveTranscriptionCapture,
} from "@/lib/progressive-transcription-capture";
import {
  assertRecordingChunkCompletionIdentity,
  assertRecordingChunkUploadIdentity,
  verifyRestoredRecordingChunks,
  type RecordingChunkCompletion,
} from "@/lib/recording-chunk-upload";
import {
  decodeRecordingSessionForInteraction,
  decodeRecordingSessionsForInteraction,
  isUnfinishedBrowserRecording,
  RecordingSessionIdentityError,
  validateCreatedRecordingSession,
  validateRecordingSession,
  validateRecordingTranscription,
} from "@/lib/recording-session-identity";
import { useRecordingNavigationGuard } from "@/lib/use-conversation-navigation-guard";

const MIME_PREFERENCES = [
  "audio/webm;codecs=opus",
  "audio/mp4;codecs=mp4a.40.2",
  "audio/mp4",
] as const;
const CHUNK_INTERVAL_MS = 5_000;
const NOTICE_VERSION = 1;
const UPLOAD_RETRY_DELAYS_MS = [0, 300, 1_000] as const;
const CANCELLABLE_RECORDING_STATES = new Set<
  RecordingSession["lifecycleStatus"]
>(["created", "recording", "uploading", "failed"]);
const MAX_VISIBLE_PROGRESSIVE_ITEMS = 120;

function isUnfinishedUpload(recording: RecordingSession): boolean {
  return ["created", "recording", "uploading"].includes(
    recording.lifecycleStatus,
  );
}

function isFinalizedUpload(recording: RecordingSession): boolean {
  return ["uploaded", "transcribing", "completed"].includes(
    recording.lifecycleStatus,
  );
}

function validateFinalizedRecording(
  value: unknown,
  current: RecordingSession,
): RecordingSession {
  const finalised = validateRecordingSession(
    decodeRecordingSessionForInteraction(value, current.interactionId),
    current,
    { finalMimeState: "finalised" },
  );
  if (!isFinalizedUpload(finalised)) {
    throw new RecordingSessionIdentityError();
  }
  return finalised;
}

export function reconcileProgressiveTranscriptEvents(
  current: readonly ProgressiveTranscriptEvent[],
  incoming: readonly ProgressiveTranscriptEvent[],
): ProgressiveTranscriptEvent[] {
  const byItem = new Map(current.map((event) => [event.itemId, event]));
  for (const event of incoming) {
    const prior = byItem.get(event.itemId);
    if (
      !prior ||
      event.revision > prior.revision ||
      (event.revision === prior.revision &&
        event.kind === "final" &&
        prior.kind !== "final")
    ) {
      byItem.set(event.itemId, event);
    }
  }
  return [...byItem.values()]
    .sort(
      (left, right) =>
        left.sourceAudioSequence - right.sourceAudioSequence ||
        left.itemIndex - right.itemIndex ||
        left.itemId.localeCompare(right.itemId),
    )
    .slice(-MAX_VISIBLE_PROGRESSIVE_ITEMS);
}

export type RecorderState =
  | "checking"
  | "ready"
  | "requesting_permission"
  | "recording"
  | "paused"
  | "uploading"
  | "processing"
  | "completed"
  | "interrupted"
  | "unsupported"
  | "permission_denied"
  | "failed";

interface PendingChunk {
  blob: Blob;
  sequenceNumber: number;
  captureGeneration: number;
  checksumSha256: string | null;
  createIdempotencyKey: string;
  completeIdempotencyKey: string;
}

export interface RecordingActivity {
  state: RecorderState;
  active: boolean;
  blocksInteractionCompletion: boolean;
  elapsedSeconds: number;
  recording: RecordingSession | null;
}

export interface ConversationLiveNotesProps {
  inputId: string;
  liveNotes: string;
  onLiveNotesChange: (value: string) => void;
  onSave?: () => void;
  inputDisabled?: boolean;
  saveDisabled?: boolean;
  status?: string | null;
}

export function ConversationLiveNotes({
  inputId,
  liveNotes,
  onLiveNotesChange,
  onSave,
  inputDisabled,
  saveDisabled = false,
  status = null,
}: ConversationLiveNotesProps) {
  const descriptionId = `${inputId}-description`;
  const statusId = `${inputId}-status`;
  return (
    <section className="mt-5 rounded-2xl border border-slate-200 bg-white p-5">
      <label htmlFor={inputId} className="text-base font-bold text-slate-950">
        Private live notes
      </label>
      <p id={descriptionId} className="mt-1 text-sm leading-6 text-slate-600">
        Capture details in your own words while the conversation continues.
        Audio permission or source failures do not clear this field.
      </p>
      <textarea
        id={inputId}
        rows={5}
        className="mt-3 w-full rounded-xl border border-slate-300 px-3 py-3 text-base text-slate-950 shadow-inner focus:border-brand-secondary focus:outline-none focus:ring-2 focus:ring-brand-secondary/30"
        maxLength={20_000}
        disabled={inputDisabled ?? saveDisabled}
        value={liveNotes}
        onChange={(event) => onLiveNotesChange(event.target.value)}
        aria-describedby={
          status ? `${descriptionId} ${statusId}` : descriptionId
        }
        placeholder="Decisions, questions, commitments, context…"
      />
      {onSave ? (
        <button
          type="button"
          className="secondary-button mt-3"
          disabled={saveDisabled}
          onClick={onSave}
        >
          Save private notes
        </button>
      ) : null}
      {status ? (
        <p id={statusId} role="status" className="mt-2 text-xs text-slate-500">
          {status}
        </p>
      ) : null}
    </section>
  );
}

export function selectSupportedRecordingMimeType(
  mediaRecorder: Pick<typeof MediaRecorder, "isTypeSupported"> | undefined,
): string | null {
  if (!mediaRecorder) return null;
  return (
    MIME_PREFERENCES.find((mimeType) =>
      mediaRecorder.isTypeSupported(mimeType),
    ) ?? null
  );
}

function normaliseMimeType(mimeType: string): RecordingMimeType {
  return mimeType.startsWith("audio/webm") ? "audio/webm" : "audio/mp4";
}

function requestKey(prefix: string): string {
  return typeof crypto !== "undefined" && "randomUUID" in crypto
    ? `${prefix}-${crypto.randomUUID()}`
    : `${prefix}-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

async function sha256(blob: Blob): Promise<string> {
  const digest = await crypto.subtle.digest(
    "SHA-256",
    await blob.arrayBuffer(),
  );
  return Array.from(new Uint8Array(digest), (byte) =>
    byte.toString(16).padStart(2, "0"),
  ).join("");
}

function elapsedLabel(seconds: number): string {
  const hours = Math.floor(seconds / 3_600);
  const minutes = Math.floor((seconds % 3_600) / 60);
  const remainder = seconds % 60;
  return [hours, minutes, remainder]
    .map((part) => part.toString().padStart(2, "0"))
    .join(":");
}

function wait(milliseconds: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
}

function captureErrorMessage(error: BrowserAudioCaptureError): string {
  switch (error.code) {
    case "shared_audio_unsupported":
    case "audio_mixing_unsupported":
      return "Shared meeting audio is not supported by this browser. Switch to microphone-only capture or use AI Debrief.";
    case "shared_audio_missing":
      return "The selected share did not include audio. Choose the meeting tab and enable the browser's share-audio option, or switch to microphone-only capture.";
    case "display_permission_denied":
      return "Screen or tab sharing permission was denied. Allow sharing to capture meeting audio, or switch to microphone-only capture.";
    case "display_capture_cancelled":
      return "Screen or tab sharing was cancelled. Choose shared meeting audio again, or switch to microphone-only capture.";
    case "display_capture_unavailable":
      return "The browser could not start shared meeting audio. Try selecting the meeting tab again, or switch to microphone-only capture.";
    case "microphone_permission_denied":
      return "Microphone access was denied. You can use AI Debrief or text capture instead.";
    case "microphone_unsupported":
      return "This browser does not expose microphone capture.";
    case "microphone_missing":
    case "microphone_unavailable":
      return "The browser did not provide a working microphone. Check the selected input device and try again.";
    case "audio_output_missing":
      return "The browser could not prepare a verified audio-only recording stream.";
  }
}

function interruptionMessage(reason: BrowserAudioInterruptionReason): string {
  switch (reason) {
    case "microphone_ended":
      return "The microphone stopped. Captured audio is being safely finalised.";
    case "shared_audio_ended":
      return "Shared meeting audio stopped. Captured audio is being safely finalised.";
    case "display_share_ended":
      return "Screen or tab sharing ended. Captured audio is being safely finalised.";
    case "device_changed":
      return "An audio device changed. Captured audio is being safely finalised before you choose sources again.";
  }
}

function displaySurfaceLabel(surface: string | null): string {
  switch (surface) {
    case "browser":
      return "Browser tab";
    case "window":
      return "Application window";
    case "monitor":
      return "Screen";
    default:
      return surface ?? "Not shared";
  }
}

export function RecordingFoundation({
  interactionId,
  interactionType,
  lifecycleStatus,
  reviewOnly = false,
  startDisabled = false,
  showTranscript = true,
  fallbackHref = "#debrief",
  fallbackLabel = "Use AI Debrief instead",
  onActivityChange,
  onElapsedSecondsChange,
  onFinalized,
  onProgressiveSourceReady,
  onRecordingCancelled,
  recoveryRecording,
  onRecoveryResolved,
  onRecoveryListVerified,
  liveNotes,
  onLiveNotesChange,
  onSaveLiveNotes,
  liveNotesSaveDisabled,
  liveNotesStatus,
  showLiveNotes = true,
}: {
  interactionId: string;
  interactionType: InteractionType;
  lifecycleStatus: InteractionLifecycleStatus;
  reviewOnly?: boolean;
  startDisabled?: boolean;
  showTranscript?: boolean;
  fallbackHref?: string;
  fallbackLabel?: string;
  onActivityChange?: (activity: RecordingActivity) => void;
  onElapsedSecondsChange?: (seconds: number) => void;
  onFinalized?: (recording: RecordingSession) => void;
  onProgressiveSourceReady?: (recordingId: string) => void;
  onRecordingCancelled?: (recordingId: string) => void;
  recoveryRecording?: RecordingSession;
  onRecoveryResolved?: (recording: RecordingSession) => void;
  onRecoveryListVerified?: (recordings: RecordingSession[]) => void;
  liveNotes?: string;
  onLiveNotesChange?: (value: string) => void;
  onSaveLiveNotes?: () => void;
  liveNotesSaveDisabled?: boolean;
  liveNotesStatus?: string | null;
  showLiveNotes?: boolean;
}) {
  const [state, setState] = useState<RecorderState>(
    recoveryRecording ? "interrupted" : "checking",
  );
  const [recording, setRecording] = useState<RecordingSession | null>(
    recoveryRecording ?? null,
  );
  const [transcription, setTranscription] =
    useState<RecordingTranscription | null>(null);
  const [consentConfirmed, setConsentConfirmed] = useState(false);
  const [elapsedSeconds, setElapsedSeconds] = useState(0);
  const [uploadedChunks, setUploadedChunks] = useState(0);
  const [pendingChunkCount, setPendingChunkCount] = useState(0);
  const [online, setOnline] = useState(
    typeof navigator === "undefined" || navigator.onLine !== false,
  );
  const [microphoneState, setMicrophoneState] =
    useState<BrowserAudioSourceState>("inactive");
  const [sharedAudioState, setSharedAudioState] =
    useState<BrowserAudioSourceState>("inactive");
  const [captureMode, setCaptureMode] = useState<BrowserAudioCaptureMode>(
    interactionType === "online_meeting"
      ? "shared_audio_microphone"
      : "microphone_only",
  );
  const [captureSupport, setCaptureSupport] =
    useState<BrowserAudioCaptureSupport>({
      microphoneOnly: false,
      sharedAudioMicrophone: false,
    });
  const [displaySurface, setDisplaySurface] = useState<string | null>(null);
  const [microphoneDeduplicated, setMicrophoneDeduplicated] = useState(false);
  const [sourceNotice, setSourceNotice] = useState<string | null>(null);
  const [draftLiveNotes, setDraftLiveNotes] = useState("");
  const [wakeLockActive, setWakeLockActive] = useState(false);
  const [pauseSupported, setPauseSupported] = useState(true);
  const [progressiveTranscriptionEnabled, setProgressiveTranscriptionEnabled] =
    useState(false);
  const [progressiveTranscriptEvents, setProgressiveTranscriptEvents] =
    useState<ProgressiveTranscriptEvent[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [historyNeedsRetry, setHistoryNeedsRetry] = useState(false);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [restoredLastSequence, setRestoredLastSequence] = useState<
    number | null
  >(null);
  const [cancelling, setCancelling] = useState(false);
  const recorderRef = useRef<MediaRecorder | null>(null);
  const audioCaptureRef = useRef<BrowserAudioCaptureSession | null>(null);
  const unsubscribeCaptureRef = useRef<(() => void) | null>(null);
  const recordingRef = useRef<RecordingSession | null>(
    recoveryRecording ?? null,
  );
  const recoveryRecordingRef = useRef(recoveryRecording);
  const recoveryRecordingId = recoveryRecording?.id;
  const idleStateRef = useRef<"ready" | "unsupported">("unsupported");
  const resolutionPendingRef = useRef(false);
  const mimeTypeRef = useRef<string | null>(null);
  const startedAtRef = useRef<number | null>(null);
  const pausedAtRef = useRef<number | null>(null);
  const pausedDurationRef = useRef(0);
  const nextSequenceRef = useRef(0);
  const uploadQueueRef = useRef<Promise<void>>(Promise.resolve());
  const pendingChunksRef = useRef<Map<number, PendingChunk>>(new Map());
  const controlQueueRef = useRef<Promise<void>>(Promise.resolve());
  const timerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const cancelledRef = useRef(false);
  const wakeLockRef = useRef<WakeLockSentinel | null>(null);
  const recorderActiveRef = useRef(false);
  const captureInterruptedRef = useRef(false);
  const captureInterruptionMessageRef = useRef<string | null>(null);
  const interruptionHandledRef = useRef(false);
  const mountedRef = useRef(true);
  const locallyStartedSessionRef = useRef(false);
  const verifiedStoppedRecordingIdRef = useRef<string | null>(null);
  const teardownCancellationStartedRef = useRef(false);
  const teardownCancellationKeyRef = useRef<string | null>(null);
  const activeChunkAbortControllerRef = useRef<AbortController | null>(null);
  const captureGenerationRef = useRef(0);
  const loadAbortControllerRef = useRef<AbortController | null>(null);
  const loadGenerationRef = useRef(0);
  const transcriptionRecordingIdRef = useRef<string | null>(null);
  const progressiveCaptureRef = useRef<ProgressiveTranscriptionCapture | null>(
    null,
  );

  useLayoutEffect(() => {
    recoveryRecordingRef.current = recoveryRecording;
  }, [recoveryRecording]);

  useLayoutEffect(
    () => () => loadAbortControllerRef.current?.abort(),
    [interactionId, recoveryRecordingId],
  );

  const load = useCallback(async () => {
    const prior = recordingRef.current;
    if (recorderActiveRef.current && prior && isUnfinishedUpload(prior)) return;
    const generation = loadGenerationRef.current + 1;
    loadGenerationRef.current = generation;
    loadAbortControllerRef.current?.abort();
    const controller = new AbortController();
    loadAbortControllerRef.current = controller;
    const expected =
      recoveryRecordingRef.current ??
      (prior && isUnfinishedUpload(prior) ? prior : null);
    const isCurrent = () =>
      mountedRef.current &&
      !controller.signal.aborted &&
      loadGenerationRef.current === generation;

    setHistoryLoading(true);
    setRestoredLastSequence(null);
    try {
      const basePath = `/api/v1/interactions/${encodeURIComponent(interactionId)}/recordings`;
      const recordings = decodeRecordingSessionsForInteraction(
        await apiRequest<unknown>(basePath, { signal: controller.signal }),
        interactionId,
      );
      if (!isCurrent()) return;
      const restored = expected
        ? recordings.find((item) => item.id === expected.id)
        : undefined;
      if (restored && expected) {
        validateRecordingSession(restored, expected, {
          finalMimeState: isFinalizedUpload(restored) ? "finalised" : "either",
        });
      }
      const latest = reviewOnly
        ? (recordings.find(isFinalizedUpload) ??
          recordings.find(
            (item) =>
              item.lifecycleStatus === "failed" &&
              item.uploadCompletedAt !== null,
          ))
        : ((restored && isUnfinishedUpload(restored) ? restored : null) ??
          recordings.find(isUnfinishedBrowserRecording) ??
          restored ??
          recordings[0]);
      if (latest?.id !== prior?.id) {
        setUploadedChunks(0);
        nextSequenceRef.current = 0;
      }
      const available =
        !latest ||
        ["cancelled", "deleting", "deleted"].includes(latest.lifecycleStatus)
          ? null
          : latest;
      setRecording(available);
      recordingRef.current = available;
      if (
        expected ||
        (!locallyStartedSessionRef.current &&
          available &&
          isUnfinishedBrowserRecording(available))
      ) {
        onRecoveryListVerified?.(recordings);
      }
      setHistoryNeedsRetry(false);
      if (!available) {
        setTranscription(null);
        transcriptionRecordingIdRef.current = null;
        setElapsedSeconds(0);
        if (expected) {
          locallyStartedSessionRef.current = false;
          pendingChunksRef.current.clear();
          setPendingChunkCount(0);
        }
        setState(idleStateRef.current);
        setError(null);
        return;
      }
      if (
        ["uploaded", "transcribing", "completed", "failed"].includes(
          available.lifecycleStatus,
        )
      ) {
        if (transcriptionRecordingIdRef.current !== available.id) {
          setTranscription(null);
          transcriptionRecordingIdRef.current = null;
        }
        setState("processing");
        const response = await apiRequest<RecordingTranscription>(
          `${basePath}/${encodeURIComponent(available.id)}/transcription`,
          { signal: controller.signal },
        );
        if (!isCurrent()) return;
        const transcript = validateRecordingTranscription(
          response,
          available.id,
        );
        setTranscription(transcript);
        transcriptionRecordingIdRef.current = available.id;
        setState(
          transcript.status === "completed" ? "completed" : "processing",
        );
        setError(null);
      } else if (isUnfinishedUpload(available)) {
        setTranscription(null);
        transcriptionRecordingIdRef.current = null;
        setState("interrupted");
        setElapsedSeconds(available.durationSeconds ?? 0);
        const chunks = await apiRequest<unknown>(
          `${basePath}/${encodeURIComponent(available.id)}/chunks`,
          { signal: controller.signal },
        );
        if (!isCurrent()) return;
        const { verifiedCount, lastVerifiedSequence } =
          verifyRestoredRecordingChunks(chunks, available.id);
        if (!recorderActiveRef.current) cancelledRef.current = false;
        setUploadedChunks(verifiedCount);
        setRestoredLastSequence(
          available.durationSeconds && available.durationSeconds > 0
            ? lastVerifiedSequence
            : null,
        );
        setError(null);
      } else {
        setTranscription(null);
        transcriptionRecordingIdRef.current = null;
        setError(null);
      }
    } catch (requestError: unknown) {
      if (!isCurrent()) return;
      if (
        !reviewOnly &&
        idleStateRef.current === "unsupported" &&
        !recordingRef.current &&
        !expected
      ) {
        return;
      }
      setHistoryNeedsRetry(true);
      if (reviewOnly || requestError instanceof RecordingSessionIdentityError) {
        setTranscription(null);
        transcriptionRecordingIdRef.current = null;
      }
      setError(
        requestError instanceof Error
          ? requestError.message
          : "Recordings could not be loaded.",
      );
    } finally {
      if (loadAbortControllerRef.current === controller) {
        loadAbortControllerRef.current = null;
        if (isCurrent()) setHistoryLoading(false);
      }
    }
  }, [interactionId, onRecoveryListVerified, reviewOnly]);

  useEffect(() => {
    let cancelled = false;
    void Promise.resolve().then(async () => {
      const support = browserAudioCaptureSupport();
      if (!cancelled) {
        setCaptureSupport(support);
        if (
          interactionType === "online_meeting" &&
          !support.sharedAudioMicrophone &&
          support.microphoneOnly
        ) {
          setCaptureMode("microphone_only");
          setSourceNotice(
            "Shared meeting audio is not supported by this browser. Microphone-only capture remains available.",
          );
        }
      }
      const supported =
        support.microphoneOnly &&
        selectSupportedRecordingMimeType(globalThis.MediaRecorder) !== null;
      if (cancelled) return;
      idleStateRef.current = supported ? "ready" : "unsupported";
      if (
        !supported &&
        !recordingRef.current &&
        !recoveryRecordingRef.current
      ) {
        setState("unsupported");
      }
      await load();
    });
    return () => {
      cancelled = true;
    };
  }, [interactionType, load, recoveryRecordingId]);

  useEffect(() => {
    if (!reviewOnly) return;
    const recheckRecording = () => {
      if (document.visibilityState === "visible") {
        // An in-flight read may have started before the recording was deleted.
        void load();
      }
    };
    window.addEventListener("focus", recheckRecording);
    document.addEventListener("visibilitychange", recheckRecording);
    return () => {
      window.removeEventListener("focus", recheckRecording);
      document.removeEventListener("visibilitychange", recheckRecording);
    };
  }, [load, reviewOnly]);

  useEffect(() => {
    const controller = new AbortController();
    void apiRequest<{ featureFlags: Record<string, boolean> }>(
      "/api/v1/beta/capabilities",
      { signal: controller.signal },
    )
      .then((capabilities) => {
        if (!controller.signal.aborted) {
          setProgressiveTranscriptionEnabled(
            capabilities.featureFlags.progressiveTranscription === true,
          );
        }
      })
      .catch(() => {
        if (!controller.signal.aborted)
          setProgressiveTranscriptionEnabled(false);
      });
    return () => controller.abort();
  }, []);

  useEffect(() => {
    const handleOnline = () => setOnline(true);
    const handleOffline = () => setOnline(false);
    window.addEventListener("online", handleOnline);
    window.addEventListener("offline", handleOffline);
    return () => {
      window.removeEventListener("online", handleOnline);
      window.removeEventListener("offline", handleOffline);
    };
  }, []);

  useEffect(() => {
    if (
      !recording ||
      !["uploaded", "transcribing"].includes(recording.lifecycleStatus)
    )
      return;
    const poll = setInterval(() => {
      load().catch(() => undefined);
    }, 3_000);
    return () => clearInterval(poll);
  }, [load, recording]);

  useRecordingNavigationGuard(
    ["requesting_permission", "recording", "paused", "uploading"].includes(
      state,
    ) ||
      pendingChunkCount > 0 ||
      cancelling,
  );

  const releaseWakeLock = useCallback(async (updateState = true) => {
    const sentinel = wakeLockRef.current;
    wakeLockRef.current = null;
    if (updateState && mountedRef.current) setWakeLockActive(false);
    if (sentinel && !sentinel.released) {
      await sentinel.release().catch(() => undefined);
    }
  }, []);

  const releaseAudioCapture = useCallback(async (updateState = true) => {
    unsubscribeCaptureRef.current?.();
    unsubscribeCaptureRef.current = null;
    const capture = audioCaptureRef.current;
    audioCaptureRef.current = null;
    if (capture) await capture.cleanup();
    if (updateState && mountedRef.current) {
      setMicrophoneState("inactive");
      setSharedAudioState("inactive");
      setDisplaySurface(null);
      setMicrophoneDeduplicated(false);
    }
  }, []);

  const requestWakeLock = useCallback(async () => {
    const wakeLock = navigator.wakeLock;
    if (!wakeLock || document.visibilityState !== "visible") return;
    try {
      const sentinel = await wakeLock.request("screen");
      if (!mountedRef.current) {
        if (!sentinel.released) await sentinel.release().catch(() => undefined);
        return;
      }
      wakeLockRef.current = sentinel;
      setWakeLockActive(true);
      sentinel.addEventListener(
        "release",
        () => {
          if (mountedRef.current) setWakeLockActive(false);
        },
        { once: true },
      );
    } catch {
      if (mountedRef.current) setWakeLockActive(false);
    }
  }, []);

  const cancelServerSessionOnTeardown = useCallback(
    (current: RecordingSession): void => {
      if (
        teardownCancellationStartedRef.current ||
        !CANCELLABLE_RECORDING_STATES.has(current.lifecycleStatus)
      ) {
        return;
      }
      teardownCancellationStartedRef.current = true;
      const idempotencyKey =
        teardownCancellationKeyRef.current ??
        requestKey("recording-unmount-cancel");
      teardownCancellationKeyRef.current = idempotencyKey;
      void apiRequest(
        `/api/v1/interactions/${interactionId}/recordings/${current.id}/cancel`,
        {
          method: "POST",
          body: JSON.stringify({ idempotencyKey }),
          keepalive: true,
        },
      ).catch(() => undefined);
    },
    [interactionId],
  );

  useEffect(() => {
    const handleVisibility = () => {
      if (
        document.visibilityState === "visible" &&
        recorderActiveRef.current &&
        !wakeLockRef.current
      ) {
        void requestWakeLock();
      }
    };
    document.addEventListener("visibilitychange", handleVisibility);
    return () =>
      document.removeEventListener("visibilitychange", handleVisibility);
  }, [requestWakeLock]);

  useLayoutEffect(() => {
    const active = ["recording", "paused", "uploading"].includes(state);
    onActivityChange?.({
      state,
      active,
      blocksInteractionCompletion:
        active ||
        cancelling ||
        state === "requesting_permission" ||
        pendingChunkCount > 0 ||
        (recording !== null && isUnfinishedBrowserRecording(recording)),
      elapsedSeconds,
      recording,
    });
  }, [
    cancelling,
    elapsedSeconds,
    onActivityChange,
    pendingChunkCount,
    recording,
    recoveryRecordingId,
    state,
  ]);

  useEffect(() => {
    onElapsedSecondsChange?.(elapsedSeconds);
  }, [elapsedSeconds, onElapsedSecondsChange]);

  useEffect(() => {
    mountedRef.current = true;
    cancelledRef.current = false;
    const pendingChunks = pendingChunksRef.current;
    return () => {
      mountedRef.current = false;
      cancelledRef.current = true;
      captureGenerationRef.current += 1;
      loadGenerationRef.current += 1;
      loadAbortControllerRef.current?.abort();
      loadAbortControllerRef.current = null;
      activeChunkAbortControllerRef.current?.abort();
      activeChunkAbortControllerRef.current = null;
      if (timerRef.current) clearInterval(timerRef.current);
      timerRef.current = null;
      const recorder = recorderRef.current;
      recorderRef.current = null;
      recorderActiveRef.current = false;
      interruptionHandledRef.current = true;
      if (recorder) {
        recorder.ondataavailable = null;
        recorder.onerror = null;
        recorder.onstop = null;
        if (recorder.state !== "inactive") recorder.stop();
      }
      const progressiveCapture = progressiveCaptureRef.current;
      progressiveCaptureRef.current = null;
      if (progressiveCapture) void progressiveCapture.cancel("capture_ended");
      const current = recordingRef.current;
      const recoverableStop =
        current !== null &&
        current.id === verifiedStoppedRecordingIdRef.current &&
        current.lifecycleStatus === "uploading" &&
        isUnfinishedBrowserRecording(current) &&
        pendingChunks.size === 0;
      // The server can recover a verified stop with no remaining browser bytes.
      if (current && locallyStartedSessionRef.current && !recoverableStop) {
        cancelServerSessionOnTeardown(current);
      }
      verifiedStoppedRecordingIdRef.current = null;
      locallyStartedSessionRef.current = false;
      recordingRef.current = null;
      pendingChunks.clear();
      void releaseAudioCapture(false);
      void releaseWakeLock(false);
    };
  }, [cancelServerSessionOnTeardown, releaseAudioCapture, releaseWakeLock]);

  function measuredElapsedSeconds(): number {
    if (startedAtRef.current === null) return Math.max(1, elapsedSeconds);
    const pendingPause = pausedAtRef.current
      ? Date.now() - pausedAtRef.current
      : 0;
    return Math.max(
      1,
      Math.floor(
        (Date.now() -
          startedAtRef.current -
          pausedDurationRef.current -
          pendingPause) /
          1_000,
      ),
    );
  }

  function updateElapsed() {
    if (mountedRef.current) setElapsedSeconds(measuredElapsedSeconds());
  }

  function captureUploadCancelled(captureGeneration: number): boolean {
    return (
      cancelledRef.current ||
      !mountedRef.current ||
      captureGeneration !== captureGenerationRef.current
    );
  }

  async function uploadChunkOnce(item: PendingChunk): Promise<boolean> {
    const current = recordingRef.current;
    if (
      !current ||
      item.blob.size === 0 ||
      captureUploadCancelled(item.captureGeneration)
    ) {
      return false;
    }
    const checksum = item.checksumSha256 ?? (await sha256(item.blob));
    if (captureUploadCancelled(item.captureGeneration)) return false;
    item.checksumSha256 = checksum;
    const controller = new AbortController();
    activeChunkAbortControllerRef.current = controller;
    try {
      const chunk = await apiRequest<RecordingChunkUpload>(
        `/api/v1/interactions/${interactionId}/recordings/${current.id}/chunks`,
        {
          method: "POST",
          body: JSON.stringify({
            sequenceNumber: item.sequenceNumber,
            byteSize: item.blob.size,
            checksumSha256: checksum,
            idempotencyKey: item.createIdempotencyKey,
          }),
          signal: controller.signal,
        },
      );
      if (captureUploadCancelled(item.captureGeneration)) return false;
      assertRecordingChunkUploadIdentity(chunk, {
        recordingSessionId: current.id,
        sequenceNumber: item.sequenceNumber,
        byteSize: item.blob.size,
        checksumSha256: checksum,
      });
      if (captureUploadCancelled(item.captureGeneration)) return false;
      await apiUpload(
        chunk.uploadUrl,
        item.blob,
        normaliseMimeType(mimeTypeRef.current ?? item.blob.type),
        { signal: controller.signal },
      );
      if (captureUploadCancelled(item.captureGeneration)) return false;
      const completed = await apiRequest<RecordingChunkCompletion>(
        `/api/v1/interactions/${interactionId}/recordings/${current.id}/chunks/${chunk.id}/complete`,
        {
          method: "POST",
          body: JSON.stringify({
            checksumSha256: checksum,
            idempotencyKey: item.completeIdempotencyKey,
          }),
          signal: controller.signal,
        },
      );
      if (captureUploadCancelled(item.captureGeneration)) return false;
      assertRecordingChunkCompletionIdentity(completed, {
        id: chunk.id,
        recordingSessionId: current.id,
        sequenceNumber: item.sequenceNumber,
        byteSize: item.blob.size,
        checksumSha256: checksum,
      });
      if (captureUploadCancelled(item.captureGeneration)) return false;
      setUploadedChunks((count) => Math.max(count, item.sequenceNumber + 1));
      return true;
    } finally {
      if (activeChunkAbortControllerRef.current === controller) {
        activeChunkAbortControllerRef.current = null;
      }
    }
  }

  async function uploadChunkWithRetry(item: PendingChunk): Promise<void> {
    let lastError: unknown = null;
    for (const delay of UPLOAD_RETRY_DELAYS_MS) {
      if (captureUploadCancelled(item.captureGeneration)) return;
      if (delay) await wait(delay);
      if (captureUploadCancelled(item.captureGeneration)) return;
      try {
        const completed = await uploadChunkOnce(item);
        if (!completed || captureUploadCancelled(item.captureGeneration))
          return;
        pendingChunksRef.current.delete(item.sequenceNumber);
        if (mountedRef.current) {
          setPendingChunkCount(pendingChunksRef.current.size);
        }
        return;
      } catch (requestError: unknown) {
        if (captureUploadCancelled(item.captureGeneration)) return;
        lastError = requestError;
      }
    }
    throw lastError instanceof Error
      ? lastError
      : new Error("An audio chunk could not be uploaded.");
  }

  function queueChunk(blob: Blob, sequenceNumber: number) {
    const item: PendingChunk = {
      blob,
      sequenceNumber,
      captureGeneration: captureGenerationRef.current,
      checksumSha256: null,
      createIdempotencyKey: requestKey(`recording-chunk-${sequenceNumber}`),
      completeIdempotencyKey: requestKey(
        `recording-complete-${sequenceNumber}`,
      ),
    };
    pendingChunksRef.current.set(sequenceNumber, item);
    setPendingChunkCount(pendingChunksRef.current.size);
    uploadQueueRef.current = uploadQueueRef.current
      .catch(() => undefined)
      .then(() => uploadChunkWithRetry(item))
      .catch((requestError: unknown) => {
        if (mountedRef.current) {
          setError(
            requestError instanceof Error
              ? `${requestError.message} The audio remains queued in this tab.`
              : "Audio is queued in this tab and needs another upload attempt.",
          );
        }
      });
  }

  async function retryQueuedChunks() {
    const captureGeneration = captureGenerationRef.current;
    setState("uploading");
    setError(null);
    for (const item of [...pendingChunksRef.current.values()].sort(
      (left, right) => left.sequenceNumber - right.sequenceNumber,
    )) {
      try {
        await uploadChunkWithRetry(item);
        if (captureUploadCancelled(captureGeneration)) return;
      } catch (requestError: unknown) {
        if (!mountedRef.current) return;
        setState("failed");
        setError(
          requestError instanceof Error
            ? `${requestError.message} Keep this tab open and retry when the connection is stable.`
            : "Queued audio could not be uploaded yet.",
        );
        return;
      }
    }
    if (captureUploadCancelled(captureGeneration)) return;
    await finishUpload(captureGeneration);
  }

  async function start() {
    if (startDisabled || recoveryRecordingRef.current || historyLoading) return;
    if (!consentConfirmed) {
      setError("Confirm consent and authority before recording.");
      return;
    }
    const mimeType = selectSupportedRecordingMimeType(globalThis.MediaRecorder);
    if (!mimeType) {
      setState("unsupported");
      return;
    }
    setState("requesting_permission");
    setError(null);
    setSourceNotice(null);
    const captureGeneration = ++captureGenerationRef.current;
    loadGenerationRef.current += 1;
    loadAbortControllerRef.current?.abort();
    loadAbortControllerRef.current = null;
    activeChunkAbortControllerRef.current?.abort();
    activeChunkAbortControllerRef.current = null;
    cancelledRef.current = false;
    locallyStartedSessionRef.current = false;
    verifiedStoppedRecordingIdRef.current = null;
    teardownCancellationStartedRef.current = false;
    teardownCancellationKeyRef.current = requestKey("recording-unmount-cancel");
    captureInterruptedRef.current = false;
    captureInterruptionMessageRef.current = null;
    interruptionHandledRef.current = false;
    let createdSession: RecordingSession | null = null;
    let preparedProgressiveCapture: ProgressiveTranscriptionCapture | null =
      null;
    try {
      const audioCapture = await acquireBrowserAudioCapture(captureMode);
      if (!mountedRef.current) {
        await audioCapture.cleanup();
        return;
      }
      audioCaptureRef.current = audioCapture;
      setMicrophoneState(audioCapture.microphoneState);
      setSharedAudioState(audioCapture.sharedAudioState);
      setDisplaySurface(audioCapture.displaySurface);
      setMicrophoneDeduplicated(audioCapture.microphoneDeduplicated);
      if (audioCapture.microphoneDeduplicated) {
        setSourceNotice(
          "The browser identified shared audio and microphone as the same source, so it is included once to prevent duplicate audio.",
        );
      }
      unsubscribeCaptureRef.current = audioCapture.subscribe((event) => {
        if (!mountedRef.current) return;
        if (event.type === "source_state") {
          if (event.source === "microphone") {
            setMicrophoneState(event.state);
          } else {
            setSharedAudioState(event.state);
          }
          return;
        }
        stopForCaptureInterruption(event.reason);
      });
      if (captureInterruptedRef.current) {
        throw new Error("An audio source ended before recording could start.");
      }
      const created = validateCreatedRecordingSession(
        await apiRequest<RecordingSession>(
          `/api/v1/interactions/${interactionId}/recordings`,
          {
            method: "POST",
            body: JSON.stringify({
              recordingType: "live_audio_recording",
              expectedMimeType: mimeType,
              language: "en-AU",
              noticeVersion: NOTICE_VERSION,
              consentMethod: "participant_notice_confirmed",
              userAttestedAuthority: true,
              idempotencyKey: requestKey("browser-recording"),
            }),
          },
        ),
        {
          interactionId,
          recordingType: "live_audio_recording",
          recordingSource: null,
          expectedMimeType: normaliseMimeType(mimeType),
        },
      );
      createdSession = created;
      recordingRef.current = created;
      locallyStartedSessionRef.current = true;
      if (!mountedRef.current) {
        cancelServerSessionOnTeardown(created);
        return;
      }
      if (captureInterruptedRef.current) {
        throw new Error("An audio source ended before recording could start.");
      }
      const started = validateRecordingSession(
        await apiRequest<RecordingSession>(
          `/api/v1/interactions/${interactionId}/recordings/${created.id}/start`,
          {
            method: "POST",
            body: JSON.stringify({
              idempotencyKey: requestKey("recording-start"),
            }),
          },
        ),
        created,
        { finalMimeState: "not_finalised" },
      );
      createdSession = started;
      recordingRef.current = started;
      if (!mountedRef.current) {
        cancelServerSessionOnTeardown(started);
        return;
      }
      if (captureInterruptedRef.current) {
        throw new Error("An audio source ended before recording could start.");
      }
      setRecording(started);
      recordingRef.current = started;
      mimeTypeRef.current = mimeType;
      nextSequenceRef.current = 0;
      pendingChunksRef.current.clear();
      setPendingChunkCount(0);
      uploadQueueRef.current = Promise.resolve();
      controlQueueRef.current = Promise.resolve();
      if (progressiveTranscriptionEnabled) {
        let sourceReported = false;
        setProgressiveTranscriptEvents([]);
        try {
          preparedProgressiveCapture =
            await startProgressiveTranscriptionCapture({
              interactionId,
              recordingSessionId: started.id,
              stream: audioCapture.recorderStream,
              externalProcessingAcknowledged: consentConfirmed,
              initiallyPaused: true,
              onEvents: (events) => {
                if (
                  captureUploadCancelled(captureGeneration) ||
                  recordingRef.current?.id !== started.id
                ) {
                  return;
                }
                setProgressiveTranscriptEvents((current) =>
                  reconcileProgressiveTranscriptEvents(current, events),
                );
                if (
                  !sourceReported &&
                  events.some(
                    (event) =>
                      event.kind === "final" &&
                      typeof event.text === "string" &&
                      event.text.trim().length > 0,
                  )
                ) {
                  sourceReported = true;
                  onProgressiveSourceReady?.(started.id);
                }
              },
              onRecoverableError: () => {
                progressiveCaptureRef.current = null;
                if (mountedRef.current) {
                  setSourceNotice(
                    "Live transcription became unavailable. Recording continues for normal batch transcription.",
                  );
                }
              },
            });
        } catch {
          preparedProgressiveCapture = null;
          if (mountedRef.current) {
            setSourceNotice(
              "Live transcription is unavailable. Recording continues for normal batch transcription.",
            );
          }
        }
      }
      if (!mountedRef.current) {
        await preparedProgressiveCapture?.cancel("capture_ended");
        cancelServerSessionOnTeardown(started);
        return;
      }
      if (captureInterruptedRef.current) {
        throw new Error("An audio source ended before recording could start.");
      }
      const recorder = new MediaRecorder(audioCapture.recorderStream, {
        mimeType,
        audioBitsPerSecond: 16_000,
      });
      recorderRef.current = recorder;
      setPauseSupported(
        typeof recorder.pause === "function" &&
          typeof recorder.resume === "function",
      );
      recorder.ondataavailable = ({ data }) => {
        if (!data.size || cancelledRef.current) return;
        const sequence = nextSequenceRef.current++;
        queueChunk(data, sequence);
      };
      recorder.onerror = () => {
        if (!mountedRef.current) return;
        const progressiveCapture = progressiveCaptureRef.current;
        progressiveCaptureRef.current = null;
        if (progressiveCapture) {
          void progressiveCapture
            .cancel("capture_ended")
            .catch(() => undefined);
        }
        if (timerRef.current) clearInterval(timerRef.current);
        timerRef.current = null;
        setError(
          "Browser recording stopped unexpectedly. Completed chunks remain on the server for recovery.",
        );
        setState("failed");
        recorderActiveRef.current = false;
        void releaseAudioCapture();
        void releaseWakeLock();
      };
      startedAtRef.current = Date.now();
      pausedDurationRef.current = 0;
      if (preparedProgressiveCapture) {
        progressiveCaptureRef.current = preparedProgressiveCapture;
        preparedProgressiveCapture.resume();
      }
      recorder.start(CHUNK_INTERVAL_MS);
      timerRef.current = setInterval(updateElapsed, 1_000);
      setElapsedSeconds(1);
      recorderActiveRef.current = true;
      void requestWakeLock();
      setState("recording");
    } catch (requestError: unknown) {
      const progressiveCapture =
        progressiveCaptureRef.current ?? preparedProgressiveCapture;
      progressiveCaptureRef.current = null;
      if (progressiveCapture) {
        await progressiveCapture.cancel("capture_ended").catch(() => undefined);
      }
      recorderRef.current = null;
      recorderActiveRef.current = false;
      await releaseAudioCapture(mountedRef.current);
      if (createdSession) {
        if (!mountedRef.current) {
          cancelServerSessionOnTeardown(createdSession);
          return;
        }
        await apiRequest(
          `/api/v1/interactions/${interactionId}/recordings/${createdSession.id}/cancel`,
          {
            method: "POST",
            body: JSON.stringify({
              idempotencyKey: requestKey("recording-start-cancel"),
            }),
          },
        ).catch(() => undefined);
        locallyStartedSessionRef.current = false;
        recordingRef.current = null;
        setRecording(null);
      }
      if (!mountedRef.current) return;
      const captureError =
        requestError instanceof BrowserAudioCaptureError ? requestError : null;
      const denied = captureError?.code === "microphone_permission_denied";
      setState(denied ? "permission_denied" : "failed");
      setError(
        captureInterruptionMessageRef.current ??
          (captureError
            ? captureErrorMessage(captureError)
            : requestError instanceof Error
              ? requestError.message
              : "Recording could not start."),
      );
    }
  }

  function stopForCaptureInterruption(reason: BrowserAudioInterruptionReason) {
    captureInterruptedRef.current = true;
    const notice = interruptionMessage(reason);
    captureInterruptionMessageRef.current = notice;
    setSourceNotice(notice);
    if (interruptionHandledRef.current) return;
    interruptionHandledRef.current = true;
    const recorder = recorderRef.current;
    if (!recorder || recorder.state === "inactive") {
      setState("failed");
      setError(notice);
      void releaseAudioCapture();
      return;
    }
    if (timerRef.current) clearInterval(timerRef.current);
    updateElapsed();
    const captureGeneration = captureGenerationRef.current;
    recorder.onstop = () => void finishUpload(captureGeneration);
    recorder.stop();
  }

  function pause(event: ReactMouseEvent<HTMLButtonElement>) {
    if (recorderRef.current?.state !== "recording") return;
    recorderRef.current.pause();
    progressiveCaptureRef.current?.pause();
    pausedAtRef.current = performance.timeOrigin + event.timeStamp;
    setState("paused");
    const current = recordingRef.current;
    if (!current) return;
    controlQueueRef.current = controlQueueRef.current.then(() =>
      saveControlEvent(current, "pause"),
    );
  }

  function resume(event: ReactMouseEvent<HTMLButtonElement>) {
    if (recorderRef.current?.state !== "paused") return;
    recorderRef.current.resume();
    progressiveCaptureRef.current?.resume();
    if (pausedAtRef.current !== null)
      pausedDurationRef.current +=
        performance.timeOrigin + event.timeStamp - pausedAtRef.current;
    pausedAtRef.current = null;
    setState("recording");
    const current = recordingRef.current;
    if (!current) return;
    controlQueueRef.current = controlQueueRef.current.then(() =>
      saveControlEvent(current, "resume"),
    );
  }

  async function saveControlEvent(
    current: RecordingSession,
    event: "pause" | "resume",
  ) {
    try {
      validateRecordingSession(
        await apiRequest<RecordingSession>(
          `/api/v1/interactions/${interactionId}/recordings/${current.id}/${event}`,
          {
            method: "POST",
            body: JSON.stringify({
              idempotencyKey: requestKey(`recording-${event}`),
            }),
          },
        ),
        current,
        { finalMimeState: "not_finalised" },
      );
    } catch (requestError) {
      if (!mountedRef.current) return;
      setError(
        requestError instanceof Error
          ? requestError.message
          : `The ${event} event could not be saved.`,
      );
    }
  }

  async function finishUpload(captureGeneration: number) {
    if (captureUploadCancelled(captureGeneration)) return;
    const current = recordingRef.current;
    if (!current) {
      recorderActiveRef.current = false;
      recorderRef.current = null;
      await releaseWakeLock();
      await releaseAudioCapture();
      return;
    }
    setState("uploading");
    updateElapsed();
    try {
      const progressiveCapture = progressiveCaptureRef.current;
      progressiveCaptureRef.current = null;
      const progressiveFinish = progressiveCapture
        ? progressiveCapture.finish().catch(() => {
            if (mountedRef.current) {
              setSourceNotice(
                "Live transcription did not finish cleanly. The complete recording remains queued for normal batch transcription.",
              );
            }
          })
        : Promise.resolve();
      await Promise.all([
        uploadQueueRef.current,
        controlQueueRef.current,
        progressiveFinish,
      ]);
      if (captureUploadCancelled(captureGeneration)) return;
      if (pendingChunksRef.current.size > 0) {
        throw new Error(
          "Some audio is still queued in this tab and must upload before finalisation.",
        );
      }
      const durationSeconds = measuredElapsedSeconds();
      const stopped = validateRecordingSession(
        decodeRecordingSessionForInteraction(
          await apiRequest<unknown>(
            `/api/v1/interactions/${interactionId}/recordings/${current.id}/stop`,
            {
              method: "POST",
              body: JSON.stringify({
                durationSeconds,
                idempotencyKey: requestKey("recording-stop"),
              }),
            },
          ),
          interactionId,
        ),
        current,
        { finalMimeState: "not_finalised" },
      );
      if (captureUploadCancelled(captureGeneration)) return;
      setRecording(stopped);
      recordingRef.current = stopped;
      const lastSequence = nextSequenceRef.current - 1;
      if (
        stopped.lifecycleStatus === "uploading" &&
        stopped.stoppedAt !== null &&
        stopped.durationSeconds === durationSeconds &&
        lastSequence >= 0
      ) {
        verifiedStoppedRecordingIdRef.current = stopped.id;
      }
      setRestoredLastSequence(lastSequence >= 0 ? lastSequence : null);
      const finalized = validateFinalizedRecording(
        await apiRequest<unknown>(
          `/api/v1/interactions/${interactionId}/recordings/${current.id}/finalize`,
          {
            method: "POST",
            body: JSON.stringify({
              lastSequenceNumber: lastSequence,
              durationSeconds,
              finalMimeType: normaliseMimeType(
                mimeTypeRef.current ?? "audio/webm",
              ),
              idempotencyKey: requestKey("recording-finalize"),
            }),
          },
        ),
        stopped,
      );
      if (captureUploadCancelled(captureGeneration)) return;
      setRecording(finalized);
      recordingRef.current = finalized;
      locallyStartedSessionRef.current = false;
      setState("processing");
      onFinalized?.(finalized);
      await load();
    } catch (requestError: unknown) {
      if (captureUploadCancelled(captureGeneration)) return;
      setState("failed");
      setError(
        requestError instanceof Error
          ? `${requestError.message} Completed chunks remain available to retry until the session expires.`
          : "The recording upload could not be finalised.",
      );
    } finally {
      if (captureGeneration === captureGenerationRef.current) {
        recorderActiveRef.current = false;
        recorderRef.current = null;
        await releaseWakeLock();
        await releaseAudioCapture();
      }
    }
  }

  async function retryFinalization() {
    const captureGeneration = captureGenerationRef.current;
    const current = recordingRef.current;
    const lastSequence = restoredLastSequence;
    if (
      captureUploadCancelled(captureGeneration) ||
      resolutionPendingRef.current ||
      historyLoading ||
      !current ||
      current.lifecycleStatus !== "uploading" ||
      lastSequence === null ||
      lastSequence < 0 ||
      pendingChunksRef.current.size > 0 ||
      !isUnfinishedBrowserRecording(current)
    )
      return;
    resolutionPendingRef.current = true;
    setState("uploading");
    setError(null);
    try {
      const finalized = validateFinalizedRecording(
        await apiRequest<unknown>(
          `/api/v1/interactions/${interactionId}/recordings/${current.id}/finalize`,
          {
            method: "POST",
            body: JSON.stringify({
              lastSequenceNumber: lastSequence,
              durationSeconds:
                current.durationSeconds ?? Math.max(1, elapsedSeconds),
              finalMimeType: current.finalMimeType ?? current.expectedMimeType,
              idempotencyKey: requestKey("recording-finalize-retry"),
            }),
          },
        ),
        current,
      );
      if (captureUploadCancelled(captureGeneration)) return;
      setRecording(finalized);
      recordingRef.current = finalized;
      locallyStartedSessionRef.current = false;
      setState("processing");
      onFinalized?.(finalized);
      onRecoveryResolved?.(finalized);
      await load();
    } catch (requestError: unknown) {
      if (captureUploadCancelled(captureGeneration)) return;
      setState("failed");
      setHistoryNeedsRetry(true);
      setError(
        requestError instanceof Error
          ? requestError.message
          : "The recording upload could not be finalised.",
      );
    } finally {
      resolutionPendingRef.current = false;
    }
  }

  function stop() {
    const recorder = recorderRef.current;
    if (!recorder || recorder.state === "inactive") return;
    interruptionHandledRef.current = true;
    if (timerRef.current) clearInterval(timerRef.current);
    updateElapsed();
    const captureGeneration = captureGenerationRef.current;
    recorder.onstop = () => void finishUpload(captureGeneration);
    recorder.stop();
  }

  async function cancel() {
    if (resolutionPendingRef.current) return;
    resolutionPendingRef.current = true;
    setCancelling(true);
    try {
      await cancelRecording();
    } finally {
      resolutionPendingRef.current = false;
      if (mountedRef.current) setCancelling(false);
    }
  }

  async function cancelRecording() {
    cancelledRef.current = true;
    captureGenerationRef.current += 1;
    loadGenerationRef.current += 1;
    loadAbortControllerRef.current?.abort();
    loadAbortControllerRef.current = null;
    setHistoryLoading(false);
    activeChunkAbortControllerRef.current?.abort();
    activeChunkAbortControllerRef.current = null;
    setError(null);
    setSourceNotice(null);
    setProgressiveTranscriptEvents([]);
    recorderActiveRef.current = false;
    if (timerRef.current) clearInterval(timerRef.current);
    const recorder = recorderRef.current;
    interruptionHandledRef.current = true;
    if (recorder && recorder.state !== "inactive") recorder.stop();
    recorderRef.current = null;
    const progressiveCapture = progressiveCaptureRef.current;
    progressiveCaptureRef.current = null;
    if (progressiveCapture) {
      await progressiveCapture.cancel("user_cancelled");
    }
    await releaseAudioCapture();
    await releaseWakeLock();
    const current = recordingRef.current;
    if (current) {
      try {
        const cancelled = validateRecordingSession(
          decodeRecordingSessionForInteraction(
            await apiRequest<unknown>(
              `/api/v1/interactions/${encodeURIComponent(interactionId)}/recordings/${encodeURIComponent(current.id)}/cancel`,
              {
                method: "POST",
                body: JSON.stringify({
                  idempotencyKey: requestKey("recording-cancel"),
                }),
              },
            ),
            interactionId,
          ),
          current,
        );
        if (!mountedRef.current) return;
        if (cancelled.lifecycleStatus !== "cancelled") {
          throw new RecordingSessionIdentityError();
        }
        locallyStartedSessionRef.current = false;
        onRecoveryResolved?.(cancelled);
        onRecordingCancelled?.(cancelled.id);
      } catch (requestError: unknown) {
        if (!mountedRef.current) return;
        setState("failed");
        setRestoredLastSequence(null);
        setHistoryNeedsRetry(true);
        setError(
          requestError instanceof Error
            ? requestError.message
            : "The recording could not be cancelled.",
        );
        return;
      }
    }
    if (!mountedRef.current) return;
    recordingRef.current = null;
    setRecording(null);
    setElapsedSeconds(0);
    setUploadedChunks(0);
    setRestoredLastSequence(null);
    setHistoryNeedsRetry(false);
    pendingChunksRef.current.clear();
    setPendingChunkCount(0);
    setConsentConfirmed(false);
    setState(idleStateRef.current);
  }

  const active = ["recording", "paused", "uploading"].includes(state);
  const pendingBrowserRecording =
    recording !== null && isUnfinishedBrowserRecording(recording);
  const recovering = recoveryRecording !== undefined || state === "interrupted";
  const canRetryFinalization =
    !historyLoading &&
    !cancelling &&
    pendingChunkCount === 0 &&
    recording?.lifecycleStatus === "uploading" &&
    restoredLastSequence !== null &&
    pendingBrowserRecording;
  const canCancel =
    active ||
    (recording !== null &&
      ["created", "recording", "uploading", "failed"].includes(
        recording.lifecycleStatus,
      ));
  const canRecord = ["planned", "in_progress"].includes(lifecycleStatus);
  const browserCaptureApplies = interactionType !== "phone_call";
  const currentLiveNotes = liveNotes ?? draftLiveNotes;
  const visibleTranscription =
    reviewOnly && historyLoading ? null : transcription;
  const progressiveTranscriptText = progressiveTranscriptEvents
    .map((event) => event.text.trim())
    .filter(Boolean)
    .join("\n");
  const updateLiveNotes = (value: string) => {
    setDraftLiveNotes(value);
    onLiveNotesChange?.(value);
  };
  return (
    <section className="form-card" aria-labelledby="recording-foundation-title">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          {!reviewOnly ? (
            <p className="text-xs font-bold uppercase tracking-wide text-brand-secondary">
              Browser beta
            </p>
          ) : null}
          <h2
            id="recording-foundation-title"
            className="mt-1 text-2xl font-semibold text-slate-950"
          >
            {reviewOnly
              ? "Recording and transcript"
              : recovering
                ? "Recover recording"
                : "Record interaction"}
          </h2>
        </div>
        {!reviewOnly && !recovering ? (
          <span className="rounded-full bg-amber-50 px-3 py-1 text-xs font-bold text-amber-900">
            Keep this page open
          </span>
        ) : null}
      </div>
      {!reviewOnly && !recovering ? (
        <p className="mt-3 text-sm leading-6 text-slate-600">
          Browser recording may stop if this page closes, your device locks, or
          the browser moves to the background. Completed chunks can be retried
          until the session expires.
        </p>
      ) : null}

      {showLiveNotes ? (
        <ConversationLiveNotes
          inputId={`recording-live-notes-${interactionId}`}
          liveNotes={currentLiveNotes}
          onLiveNotesChange={updateLiveNotes}
          onSave={onSaveLiveNotes}
          saveDisabled={liveNotesSaveDisabled}
          status={liveNotesStatus}
        />
      ) : null}

      {reviewOnly ? (
        <>
          {!visibleTranscription && !error ? (
            <p role="status" className="mt-3 text-sm text-slate-600">
              {historyLoading || state === "checking"
                ? "Loading the recording and transcript…"
                : "There is no recording available to review."}
            </p>
          ) : null}
          {historyNeedsRetry ? (
            <button
              type="button"
              className="secondary-button mt-3"
              disabled={historyLoading}
              onClick={() => void load()}
            >
              Retry loading the recording
            </button>
          ) : null}
        </>
      ) : !browserCaptureApplies ? (
        <div className="mt-4 rounded-xl border border-indigo-200 bg-indigo-50 p-4 text-sm leading-6 text-indigo-950">
          <p role="status" className="font-semibold">
            A browser cannot reliably record the same phone call running on this
            device.
          </p>
          <p className="mt-2">
            Continue without recording, then use AI Debrief, Voice Journal, or
            an authorised import when available.
          </p>
        </div>
      ) : !canRecord ? (
        <p
          role="status"
          className="mt-4 rounded-xl bg-slate-50 p-4 text-sm text-slate-700"
        >
          Live recording is available while an interaction is planned or in
          progress. Use AI Debrief for completed interactions.
        </p>
      ) : state === "unsupported" || state === "permission_denied" ? (
        <div className="mt-4 rounded-xl border border-amber-200 bg-amber-50 p-4">
          <p role="alert" className="text-sm font-semibold text-amber-950">
            {state === "unsupported"
              ? "This browser does not expose a supported audio recording format."
              : error}
          </p>
          <Link
            href={fallbackHref}
            className="mt-3 inline-block font-bold text-brand-secondary hover:underline"
          >
            {fallbackLabel}
          </Link>
        </div>
      ) : (
        <>
          {(state === "ready" || (state === "failed" && !recording)) &&
          !recoveryRecording ? (
            <>
              {interactionType === "online_meeting" ? (
                <fieldset className="mt-5 rounded-xl border border-slate-200 p-4">
                  <legend className="px-1 text-sm font-bold text-slate-950">
                    Audio sources
                  </legend>
                  <label className="flex items-start gap-3 text-sm leading-6">
                    <input
                      type="radio"
                      name={`recording-source-${interactionId}`}
                      className="mt-1 h-5 w-5"
                      checked={captureMode === "shared_audio_microphone"}
                      disabled={!captureSupport.sharedAudioMicrophone}
                      onChange={() => {
                        setCaptureMode("shared_audio_microphone");
                        setError(null);
                        setSourceNotice(null);
                      }}
                    />
                    <span>
                      <strong>Shared meeting audio + microphone</strong>
                      <span className="block text-slate-600">
                        Choose the meeting tab or screen and enable its
                        share-audio option. The browser-supplied audio track and
                        your microphone are combined; display video is never
                        recorded or uploaded.
                      </span>
                    </span>
                  </label>
                  <label className="mt-3 flex items-start gap-3 text-sm leading-6">
                    <input
                      type="radio"
                      name={`recording-source-${interactionId}`}
                      className="mt-1 h-5 w-5"
                      checked={captureMode === "microphone_only"}
                      onChange={() => {
                        setCaptureMode("microphone_only");
                        setError(null);
                      }}
                    />
                    <span>
                      <strong>Microphone only</strong>
                      <span className="block text-slate-600">
                        Other participants are not captured unless their audio
                        is audible through your microphone.
                      </span>
                    </span>
                  </label>
                  {!captureSupport.sharedAudioMicrophone ? (
                    <p
                      role="status"
                      className="mt-3 rounded-lg bg-amber-50 p-3 text-sm text-amber-950"
                    >
                      Shared meeting audio is unsupported in this browser.
                      Microphone-only capture remains available.
                    </p>
                  ) : null}
                </fieldset>
              ) : null}
              <label className="mt-5 flex items-start gap-3 rounded-xl border border-slate-200 p-4 text-sm leading-6">
                <input
                  type="checkbox"
                  className="mt-1 h-5 w-5"
                  checked={consentConfirmed}
                  onChange={(event) =>
                    setConsentConfirmed(event.target.checked)
                  }
                />
                <span>
                  I confirm participants have received any required notice and I
                  have authority to record. Audio may capture customer
                  participants and may be processed by the configured external
                  transcription service. Consent rules vary by jurisdiction.
                </span>
              </label>
            </>
          ) : null}

          {state === "interrupted" ? (
            <p
              role="status"
              className="mt-5 rounded-xl border border-amber-200 bg-amber-50 p-4 text-sm leading-6 text-amber-950"
            >
              An unfinished recording was found. If it is still recording in the
              original tab, finish it there. The microphone is off in this tab.
              {recording?.lifecycleStatus === "uploading"
                ? " You can finalise here once all saved chunks are verified."
                : null}
            </p>
          ) : null}

          <div className="mt-5 rounded-2xl bg-brand-primary p-5 text-white">
            <p className="text-xs font-bold uppercase tracking-wide text-slate-300">
              Recording status
            </p>
            <p aria-live="polite" className="mt-2 text-lg font-semibold">
              {state.replaceAll("_", " ")}
            </p>
            <p
              aria-label="Elapsed recording time"
              className="mt-2 font-mono text-4xl tabular-nums"
            >
              {elapsedLabel(elapsedSeconds)}
            </p>
            {uploadedChunks > 0 ? (
              <p className="mt-2 text-sm text-slate-300">
                {uploadedChunks} secure chunk{uploadedChunks === 1 ? "" : "s"}{" "}
                uploaded
              </p>
            ) : null}
            <dl className="mt-4 grid grid-cols-2 gap-3 text-xs text-slate-300 sm:grid-cols-4">
              <div>
                <dt>Connection</dt>
                <dd className="mt-1 font-bold text-white">
                  {online ? "Online" : "Offline"}
                </dd>
              </div>
              <div>
                <dt>Capture mode</dt>
                <dd className="mt-1 font-bold text-white">
                  {captureMode === "shared_audio_microphone"
                    ? "Shared + microphone"
                    : "Microphone only"}
                </dd>
              </div>
              <div>
                <dt>Microphone</dt>
                <dd className="mt-1 font-bold capitalize text-white">
                  {microphoneDeduplicated ? "Included once" : microphoneState}
                </dd>
              </div>
              {interactionType === "online_meeting" &&
              captureMode === "shared_audio_microphone" ? (
                <>
                  <div>
                    <dt>Shared audio</dt>
                    <dd className="mt-1 font-bold capitalize text-white">
                      {sharedAudioState}
                    </dd>
                  </div>
                  <div>
                    <dt>Shared surface</dt>
                    <dd className="mt-1 font-bold text-white">
                      {displaySurfaceLabel(displaySurface)}
                    </dd>
                  </div>
                </>
              ) : null}
              <div>
                <dt>Screen wake</dt>
                <dd className="mt-1 font-bold text-white">
                  {wakeLockActive ? "Requested" : "Not guaranteed"}
                </dd>
              </div>
            </dl>
            {sourceNotice ? (
              <p
                role="status"
                className="mt-3 rounded-lg bg-white/10 p-3 text-sm font-semibold text-white"
              >
                {sourceNotice}
              </p>
            ) : null}
            {pendingChunkCount > 0 ? (
              <p className="mt-3 text-sm font-semibold text-amber-200">
                {pendingChunkCount} audio chunk
                {pendingChunkCount === 1 ? "" : "s"} queued in this tab
              </p>
            ) : null}
          </div>

          <div className="mt-5 flex flex-wrap gap-3">
            {(state === "ready" || state === "failed") &&
            !recording &&
            !recoveryRecording ? (
              <button
                type="button"
                className="primary-button min-h-12 px-6"
                disabled={startDisabled || historyLoading || !consentConfirmed}
                onClick={() => void start()}
              >
                {interactionType === "online_meeting"
                  ? captureMode === "shared_audio_microphone"
                    ? "Start shared audio capture"
                    : "Start microphone capture"
                  : "Start recording"}
              </button>
            ) : null}
            {state === "recording" && pauseSupported ? (
              <button
                type="button"
                className="secondary-button min-h-12 px-6"
                onClick={pause}
              >
                Pause
              </button>
            ) : null}
            {state === "paused" ? (
              <button
                type="button"
                className="secondary-button min-h-12 px-6"
                onClick={resume}
              >
                Resume
              </button>
            ) : null}
            {state === "recording" || state === "paused" ? (
              <button
                type="button"
                className="primary-button min-h-12 px-6"
                onClick={stop}
              >
                Stop and upload
              </button>
            ) : null}
            {(state === "interrupted" || state === "failed") &&
            canRetryFinalization ? (
              <button
                type="button"
                className="primary-button min-h-12 px-6"
                onClick={() => void retryFinalization()}
              >
                Retry finalisation
              </button>
            ) : null}
            {state === "failed" && pendingChunkCount > 0 ? (
              <button
                type="button"
                className="primary-button min-h-12 px-6"
                disabled={!online}
                onClick={() => void retryQueuedChunks()}
              >
                Retry queued audio
              </button>
            ) : null}
            {canCancel ? (
              <button
                type="button"
                className="secondary-button min-h-12 px-6"
                disabled={cancelling || historyLoading}
                onClick={() => void cancel()}
              >
                Cancel recording
              </button>
            ) : null}
            {(state === "interrupted" || historyNeedsRetry) &&
            state !== "processing" ? (
              <button
                type="button"
                className="secondary-button min-h-12 px-6"
                disabled={cancelling || historyLoading || active}
                onClick={() => void load()}
              >
                Refresh recording status
              </button>
            ) : null}
            {state === "processing" ? (
              <button
                type="button"
                className="secondary-button min-h-12 px-6"
                onClick={() => void load()}
              >
                Refresh transcription status
              </button>
            ) : null}
          </div>
        </>
      )}

      {recording?.externalProcessing ? (
        <p className="mt-4 text-xs leading-5 text-slate-500">
          {progressiveTranscriptionEnabled
            ? "External processing is configured for live transcription. Oryntela may send audio during capture, with final batch processing after finalisation."
            : "External processing is configured for transcription. Oryntela sends audio only after finalisation."}
        </p>
      ) : null}
      {progressiveTranscriptText && !transcription?.text ? (
        <div className="mt-5 rounded-xl border border-indigo-200 bg-indigo-50 p-4">
          <p className="text-xs font-bold uppercase tracking-wide text-indigo-800">
            Live transcript · provisional
          </p>
          <p className="mt-2 text-xs leading-5 text-indigo-950">
            Recent provider text may change. The complete recording is still
            processed after finalisation.
          </p>
          <div
            aria-live="polite"
            className="mt-3 max-h-64 overflow-y-auto whitespace-pre-wrap text-sm leading-6 text-slate-800"
          >
            {progressiveTranscriptText}
          </div>
        </div>
      ) : null}
      {visibleTranscription ? (
        <div className="mt-5 rounded-xl border border-brand-secondary/25 bg-brand-secondary/10 p-4">
          <p role="status" className="font-semibold text-brand-primary">
            {visibleTranscription.safeMessage}
          </p>
          {showTranscript &&
          (!reviewOnly || visibleTranscription.status === "completed") &&
          visibleTranscription.text ? (
            <div className="mt-3 max-h-64 overflow-y-auto whitespace-pre-wrap text-sm leading-6 text-slate-800">
              {visibleTranscription.text}
            </div>
          ) : null}
        </div>
      ) : null}
      {error && (reviewOnly || state !== "permission_denied") ? (
        <p
          role="alert"
          className="mt-4 rounded-xl bg-red-50 p-4 text-sm text-red-900"
        >
          {error}
        </p>
      ) : null}
    </section>
  );
}
