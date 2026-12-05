# Oryntela production launch runbook

- Status: healthy synthetic-only production; all paid/external/customer-data actions blocked pending owner approval
- Current production baseline: `cf9c1dd885f85c444714ebee4182aebb1b9d1fef`; deploy only the immutable post-review merge SHA recorded in the launch evidence
- Deployed migration head: `0078_private_note_draft_sources`
- Repository migration head for the next release: `0079_recording_claim_expiry`
- Owner/on-call: Kevin (owner-operated V1; use the controlled operational address, not personal details in public records)
- Customer data: none; WO-045 must pass before onboarding

## 1. Architecture and release boundary

The production candidate is the modular monolith described by [ADR 0077](../08-decisions/0077-australian-managed-modular-monolith-production-topology.md): standalone Next.js web, FastAPI API, one independently supervised worker, managed PostgreSQL 16, private S3-compatible storage and one controlled pre-deploy job that applies migrations and then audits worker-discovery authority before cutover. The API image installs PostgreSQL client 16 explicitly so `pg_dump`/`pg_restore` match the selected server major. The worker contains the AI, recording/transcription, Prospect, Campaign, reviewed action, Create, Microsoft, Google and CRM sync loops. There is no separate laptop cron, message broker or cache.

`infra/digitalocean/app.production.template.yaml` is preparation, not a live deployment. It keeps automatic deployment off, declares the externally managed apex/`www`/API domains without granting DigitalOcean DNS control, routes the API only on `api.oryntela.com.au`, makes API readiness the traffic gate and gives the worker a non-routable liveness check. App Platform supports liveness probes for workers and restarts a failed component ([DigitalOcean health checks](https://docs.digitalocean.com/products/app-platform/how-to/manage-health-checks/), verified 10 September 2026).

Production activation is fail-closed at distinct infrastructure and commercial points:

- Next build rejects an unsafe/crossed canonical URL, non-HTTPS origin, mock auth or non-production Clerk public key. The approved legal release permits publication, but does not itself authorise a trial, paid checkout, customer data or a broader public launch.
- `/health/ready` rejects a missing Clerk server secret or missing/non-40-hex `ORYNTELA_RELEASE_SHA` without returning the missing value or reason. The API readiness rejects unavailable PostgreSQL, incompatible migration, invalid auth/provider/worker configuration and missing production config. `production-preflight` also fails until the owner-approved Terms version and effective date are locked for acceptance.
- The PRE_DEPLOY job fails before API/worker cutover unless the configured runtime role is a login with neither `SUPERUSER` nor `BYPASSRLS` and no direct or transitive membership in any role with either privilege, and all five worker-discovery functions are owned by the connected isolated migration role, use `SECURITY DEFINER` with the fixed `pg_catalog, public` search path, grant runtime `EXECUTE` and deny `PUBLIC` execution. The audit never grants or repairs authority.
- The API's Terms service keeps acceptance unavailable while either legal document is draft. Trial activation and paid checkout recheck that server-owned authority before any provider or billing side effect and remain denied until the approved, effective-dated release is current.

This first deployment may contain synthetic data only. The target manifest intentionally disables real-data mode, cloud export, organisation deletion, live billing, Credits, external Prospect and every external connector.

## 2. Environment model

| Environment     | Identity/data                                                                    | Configuration and indexing                                                                                                                                                  | Providers                                                                          |
| --------------- | -------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------- |
| Development     | labelled mock auth and synthetic local data                                      | local HTTP permitted; normal developer SEO behaviour                                                                                                                        | deterministic mocks only unless a developer explicitly configures a test provider  |
| Test            | deterministic isolated fixtures; no external credentials                         | test runner; robots disallow all                                                                                                                                            | contract-compatible mocks; external credentials never skip tests                   |
| Preview/staging | separate Clerk development instance, synthetic data and separate database/bucket | `ORYNTELA_ENVIRONMENT=staging`; exact HTTPS origins; global `noindex`; production secrets prohibited                                                                        | all external execution off unless a bounded sandbox smoke is separately authorised |
| Production      | Clerk production instance; no customer data until WO-045                         | exact `.com.au` origins; legal version `2026-09-15` is indexable; trial requires exact administrator acceptance; checkout remains disabled; mock auth/connectors prohibited | all optional providers off until their individual approval gates pass              |

The complete production handoff template is `infra/environments/production.env.example`. Classification:

- Public/build: `ORYNTELA_ENVIRONMENT`, the three `NEXT_PUBLIC_*` origins, Clerk publishable key/template, `AUTH_MODE`, `MOCK_AUTH_ENABLED`, and the explicit HSTS switch. Public values are frozen into the web build.
- Required runtime secrets: Clerk secret; API database URL and provider CA; Clerk JWKS/issuer/audience values; outreach-suppression HMAC key; private bucket access keys; and object-signing secret.
- Required ordinary API config: environment/auth mode, JIT setting, safe log level, CORS, allowed hosts, storage endpoint/region and worker probe values.
- Initial fail-closed flags: billing, Credits, real data, export, deletion, external Prospect, integrations, action execution, mock connectors and all named connectors.
- Real-data-only config: legal approval/support references, retention, durable tenant-scoped S3 export storage and external-AI approval. Production exports never use the container filesystem and are served only through the authenticated API while the 24-hour grant remains valid.
- Backup-job-only secrets/config: source database URL and CA, source Spaces credentials, independent destination S3 credentials and a fresh AES-256-GCM key. These values are prohibited from the web, API, worker and migration components.
- Provider-specific secrets: connector master key and each OAuth client secret; Apollo/provider cost/approval references; OpenAI key/model if separately approved; and, only after the live Stripe activation gate, the mode-matched Stripe API/webhook secrets. Do not provision disabled-provider secrets pre-emptively.
- Optional tuning: every bounded timeout, quota, upload size and batch setting in `apps/api/.env.example`; absence uses typed defaults. Review those defaults against the approved launch profile, but they are not secrets.
- Test-only: mock auth, mock connectors, deterministic billing, Stripe `sk_test_`/test Prices and mock AI/provider selections. Production rejects test billing and accepts Stripe configuration only as explicit `live` mode with every fail-closed prerequisite.

No secret goes into Git, documentation, build arguments, `NEXT_PUBLIC_*`, fixtures, screenshots, support bundles or command arguments. Create values in the provider secret manager with owner/maintainer access restricted. Maintain a private inventory of owner, purpose, creation, last rotation and revocation path; store only safe references in change records.

Generate fresh random values in a private, non-recorded terminal and paste them
directly into the secret manager. The output of each command is the secret: do not
copy it through chat, put it in a ticket or leave it in captured terminal output.

```text
python3 -c 'import base64,secrets; print(base64.b64encode(secrets.token_bytes(32)).decode())'
python3 -c 'import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("="))'
python3 -c 'import secrets; print(secrets.token_urlsafe(48))'
```

Use the first only for `API_BACKUP_ENCRYPTION_KEY`, the second for `API_CONNECTOR_CREDENTIAL_MASTER_KEY`, and separate outputs of the third for suppression and object-signing keys. Never reuse development values or one purpose's key for another. Store a separately controlled offline recovery copy of the backup key; loss of the only copy makes every encrypted backup unusable.

## 3. Owner-approved infrastructure creation

Do none of this until the owner approves the current cost table and payment method.

1. Create a DigitalOcean project/team with account MFA and minimum roles. Create App Platform, a two-node highly available managed PostgreSQL 16 cluster and private Spaces resources in Sydney. A single-node database is not approved for paid/customer-data production.
2. Create separate migration/admin and runtime database roles. Runtime must be `NOSUPERUSER NOBYPASSRLS`. Limit its grants to database connect, schema use, table DML, sequence use and required application functions. The operator-only migration role owns the bounded `SECURITY DEFINER` worker-discovery functions and must have `BYPASSRLS` so those functions can return opaque queue identifiers across forced-RLS rows. Allow execution only to the function owner and named runtime. PRE_DEPLOY verifies each function's owner, definition, effective runtime execution and `PUBLIC` denial immediately after migration. It also rejects runtime membership in any `SUPERUSER` or `BYPASSRLS` role. The production preflight verifies the runtime connection. Restrict access to the app and controlled operator sessions. Use `verify_full_custom_ca` with DigitalOcean's provider CA for runtime, migration and backup connections.

   The required discovery functions are:

   - `public.revenueos_ai_worker_eligible_organisations(timestamptz, integer)`
   - `public.revenueos_knowledge_worker_eligible_organisations(integer)`
   - `public.revenueos_post_conversation_draft_worker_scopes(integer)`
   - `public.revenueos_briefing_worker_eligible_owners(timestamptz, integer)`
   - `public.revenueos_recording_worker_eligible_organisations(integer)`
3. Create bucket credentials scoped as narrowly as DigitalOcean supports. Block public access and CDN publication. Object keys/metadata must not contain customer names, emails or sensitive labels.
4. Enter secret values from the template in the control plane. Keep web, API/worker, migration and backup credentials separated; the web must never receive database/provider keys.
5. Configure platform alerts for deployment/domain failure, component restarts, CPU/memory, database health/storage/connection count and failed scheduled jobs. Route to Kevin's controlled operations destination.
6. Create the app from the reviewed spec for synthetic infrastructure and identity proof. Keep trial activation, paid checkout, customer data and public launch blocked until the legal pages are approved. Do not turn on deploy-on-push.

### Clerk production owner sequence (not performed)

Clerk's current production guide requires a separate production instance and
provider-issued DNS/certification steps
([Clerk production deployment](https://clerk.com/docs/guides/development/deployment/production)).
Clerk Pro is required for paid/customer-data production because Hobby does not provide
the required MFA/passkey and operational-log posture. After the owner approves Pro:

1. In the existing owner-controlled Clerk application, choose **Create production
   instance**, name the application **Oryntela**, and set the root application domain
   to `oryntela.com.au`. Review settings individually; SSO, integrations and paths do
   not copy automatically.
2. Set application access to **Invite-only**, enable Organisations, disallow personal
   accounts and user-created organisations, and keep only `org:admin` and
   `org:member` authority. Oryntela operators provision the matching records first;
   production JIT provisioning stays off.
3. Configure the hosted identity appearance with Oryntela name, approved logo/colours,
   `https://oryntela.com.au`, `support@oryntela.com.au`, and the final Privacy/Terms
   URLs.
4. Create the `oryntela-api` JWT template. Set its audience exactly equal to the
   chosen `API_CLERK_AUDIENCE`; preserve the active `org_id` and `org_role` claims
   and the optional `org_name`, `email` and `name` claims. Do not invent a tenant ID
   in the template. Copy the exact production issuer and JWKS URL from Clerk.
5. Restrict the production Frontend API/subdomain allowlist to the exact app origin,
   add only the repository's required sign-in/sign-up/organisation-selection return
   paths, and copy Clerk's generated DNS records into the DNS change for owner review.
6. Put `pk_live_` only in the documented public variable and `sk_live_` only in the
   web secret manager; put issuer/JWKS/audience only in API/worker configuration. No
   development key enters production or staging.
7. With a synthetic organisation, run invite, accept, sign-in, active-organisation
   selection, API token, sign-out/session revocation, disabled-member, protected-route
   and cross-tenant-denial checks. Record safe IDs/results, never JWTs. Production
   auth is not ready until all pass.

#### Clerk production CSP sources

The production web CSP follows Clerk's manual Next.js requirements
([Clerk CSP guidance](https://clerk.com/docs/guides/secure/best-practices/csp-headers),
verified 13 September 2026) without importing development-instance wildcards into
production:

- The Frontend API origin is decoded from the `pk_live_` publishable key and must
  equal `https://clerk.oryntela.com.au`, derived from the canonical
  `https://oryntela.com.au` site origin. It is allowed only by `script-src` (ClerkJS
  loading) and `connect-src` (browser Frontend API calls). A malformed key, another
  hostname, an HTTP site origin or header-shaped input fails the build.
- `https://challenges.cloudflare.com` is allowed by `script-src` and `frame-src`
  for Clerk's challenge flow. `https://*.protect.clerk.com` is allowed by those same
  directives for Clerk abuse/fraud protection, while `connect-src` uses the
  provider-required `https://*.protect.clerk.com:*` source because that service may
  use non-443 ports.
- `worker-src 'self' blob:` supports Clerk's documented worker path. The pre-existing
  `style-src 'unsafe-inline'` remains because Clerk uses runtime CSS-in-JS, and the
  App Router already requires the pre-existing `script-src 'unsafe-inline'` unless a
  separate nonce/`strict-dynamic` design is adopted. Production does not include
  `unsafe-eval`; development retains it for the Next.js development runtime.
- Clerk's `https://img.clerk.com` requirement is already covered by the existing
  `img-src https:` policy. That broader image policy remains because authenticated
  visual-evidence features intentionally display tenant-authorised HTTPS resources;
  changing it is outside this remediation.
- `https://*.clerk.accounts.dev` and `https://*.clerk.com` remain non-production
  compatibility sources only. Production permits neither source and has no bare
  wildcard.

The custom account portal is a top-level destination, not an embedded frame, so
`accounts.oryntela.com.au` is not added to `frame-src`. Add no Clerk source to CSP
merely because it exists in DNS.

### Stripe live preparation record (inactive)

WO-054B makes the adapter production-capable. The checked-in production template
deliberately remains `API_FEATURE_BILLING_ENABLED=false`,
`API_BILLING_PROVIDER_NAME=deterministic`, `API_BILLING_MODE=test`, tax treatment
unset and all live Stripe references empty. The live DigitalOcean target separately
holds encrypted live Stripe references and `inclusive` tax treatment, but preserves
`API_FEATURE_BILLING_ENABLED=false`. The owner confirmed GST-inclusive fixed customer
totals on 11 September 2026, completed Stripe certification on 15 September 2026,
and the read-only live preflight passes. The remaining sequence is:

1. **Complete 15 September 2026:** owner approved the exact final Privacy Policy and
   Terms, shared effective date `2026-09-15` and production publication. The release
   change records the exact versions and canonical fingerprints.
2. Deploy the approved release and prove public legal links, durable acceptance and
   production preflight while billing remains disabled.

Completed inactive Stripe control-plane preparation, retained here as the recovery
record:

1. Oryntela branding and Stripe-accepted statement descriptors are configured. The
   existing 14-day Complete trial remains outside Stripe: no card, automatic
   conversion or automatic charge.
2. The following exact live Products/Prices exist. Enterprise remains a manual
   commercial process; no self-service Enterprise Price, production Credit pack,
   coupon or Stripe Tax configuration was created.

   | Environment reference               | Amount/recurrence    | Required Price metadata                                         |
   | ----------------------------------- | -------------------- | --------------------------------------------------------------- |
   | `API_STRIPE_PRICE_CORE_MONTHLY`     | AUD 200 every month  | `oryntela_plan_version_id=ee299a7d-3f12-5845-847e-3425f78ed6f2` |
   | `API_STRIPE_PRICE_CORE_ANNUAL`      | AUD 2,000 every year | `oryntela_plan_version_id=ee299a7d-3f12-5845-847e-3425f78ed6f2` |
   | `API_STRIPE_PRICE_GROWTH_MONTHLY`   | AUD 350 every month  | `oryntela_plan_version_id=2d8aa6a4-30aa-52e8-8273-3859210a8406` |
   | `API_STRIPE_PRICE_GROWTH_ANNUAL`    | AUD 3,500 every year | `oryntela_plan_version_id=2d8aa6a4-30aa-52e8-8273-3859210a8406` |
   | `API_STRIPE_PRICE_COMPLETE_MONTHLY` | AUD 500 every month  | `oryntela_plan_version_id=43cb5fa7-1b0b-5ca7-b5a3-740bd3e063a0` |
   | `API_STRIPE_PRICE_COMPLETE_ANNUAL`  | AUD 5,000 every year | `oryntela_plan_version_id=43cb5fa7-1b0b-5ca7-b5a3-740bd3e063a0` |

3. The live target stores only encrypted secrets and references: the exact verified
   `acct_` account ID as `API_STRIPE_ACCOUNT_ID`, the six Price IDs above, `sk_live_`
   secret as `API_STRIPE_SECRET_KEY`, `API_BILLING_TAX_TREATMENT=inclusive`, the
   approved `API_BILLING_TAX_POLICY_REFERENCE`, exact HTTPS return URLs and
   `API_STRIPE_API_VERSION=2026-08-26.dahlia`. The feature flag remains false.
4. The live webhook is configured at
   `https://api.oryntela.com.au/api/v1/billing/webhooks/stripe`, pinned to
   `2026-08-26.dahlia` and subscribed only to `checkout.session.completed`,
   `customer.subscription.updated`, `customer.subscription.deleted`, `invoice.paid`,
   `invoice.payment_failed`, `invoice.finalized`, `invoice.voided` and
   `invoice.marked_uncollectible`. Store its `whsec_` value only as
   `API_STRIPE_WEBHOOK_SECRET`.
   The adapter must use subscription-schedule phase `duration` fields; Dahlia does not
   accept the removed `iterations` parameter.
5. The separate live customer portal allows invoice history, customer-information
   updates and payment-method updates. Cancellation and subscription changes remain
   disabled. Its live `bpc_` ID is stored as
   `API_STRIPE_PORTAL_CONFIGURATION_ID`.
6. `API_BILLING_PROVIDER_NAME=stripe` and `API_BILLING_MODE=live` are configured with
   the feature flag false. The exact release's read-only production preflight passes
   authenticated Account, Price and portal retrieval, including account identity,
   charge/payout readiness, portal action policy, ID, mode, activity, AUD amount,
   recurrence and plan-version metadata.

No customer, charge or subscription was created by this preparation. The future
paid-customer gate remains unapproved:

1. Only after separate written authority, run one synthetic/minimum live smoke using
   an owner-controlled test identity: admin starts server-owned Core monthly checkout,
   Stripe-hosted collection settles the minimum authorised real transaction, the
   webhook establishes the paid item period/latest paid invoice, the success page
   confirms only after reconciliation, portal loads, end-of-period cancellation and
   reactivation reconcile, and duplicate/stale delivery causes no second effect.
2. Confirm the database's mode-scoped account/subscription/invoice/receipt projection,
   `paid_through`, commercial transition, support view and Stripe dashboard agree;
   capture safe identifiers/results only and refund only under separately approved
   policy.
3. Only then enable `API_FEATURE_BILLING_ENABLED=true` for the paid-customer path and
   monitor failed webhooks, reconciliation-required operations and payment failures.

This future sequence is a runbook, not permission. Raw card data stays entirely in
Stripe-hosted Checkout/portal surfaces; Oryntela does not claim PCI certification.

## 4. Database migration and deployment

Before every release:

1. Record commit SHA, migration head, operator/change reference and rollback release. Confirm required CI and secret/dependency audits pass.
2. Confirm a recent recoverable database backup and the last restore result. Schedule a paused window when the previous release cannot use the new schema. For the first release with `0079_recording_claim_expiry`, stop recording capture and the previous worker before PRE_DEPLOY. Confirm the discovery function is owned by the migration principal. Inspect its named grant for `revenueos_runtime` before PRE_DEPLOY. If that grant is absent, the function owner applies `GRANT EXECUTE ON FUNCTION public.revenueos_recording_worker_eligible_organisations(integer) TO revenueos_runtime` within the approved change. Migration `0079` keeps the owner and named grants and revokes access through `PUBLIC`.
3. Run `alembic current` and verify the source state. Never edit `alembic_version` manually.
4. Let PRE_DEPLOY run once using the migration credential. App Platform must use the explicit shell wrapper `/bin/sh -c 'alembic upgrade head && revenueos-operations deployment-database-preflight --runtime-role revenueos_runtime'`; a bare `&&` run command is passed to Alembic as an argument instead of chaining the audit. The second command uses only the migration connection and the non-secret expected role name; it never receives the runtime password.
5. Verify `alembic current` matches the migration head recorded for the candidate. Run `alembic check` and the broader `revenueos-operations production-preflight` from the release image. Require `terms_acceptance_release=pass`. Before real customer data, also require `paid_customer_resilience_gate=pass`, backed by a fresh capacity/resilience review and explicit owner approval of the resulting production cost. A draft release or the downsized pre-launch profile must keep the overall result blocked.
6. Deploy the API and require `/health/live` = 200 and `/health/ready` = 200 before traffic. Start the exact same release's single worker and require its private liveness probe. Deploy web and require `/health/ready` = 200.
7. Run the synthetic smoke matrix below. Inspect safe error rate/restarts and queue summaries before marking the release healthy.

If migration fails before the schema advances, confirm the deployed head before restoring the previous release. If `0079` commits and the authority audit fails, keep the release paused. The previous API expects exactly `0078` and can fail readiness on `0079` even before cutover. Preserve the database and backup, diagnose the failing check with the migration role, repair the specific grant or function definition in a reviewed transaction, then rerun PRE_DEPLOY from the `0079` release. Require the same named runtime login, fixed search path and `PUBLIC` denial. A schema downgrade requires the specific migration's documented data-loss review, explicit owner approval and a verified backup.

## 5. Backup, restore and objectives

Production policy and WO-054 proof:

- database: DigitalOcean automatic encrypted backups/PITR plus the independent logical bundle; named owner checks managed-backup health daily;
- application logical bundle: the scheduled App Platform job runs daily at 03:30 Australia/Sydney, streams `pg_dump` plus every source Spaces object through AES-256-GCM, authenticates the format-v2 manifest with a domain-separated HMAC-SHA256 key, uploads each encrypted payload to private AWS S3 Standard in Sydney, uploads the manifest last only after remote size/SHA-256 metadata verification, then downloads and cryptographically verifies the committed bundle before reporting success;
- retention: enable AWS versioning and apply
  `infra/aws/independent-backup-lifecycle.json`; current backup keys expire after
  14 days, any noncurrent versions expire one day after becoming noncurrent,
  incomplete multipart uploads expire after one day, and a separate rule removes
  expired delete markers. S3 evaluates lifecycle asynchronously, so 14 days is a
  rotation threshold rather than a deletion-to-the-second guarantee;
- secrets/config: provider-controlled recovery/escrow owned separately and never copied into the bundle; maintain a separately controlled offline copy of the backup encryption key; and
- drill: synthetic before launch, named cloud restore before customer data, quarterly during beta and after material hosting/schema changes. The initial named-cloud restore proof passed before any customer data was introduced.

The private AWS Sydney bucket, encryption, versioning, 14-day lifecycle, least-privilege
job credential, daily 03:30 schedule and initial restore proof are active. The broken
credential was removed after the replacement was proven, leaving only the intended
working backup credential active. Preserve content-free daily freshness monitoring and
repeat the restore drill quarterly and after material hosting or schema changes.

### Downsized pre-launch profile

The 15 September 2026 owner decision reduces web, API and worker to one 512 MiB
shared-CPU container each and PostgreSQL to the 1 GiB single-node development tier.
This profile is for synthetic pre-launch work only and is not the paid-customer
resilience standard. Before customer onboarding or real customer data, reassess the
database and component sizes, database connection limits and HA/standby requirement;
rerun health, production-equivalent load and recovery tests; and obtain explicit
owner approval for the resulting production cost. The configuration and preflight
controls described in [Real-data production operations](real-data-operations.md)
enforce that gate for real-data mode, live billing enablement and operator-assisted
organisation/member provisioning, member re-enablement, trial or paid-plan activation.

The logical-backup source principal is a dedicated, tightly controlled backup/migration
principal able to read all tenant rows despite forced RLS. Never grant that authority
to the API/worker runtime role. The isolated restore target should be owned by the
migration principal; reapply and verify least-privilege runtime grants before application
smoke testing.

Remote commands (all source/destination/target credentials injected through the
dedicated job environment, never as command arguments):

```text
revenueos-backup create-remote
revenueos-backup verify-remote --backup-id <backup-id>
revenueos-backup restore-remote --backup-id <backup-id> \
  --confirm "RESTORE <backup-id> TO CONFIGURED NAMED TARGET"
```

Before the first backup, the owner applies and reads back the checked-in lifecycle
policy from a private authenticated AWS session. Replace only the bucket placeholder;
the policy itself contains no account identifier or secret:

```text
aws s3api put-bucket-versioning --bucket <independent-backup-bucket> \
  --versioning-configuration Status=Enabled
aws s3api put-bucket-lifecycle-configuration \
  --bucket <independent-backup-bucket> \
  --lifecycle-configuration file://infra/aws/independent-backup-lifecycle.json
aws s3api get-bucket-versioning --bucket <independent-backup-bucket>
aws s3api get-bucket-lifecycle-configuration \
  --bucket <independent-backup-bucket>
```

Require the read-back to match the reviewed policy. This does not prove expiry until
an aged synthetic object, its noncurrent version and its expired delete marker have
each disappeared; record that later observation as owner-controlled recovery evidence.

Create reads the dedicated source database/Spaces variables and writes only to the
independent destination. Restore reads the isolated target from the
`API_BACKUP_RESTORE_TARGET_*` variables. The local `create`, `verify` and `restore`
commands remain available for synthetic development drills only.

After restore, verify counts/invariants, `alembic current`, `alembic check`, runtime-role/RLS/cross-tenant tests, object reconciliation and API readiness; then destroy test resources. Never restore production data to a developer laptop. V1 recommended RPO is 24 hours and RTO is four hours, internal targets only—not contractual SLAs.

## 6. Monitoring and daily operations

At start and end of the owner-operated support window:

1. Check web `/health/ready`, API `/health/live` and `/health/ready`, last deploy SHA, component restart alerts, worker probe, database status/backups and object-storage availability.
2. For every approved organisation run `revenueos-operations tenant-preflight`, `queue-status` and, when needed, the metadata-only `support-bundle`. Alert on growing pending/retry counts, queue oldest age over five minutes twice, expired leases, `unknown_external_state`, `unknown_delivery_state`, provider `degraded/rate_limited/needs_reauth`, billing reconciliation required or repeated safe failure codes.
3. Verify the previous scheduled retention and remote-backup jobs completed. Enable App Platform's native failed-job-invocation alert to the controlled operations email and inspect the latest backup manifest/job activity for freshness at each support-window check; a failure alert cannot detect a missed invocation by itself. Maintenance remains tenant-scoped: add one scheduled job per approved organisation only after provisioning, first running `retention --dry-run`; do not place customer UUIDs in this public template.
4. Review API 5xx/error-rate and latency, failed billing webhook counts, provider dashboards only for activated providers, storage/DB capacity and security/auth anomalies. App Platform retains build and deploy logs for 90 days, but its unforwarded runtime logs are live-only; the last crash output remains available separately. Before customer data, configure a privacy-reviewed destination with at least 14 days' runtime-log retention or record an explicit owner acceptance of the residual incident-investigation gap. Never infer a statutory retention period.

Platform probes and live logs are the zero-additional-cost synthetic pre-launch monitoring baseline. They detect stopped/stale processes, readiness, deploy/domain/job failure and resource pressure. They do not provide durable runtime-log retention, detect a missed backup invocation, replace tenant queue checks or replace a privacy-reviewed error-reporting system. No third-party error-reporting account is created in WO-054; evaluate a retained destination from measured need and send no content, tokens, email bodies, Evidence, prompts, object keys, card data or Deal Room tokens.

### Managed PostgreSQL maintenance

For a provider-scheduled PostgreSQL patch, do not change the window or force an early restart merely to close a checklist. Before the window, require a fresh completed independent backup, healthy web/API/worker probes, the expected single Alembic head, a passing production preflight and no unresolved tenant-isolation or queue-reconciliation failure. DigitalOcean applies OS or database-engine patches by creating an updated cluster, replicating data and changing the cluster's underlying address behind DNS; clients must retain normal reconnect behaviour.

After the window, confirm the cluster is online on the same PostgreSQL major version, then recheck DNS resolution, API liveness/readiness, worker health, `alembic current`, `alembic check`, runtime-role `NOSUPERUSER NOBYPASSRLS`, transaction-local tenant reset/forced-RLS denial, queue state and the next scheduled backup. Record the provider maintenance event and observed latency. A major-version upgrade is a separate reviewed change with its own compatibility, rollback and recovery evidence.

The Deal Room has a single-instance in-memory limit (default 120 requests/minute per address/token), signed/revocable bearer grants and noindex/no-store headers. Billing webhooks enforce signatures, replay/idempotency, timestamp bounds and a 1 MB body cap. Authenticated/provider actions use tenant quotas, concurrency bounds and provider backoff. Before scaling API replicas or announcing a public high-volume launch, add an edge/distributed public-route limiter; do not pretend the in-memory limiter is global.

## 7. Kill switches and containment

Change server flags in the secret/config control plane, redeploy the matching API and worker, and record the change. Do not mutate queue/database rows manually.

- Stop sending/external mutation: `API_FEATURE_ACTION_EXECUTION_ENABLED=false`; for campaigns also `API_FEATURE_ENGAGE_CAMPAIGNS_ENABLED=false`; stop the worker if outcome contracts are in doubt.
- Stop all connector surfaces: `API_FEATURE_INTEGRATIONS_ENABLED=false`; disable the named Microsoft/Google/HubSpot/Salesforce flag; revoke provider credentials when compromised.
- Stop Prospect cost: `API_FEATURE_PROSPECT_EXTERNAL_PROVIDER_ENABLED=false`, then `API_FEATURE_CREDITS_ENABLED=false`; disable the provider key in its console.
- Stop billing/checkout: `API_FEATURE_BILLING_ENABLED=false`. This prevents new
  checkout, portal and subscription mutations without rewriting paid authority.
  Continue accepting verified mode-matched webhooks and reconcile all pending/unknown
  operations and invoices before rotating or revoking the Stripe key/webhook. If a
  secret is compromised, disable checkout first, rotate the affected credential in
  Stripe and the secret manager, then prove signature/read-only reconciliation before
  restoring mutations. Never discard a valid webhook because UI checkout is disabled.
- Stop customer-content AI: disable `API_FEATURE_OPENAI_PROVIDER_ENABLED` plus the affected content feature; do not substitute mock output in real-data mode.
- Stop capture/binary writes: disable recording, online-meeting, document, visual and Create flags as appropriate; preserve reconciliation metadata.
- Revoke public Deal Room: use the supported publication revocation; do not log the fragment token.

Unknown external/delivery outcomes are never blindly retried. Check the provider with its non-mutating lookup/reconciliation path, record only safe references, then use the supported reconcile operation.

## 8. DNS, TLS and callbacks

Canonical recommendation: `https://oryntela.com.au`; route `www.oryntela.com.au` to the canonical origin. Leave `oryntela.com` unchanged until the owner chooses redirect versus future global use. App Platform automatically redirects HTTP to HTTPS and provisions TLS after domain validation. The 24 October 2026 production TLS review confirmed valid web/API certificates, HTTP-to-HTTPS redirects and rejection of TLS 1.1, so the reviewed production specification sets both HSTS switches true. After deployment, verify `Strict-Transport-Security: max-age=31536000` on the web and API while rechecking CSP, CORS, allowed hosts, authentication and health. The code deliberately omits `includeSubDomains` and `preload`.

If the header rollout exposes an origin or callback defect, restore the two switches to false in a reviewed deployment and keep every affected origin on valid HTTPS while the one-year browser policy ages out. Removing the header does not immediately erase a policy already cached by a browser; therefore DNS, certificates and HTTPS redirects must remain operational throughout recovery.

Exact DNS record _names_ are apex `@`, `www` and `api`; their A/AAAA/CNAME _targets_ must be copied from the created App Platform domain instructions because no destination exists yet. Record old TTL/values, lower TTL if approved, add platform verification, validate TLS, then switch. Never invent an IP. Roll back using the captured records.

Exact production callback/endpoints:

- Microsoft: `https://oryntela.com.au/settings/integrations/microsoft/callback`
- Google: `https://oryntela.com.au/settings/integrations/google/callback`
- HubSpot: `https://oryntela.com.au/settings/integrations/hubspot/callback`
- Salesforce: `https://oryntela.com.au/settings/integrations/salesforce/callback`
- Stripe webhook: `https://api.oryntela.com.au/api/v1/billing/webhooks/stripe`
- Stripe success: `https://oryntela.com.au/billing/success`
- Stripe checkout cancel and customer-portal return: `https://oryntela.com.au/settings`
- public legal: `https://oryntela.com.au/privacy` and `/terms`

No localhost redirect may be registered in a production provider app. Use separate test/production apps, clients, secrets, buckets and databases.

## 9. Synthetic smoke matrix

Use a dedicated synthetic Clerk organisation/admin/member and clearly synthetic records. Never charge a card, send email, mutate a customer CRM or use customer/provider data.

| Area                                | Required assertion                                                                                                                                                               | Execution boundary                                              |
| ----------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------- |
| Public site                         | home/platform/pricing/integrations/security/contact/login, canonical, OG, sitemap, headers; approved legal pages only                                                            | after legal/DNS approval                                        |
| Auth                                | sign-up/invite policy, sign-in/out/session, protected routes, disabled membership and cross-tenant denial                                                                        | production Clerk owner setup required                           |
| Setup/Core                          | provision synthetic org; Selling Profile; Native CRM companies/contacts/opportunities/tasks; Pipeline, Forecast, Targets, Analytics, Manager, Business Case, Deal Room, Handover | execute before traffic with synthetic data                      |
| Trial                               | operator starts 14-day Complete trial; no card, charge or auto-conversion; inspect commercial state                                                                              | execute only after legal approval and production auth/database  |
| Prospect/Credits                    | UI truth says inactive; external call and production Credit reservation blocked                                                                                                  | no provider use                                                 |
| Engage                              | draft/review/suppression behaviour; delivery remains disabled unless synthetic mailbox separately approved                                                                       | no real email                                                   |
| Create                              | generate/approve/download synthetic PPTX through private object storage; verify checksum, one-time grant and restart portability                                                 | execute after bucket exists                                     |
| Billing                             | deterministic/Stripe test only outside production; signatures, replay and reconciliation tests                                                                                   | no real money; production remains off                           |
| Microsoft/Google/HubSpot/Salesforce | UI says activation pending; connection attempts fail closed while disabled                                                                                                       | run provider sandbox smoke only after owner credentials/consent |
| Recovery                            | backup, disposable restore, head/invariants/RLS/object reconciliation, target destruction                                                                                        | synthetic local now; named cloud required pre-customer          |

The disposable PostgreSQL 16 pilot on `22ccfb9` verified that the restricted worker
recovers an expired attempt and produces one final transcript and one owner-private
follow-up while keeping the original minute reservation. It confirmed that the
missing-grant audit blocks, that a withdrawn transcript is unavailable during
storage cleanup and that saved audio reports failure when transcription cannot
start. PostgreSQL refused a downgrade with a legacy in-progress recording and
allowed a drained downgrade and re-upgrade while retaining `PUBLIC` denial. Record
this evidence separately from any target smoke. For an approved synthetic recording smoke in
the target environment, verify one authorised upload, a stopped and finalised
recording, its final transcript, the private follow-up and fixture cleanup. Use
deterministic providers with outbound features disabled where the approved test
environment permits. Induce expired claims and storage failures only in the
disposable test environment.

## 10. Support and lifecycle operations

- Trial: first obtain the customer's organisation-admin acceptance through the authenticated UI; support cannot provide it. Then inspect commercial state and run `commercial-start-trial` with current lock version, bounded reason/operator and printed exact confirmation. It never creates a card or automatic conversion.
- Commercial change: use `commercial-assign-plan`/`commercial-change-state`; never edit tables. Live billing stays off until an adapter and reconciliation smoke pass.
- Manual paid Credits: follow `manual-paid-credit-grant-runbook.md`; cleared funds and a margin review are mandatory; the grant does not enable provider execution.
- Provider reconnect: disable the named flag if unsafe, inspect safe connection health, revoke/disconnect, rotate client secret/token as needed, reconnect through OAuth, then reconcile before writes.
- Export: approve request/authority, create with `revenueos-beta-maintenance export`, authorise one-time download and purge. Production generation streams through an ephemeral temporary file to a tenant-scoped private S3 object, verifies size/SHA-256, and serves it only through authenticated membership/expiry checks. Keep the flag off until target preflight proves write/read/delete and cross-tenant denial.
- Organisation deletion: optional export, disable members, stop queues, revoke connectors, run exact-confirmation deletion, verify database/object/grant/search/worker absence, then let backups age out. Feature remains off until the named-target proof passes.
- Billing: compare Oryntela subscription/invoice event state with Stripe IDs and verified events; reconcile through supported service paths. Live billing stays off until every GST, account, Price, webhook, portal, preflight and separately authorised smoke gate passes. Never paste card/customer/provider payloads into logs or tickets.

## 11. Rollback and release close

For `0079_recording_claim_expiry`, favour a compatible forward repair. Quiesce
capture and all recording workers before an approved schema downgrade. The
migration role must see zero `transcribing` recordings across tenants, including
expired and legacy claims without an expiry timestamp. The downgrade refuses
while any remain. It restores uploaded-only discovery and keeps the named worker
grant and `PUBLIC` denial. Verify the expected head and readiness of the exact
rollback image before resuming capture or worker claims.

Contain with the narrowest kill switch; pause worker if contract compatibility is uncertain. The authority audit is diagnostic only and never grants privileges. If the new audit itself must be rolled back in an emergency, the prior validated `cf9c1dd885f85c444714ebee4182aebb1b9d1fef` release remains application-compatible with forward schema `0078`, but that rollback removes automatic enforcement and must not substitute for repairing a known authority defect. Never use the pre-`0078` release `27132ca`. Redeploy the last validated web/API/worker SHA together only if it supports the current forward schema. Retain migrations `0062_live_stripe_billing` through `0078_private_note_draft_sources` during application rollback so paid-through, acceptance, membership-authority, published-campaign immutability, conversation ownership, automatic-draft origin evidence and private-note provenance remain authoritative. The billing downgrade refuses to run while live authority exists; the progressive transcript downgrade refuses while provisional progressive data exists; the automatic-draft-origin downgrade refuses while tagged AI jobs exist; and the private-note-source downgrade refuses while pinned note snapshots exist. Do not delete or relabel billing, Terms, membership-authority, automatic job origins or transcript evidence to force a downgrade. Complete any required owner export and use the approved erasure path before a separately approved structural downgrade of private-note provenance. Migration `0076_briefing_source_observation` has a structurally reversible downgrade for migration testing, but that downgrade drops the scheduler freshness cursor and is operator-prohibited during an application rollback. Migration `0077_spin_methodology` is structurally reversible, but its downgrade replaces any SPIN selection with notes-only because the older schema cannot represent SPIN; it is likewise operator-prohibited during an application rollback. Keep the forward schema in place. Confirm liveness/readiness, worker probe, synthetic tenant, queue states and error rate. Restore the database only when a forward fix/application rollback cannot recover and the recovery owner approves the RPO impact. Restore objects and database to the same recovery point.

After a successful launch window, record SHA, migration head, health/smoke results, any provider actions, spend, incidents and deviations. Public announcement and customer onboarding are separate owner gates and are not part of WO-054.
