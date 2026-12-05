# Conversation product foundations

## Current implementation

Migrations `0067_conversation_foundations` through
`0078_private_note_draft_sources` add the durable foundations behind the
conversation-first interface. They do not activate live providers, outbound
delivery or native capture.

### Conversation initiatives and memory

`conversation_threads` are lightweight, tenant-owned buying-initiative groups;
they do not require an Opportunity or pipeline stage. Company and participant
overlap can produce ranked suggestions, but it never assigns a conversation.
Only an authenticated user confirmation creates or corrects the one-to-one
thread assignment. Assignments, corrections and thread metadata changes use
optimistic locks and append metadata-only audit events. Company compatibility is
derived from the direct Interaction company plus linked Opportunity and Person;
conflicting relationships fail closed instead of choosing a precedence. Clearing
an assignment retains a thread-free state row and increments its lock version, so
remove/recreate cycles cannot reset the logical resource and admit an ABA stale
write.

The memory projection keeps current-conversation framework coverage separate
from cumulative confirmed-thread coverage. Cumulative reads include validated
Interaction Intelligence snapshots only from completed, non-deleted
conversations in the confirmed thread. An eligible snapshot also requires its
Capture Session to remain completed and non-deleted and every referenced
Evidence row to remain verified, available, non-deleted and bound to that same
Interaction and session. A stale or deleted source therefore disappears from
both current and cumulative coverage. Eligible records retain source titles and
dates and reuse the existing conflict and staleness rules. There is deliberately
no company-wide fallback: separate initiatives at one company remain separate,
and private user workspaces are never projected into shared thread memory.

Confirmed initiative history is a separate metadata-only projection. It returns
at most the 20 most recent earlier, non-deleted conversations that a user
explicitly assigned to the same initiative, ordered by their effective
conversation time and bounded by both the current conversation and the current
time. The current and later conversations are excluded. Each item contains only
the Interaction identifier, title, type, lifecycle status and effective timestamp
and links back to its source. The projection is available when no methodology is
selected and does not imply that the conversation contains validated framework
evidence. Repository joins repeat the organisation predicate on assignments and
Interactions; PostgreSQL RLS remains defence in depth. It never joins private
workspaces, transcripts, Evidence or intelligence content and never falls back
to all conversations at the same company.

The memory response repeats the authoritative server-derived `organisationId`.
Assignment and suggestion summaries must match it, while current-conversation
coverage sources must match the requested Interaction. Browser consumers validate
the complete summary shape and fail closed atomically: a mixed-organisation memory
or directory payload is rejected in full rather than filtered. A failed later reload
does not replace previously verified memory; a rejected directory exposes no
initiative choices.

### Private user work

Live notes, enhanced notes and follow-up drafts are stored in
`conversation_user_workspaces`. Briefing preferences are stored in
`conversation_delivery_preferences`; exact generated previews and scheduled
deliveries are retained in `conversation_briefing_outbox` with an explicit
`preview` or `scheduled` intent. Preview rows are excluded from discovery and
claim queries and fail closed again before transport submission, so enabling a
provider cannot turn a local preview into an email. Every row carries both
organisation and user ownership. PostgreSQL RLS requires the transaction-local
trusted organisation and user settings, while repository queries repeat both
predicates.

Updates use a positive lock version. A stale browser receives a conflict; the
client keeps its local text visible and loads the latest authenticated private
workspace into a separate comparison snapshot. The user must explicitly use the
latest saved note or save a reviewed version. A reviewed save starts from the
latest workspace and lock, overlays only the reviewed local fields and therefore
does not replace newer unrelated enhanced-note or follow-up fields. A second
conflict repeats the comparison rather than forcing an overwrite.

The editor accepts a save confirmation only for the same conversation, user and
organisation, with the exact submitted text, review state and generation
fingerprint saved at the next revision. An unverified confirmation keeps local
edits visible and leaves any open conflict comparison available for retry.

A conflict while choosing a generated version gives the user **Load latest saved
draft** in the review panel. The refresh verifies the private workspace before
updating it. Local edits made while the request was pending stay visible for
comparison. The user must choose the generated version again after recovery.
The review panel also offers **Check status** before the first draft appears and
after earlier generations settle. It can discover later work in place and
preserves unsaved private edits.

**Review & follow-up** has one rough-note editor. For completed online and
in-person meetings with a saved recording, the verified transcript is visible
alongside private notes and follow-up. More capture options keeps authorised
imports and evidence controls available. Notes remain editable while saving
or choosing a generated draft, with workspace writes handled one at a time in
that browser. Edits made while a draft is applied are available to save once the
action finishes.

Returning to the browser tab or the Review & follow-up section checks the
recording again before showing its transcript. A recording deleted in another
session is no longer shown when review resumes. The private editor keeps its
saved draft and any edits still open in that tab.

Unsaved private edits prompt for confirmation before following an ordinary
same-tab workspace link. Links from an account's conversation history open a
new document so Browser Back also reaches the browser's unsaved-edit warning.
Staying keeps the editor and its private text in place. When recording safety
already blocks departure, its instruction takes priority. Reopening the
conversation loads the last committed draft, including a save that reached the
server before its confirmation was interrupted. Unsaved text stays in memory
until the editor closes. Navigation never saves or sends a draft.

Deterministic conversation search may match the authenticated owner's live notes,
enhanced notes and follow-up draft through a correlated lookup that repeats the
organisation, interaction and user predicates. Results remain ordinary conversation
metadata; private text, snippets and match reasons are not returned. Another member's
workspace cannot affect result existence, and private note matching is not projected
into Ask, shared memory or shared intelligence.

The Daily surface separately projects a maximum of five nonblank, unreviewed
follow-up drafts for the authenticated owner. Its repository query selects only
conversation metadata, repeats organisation and user predicates, excludes deleted
or unfinished conversations and orders by private-workspace update time with a
stable interaction-ID tie-break. Draft text and workspace identifiers never leave
the private table. A failed private source degrades to an unavailable empty section
without declaring the user caught up; Home treats that availability flag as a
partial failure instead of presenting a false empty-queue message. Editing a
nonblank draft marks the current private workspace value unreviewed; a successful
save persists that state. An ordinary unchanged save preserves the review flag,
while a failed review save remains pending. Home continues to receive review
metadata only and removes the item only after the reviewed save is persisted.

Original debrief answers and accepted evidence remain in their existing records.
A browser-local value can be explicitly imported only when its stored owner ID
matches the authenticated server workspace owner. Older unscoped keys are
detected but neither displayed nor imported because their owner cannot be
verified. Owner-tagged browser drafts require an explicit authenticated ownership
check before their contents are loaded. The browser-only view also exposes a
manual `.txt` export for currently visible content before linking, without
weakening the ownership boundary.
The browser-only review control binds its first action to the displayed draft
before checking ownership. A newer edit or a changed source still requires a
fresh action before writing to the browser.
Live notes require an explicit save and survive media-capture failures in the
web interface. They remain separate from generated enhanced notes. Regeneration
presents an explicit replacement choice and leaves the current private draft
untouched until the user accepts the new generated version.

For automatic post-conversation generation, one nonblank snapshot of up to
20,000 characters from the current owner's live notes is pinned under the
trusted organisation-and-user context for that generation. The existing
100,000-character workspace save boundary remains unchanged; a longer saved note
is preserved and the automatic generation is transcript-only. The snapshot is
untrusted personal content and remains inside the owner-private generation
boundary. It is composed with the pinned transcript
result only to produce private enhanced notes; it is not copied into tenant-wide
AI jobs or artefacts, follow-up source material, conversation memory or shared
intelligence. The original live notes remain unchanged. Optimistic locking and
explicit generated-version application continue to preserve user edits. A later
live-note save neither mutates the pinned snapshot nor claims to create a new
note-only generation.

Automatic post-conversation generation writes its private draft generation ID
atomically into a nullable internal AI-job column only when it creates a job.
Database triggers make that origin immutable, and the non-public creation audit
must independently agree with the durable origin, requester and transcript
trace. A missing, cleared, malformed, duplicated or mismatched audit therefore
fails closed rather than making automatic work look manual. The private
orchestrator reads only jobs and artefacts tagged with its exact generation;
manual and organisation-shared reads accept only untagged work. Its deliberately
neutral capability set is executive summary, decisions, action items, open
questions and follow-up draft—never the sales-only extraction set or Next Best
Action. Those structured jobs and the follow-up composer remain transcript-only.
After the transcript-derived prerequisites complete, the owner-private local
composer may use the pinned personal-note snapshot for enhanced notes only. The
composer fails with safe metadata instead of truncating either the verbatim note
or transcript-derived evidence if the rendered enhanced notes would exceed the
workspace save boundary. Raw personal notes, rendered prompts and note-derived
private content stay out of AI
job metadata, shared artefacts, logs and audits. Creation audits are revalidated
before a completed prerequisite is consumed or materialised. Before an automatic
job enters an executor, and again immediately before each provider request, the
worker re-establishes the linked owner's private RLS context and rechecks the
feature gate, completed/non-deleted Interaction, active membership, current data
notice and immutable source recording/evidence authority. Transcript corrections
inherit that source owner and consent lineage rather than falling back to the
Interaction creator. A missing, mismatched or revoked source cancels only jobs
carrying that durable automatic origin and its private generation, without
cancelling unrelated manual AI work. Only the deterministic local note-composition
path is verified; no live provider is activated. Migration downgrade refuses to
discard the origin column while any tagged AI job remains.

Private workspace, draft-generation and preference records are deleted by their
membership, interaction or organisation foreign-key lifecycle. A data export
includes the pinned personal-note snapshot, private workspace, generated draft,
preference and local-outbox content only for the user who requested that export;
organisation-shared knowledge remains organisation data. Knowledge exports
include the retained original document as base64 as well as its filename, media
type, extracted text and review metadata.

### Knowledge ingestion

`company_knowledge_ingestion_jobs` is a bounded queue processed by the existing
worker. Fetching/extraction and deterministic synthesis are separate
interfaces. PDF, DOCX and plain text are parsed with file, archive, response and
text limits. Production document parsing runs in a child process with memory,
CPU and wall-clock bounds; the worker terminates the child at the deadline, so
a timed-out parser cannot continue consuming worker resources. Website fetches
require HTTPS, resolve only public addresses, pin
the validated address for the request, revalidate every redirect, limit
redirects and bytes, and reject unsupported content.

Website fetching is disabled by default. Local tests inject deterministic DNS
and HTTP fixtures; they do not contact customer sites. Extracted material is
untrusted source text, never an instruction. Only administrator-approved
sources are retrieved into preparation and debrief context. Refresh marks the
old approval stale until the new extraction is reviewed; retry and cancellation
retain explicit states and safe failure codes.

### Briefing outbox

Preferences are versioned and user-private. Morning and pre-meeting generation
uses the existing Daily and pre-interaction brief contracts. The local outbox
stores the exact subject, body, conversation link, intended time, source
fingerprint and delivery intent. Identical requests are deduplicated, a changed
meeting time supersedes the prior item, and a cancelled meeting cancels prepared
items. Exact-content preview rows are permanently non-deliverable and use a
separate deduplication namespace from scheduled rows.
Interaction updates and linked provider-calendar sync reconcile already
prepared rows immediately; a second preview request is not required. When an
authorised colleague changes a shared interaction, the server derives the
briefing owner from the locked interaction row and temporarily applies that
trusted owner context only for the bounded reconciliation update.
For a linked Microsoft 365 or Google Workspace calendar projection owned by
the same user, its latest synchronised start and state are authoritative for
the preview. This reuses the existing bounded provider-calendar contract, so a
synthetic connector reschedule or cancellation is reflected without a second
scheduling model.

The existing worker can now discover active owners with explicit saved
preferences, materialise one date-scoped timezone-aware morning row plus bounded
upcoming pre-meeting rows, discover due scheduled rows, claim them with a lease,
and persist `queued`, `sending`, `sent`, `failed` or `cancelled` outcomes. Here,
`sent` means the configured transport or provider accepted the submission; it
does not prove inbox delivery or exactly-once receipt. New
calendar items are picked up by the same polling worker; no parallel scheduler
or queue was added. A first run after the configured morning time materialises
that local date's deterministic row for same-day catch-up; its date-scoped key
and any existing sent row prevent replay. It rechecks the membership, user,
delivery preference,
current meeting time/state, mailbox capability and allowlisted relative link
while holding the row lock. Email content expands that path only against a
configured trusted application origin; production provider mode requires the
exact approved HTTPS Oryntela origin. Preference changes reschedule or cancel
queued scheduled work. Retryable failures reuse one stable operation key; an
uncertain provider response or an expired `sending` lease becomes terminal
`failed` work and is never resubmitted automatically. This work order does not
ship a manual ambiguity-resolution operation; that tooling is explicitly
deferred, so operators must not clear or replay an ambiguous row by editing the
database. Once a
provider submission starts, its logical morning or interaction source remains a
durable fence: a changed fingerprint waits for the receipt, and an ambiguous
outcome blocks replacement delivery. This gives one automatic submission
attempt under ambiguity, not exactly-once delivery.

The feature and production launch profiles remain disabled by default. Local
mode is rejected outside development/test and maps mock, Google Workspace and
Microsoft 365 mailbox authority to the same deterministic no-network transport,
so each connector-specific permission path is exercised without sending mail.
Provider mode is an explicit configuration boundary that selects the existing
bounded Google/Microsoft mail clients only when their integration flags,
credentials and production approvals already pass. No live activation was
performed. Cross-tenant scheduler discovery remains a revoked-by-default
`SECURITY DEFINER` function; activation must grant only that exact function to
the approved worker role. Logs retain identifiers and safe status codes only,
never briefing bodies or addresses.

### Persistence acceptance

`pnpm test:e2e:full-stack` is the dedicated browser-to-API persistence gate. It
requires a migrated PostgreSQL database, a local API on port 8000 and the
deterministic local worker. Playwright starts the web app, changes briefing
preferences through the UI,
confirms the new row through the API, verifies it in an independent browser
context, and restores the original values. It also creates a synthetic
meeting-backed conversation, proves that a private note survives a reload, and
proves that a stale second browser receives an optimistic-lock conflict without
losing its local text or replacing the committed note. It then compares the local
and latest saved notes, saves an explicitly reviewed merge at the latest lock,
verifies that newer unrelated enhanced-note and follow-up fields survive, and
proves the result through both a browser reload and an API read. A separate synthetic
conversation proves that an owner's private-note phrase can find its conversation
without returning private note fields or a different private sentinel. The
account-first case dismisses a Browser Back warning, interrupts the confirmation
of an explicit follow-up save and reopens the committed draft from the original
account. It verifies that another account has no link to that conversation and
that the browser made only the private workspace save. Each acceptance scrubs
its synthetic private workspace before soft-deleting its meeting fixture.

The recording acceptance covers online and in-person conversations without CRM
links. It saves private notes and explicitly starts microphone-only capture with
Chromium's synthetic audio device. It verifies a saved audio chunk during capture,
then stops and finalises the recording. The local worker produces the final
transcript, private enhanced notes and a follow-up. The test verifies the exact
original note in the enhanced text and the transcript-only follow-up, then
confirms that the review status survives in a different browser context.

When someone starts a meeting from an account, they can enter its details
while the linked company is being verified. Submission waits for that check
to finish so a slow response cannot silently produce an unlinked meeting.
The account-first recording acceptance holds that check, creates the first
linked meeting and interrupts recording finalisation after audio is saved.
It reopens the live workspace from the account, finalises the same recording
with the microphone off and opens the transcript and private follow-up from
the account history in another browser context. The reopened recording reports
the original consent acknowledgement. The first session then deletes the
recording. Returning to either review hides the deleted transcript and preserves
the saved draft, its review status and unsaved private edits in the first tab.

CI provisions isolated PostgreSQL and private storage, applies migrations and
starts the API and worker with a fixture role subject to row-level security and
explicit worker permissions. It uses deterministic providers and keeps outbound
features disabled. Local runs use the same fixture environment from
[`conversation-persistence`](../../.github/workflows/ci.yml).

New in-person conversations use the same linked Meeting and final-transcript
pipeline as online conversations. The link is stable from creation through
capture and review, including when the conversation has no schedule, account or
opportunity. The existing rules for meeting-linked type changes and lifecycle
updates apply. For earlier in-person conversations without a Meeting link,
Review & follow-up displays the authorised recording and transcript. These
conversations use manual review and support recording-aware Debrief. Private
rough notes and follow-up stay editable in the same workspace.

Debrief uses the current final transcript only while the recording remains
eligible and has verified consent. Requesting recording deletion removes it
from Debrief's evidence as soon as the recording enters deletion, even when
storage cleanup needs a retry. Debrief rechecks the recording after extraction
before corroborating any items. A cancelled Debrief stays cancelled when a
pending provider request returns.

An interrupted batch transcription can be retried from the saved recording
after its claim expires. The worker keeps the original minute reservation and
accepts a transcript only from the current attempt. An exhausted recording
frees its slot for the next recording. When the audio was saved, Review & follow-up
shows the transcription failure and keeps private notes available. The transcript
endpoint stops returning the transcript when recording deletion begins.
During a Debrief answer save, the answer stays readable. If saving fails, the
editor returns with the same text ready to retry.

Uvicorn access logs are disabled in local, CI and production start commands because
their default format includes query strings. The existing structured HTTP log retains
the method, path, status, duration, request ID and trusted identity metadata without
search content. Managed-ingress query logging is not asserted by this repository and
must be checked with synthetic target-environment canaries before real-data activation.
