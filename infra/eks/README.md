# BotCord EKS delivery

BotCord migration is explicitly staged by repository variables. Set
`BOTCORD_PRODUCTION_CLUSTER=us-ouraca` only after the reviewed DevOps overlays,
Flux declarations, secrets, storage and production cutover are ready. Set
`BOTCORD_TEST_CLUSTER=us-ouraca` independently after the isolated US Test
resources and `USTest` environment are ready. Until enabled, existing legacy
entry points retain their current behavior, including the frontend entry
explicitly retired by #1142. This change does not restore the retired DevOps
host sync workflow or frontend host deployment. Never enable production midway through an
active Release. Freeze releases during the cutover.

## Production Release

Run **Release** from `main`, selecting the existing source and `targets`.
Preparation freezes the exact source/version and requires successful source CI.
On us-ouraca, the common preflight skips the legacy frontend review/sync gate;
optional SQL migrations run in `Production` before any component candidate is
published. Backend additionally requires the independent
`backend-readonly-preflight` job even when `run_migrations=false`: the trusted
fixed gate reads the frozen source's expected capture definition, checks the
018 migration ledger and validates capture/RLS with explicitly read-only
PostgreSQL sessions. Missing 018, stale capture or a newer schema blocks the
candidate before any marker exists and directs the operator to the controlled
maintenance executor. The GitOps path never stops writers, applies 018 or
repairs capture. Prod uses `Production` / `PRODUCTION_DATABASE_URL`; Test uses
`USTest` / the existing repository `PREVIEW_DATABASE_URL`, with explicit secret
mapping and no cross-environment fallback. `BOTCORD_DATABASE_SCHEMA` defaults
to `public` and must match runtime configuration.

Then each selected component builds an ARM64, source/run-labelled
immutable artifact. Hotfix builds use the same normal candidate path.

Each component publishes `ouraca-release-<source SHA>-<run ID>` only after its
migration gate succeeds. DevOps **BotCord us-ouraca release PR**
(`botcord-ouraca-release-pr.yml`) opens a separate,
image-only PR against `eks/us-ouraca/apps/botcord/prod/kustomization.yaml`.
Review/merge every selected component PR. The application neither merges PRs
nor mutates Kubernetes workloads. Component PRs are independent; this is not an
atomic multi-component rollout.

After review, signed OCI publication and Flux reconciliation, each component
checks the live `ouraca-gitops` cosign source, Git revision, matching Flux source
revision, Flux ownership, updated/ready replica counts and every actual Pod
`imageID` in `botcord-prod`. Only then may Release advance `release/latest` and
publish the GitHub Release. ALB, CloudFront and real authenticated business
acceptance remain separate required deployment checks.

## Manual recovery and rollback

**Deploy BotCord us-ouraca** is the independent manual entry for one component.
Run its workflow from `main` and provide an exact, CI-verified source SHA.
`run_migrations` optionally executes SQL in `Production` before candidate
publication; it defaults to false. The frontend build remains in
`FrontendProduction`; backend/gateway use `Production`.

Rollback and redeploy reuse a historical immutable artifact and never rebuild.
Each component resolves a unique digest carrying its original
`prod-<source SHA>-<build run>-<attempt>` tag. If ambiguous, the manual entry
accepts an explicit immutable `image`; Release's frontend override remains
`frontend_image`. Historical artifacts require the exact source revision,
Linux ARM64 platform and original prod provenance. Older unlabelled images are
not eligible for automatic rollback. Rollback markers use
`ouraca-rollback-<source SHA>-<request run>` and require a fresh digest review.
Database/volume state rollback must follow the migration runbook; an image
rollback does not restore data.

Reruns reuse an existing request marker and verify its source/digest instead of
overwriting it. Review/Flux waits time out after two hours and fail closed.
No /www/devops checkout, cross-repository PAT, kubectl apply or rollout restart
is involved in us-ouraca delivery.

## US Test and configuration

After a successful push CI for an exact `main` commit, **Deploy verified main to
us-ouraca Test** builds all three components and publishes isolated
`ouraca-test-release-<source SHA>-<run ID>` markers. DevOps review updates only
`apps/botcord/test/kustomization.yaml`; runtime checks target `botcord-test`.
This is a separate workflow to avoid waiting on its own running CI. Enabling
US Test disables the automatic Hong Kong Dokploy deployment from CI; the
Dokploy workflow remains manually available for personal development.

`FrontendProduction` retains existing public `BOTCORD_PROD_*` build variables.
`USTest` requires independent `BOTCORD_APP_URL`, `BOTCORD_HUB_BASE_URL`,
`BOTCORD_SUPABASE_URL`, `BOTCORD_SUPABASE_ANON_KEY`. Optional
`BOTCORD_BETA_GATE_ENABLED`, `BOTCORD_GA_ID`, `BOTCORD_SHOW_MESSAGE_STATUS`
default to the Dockerfile behavior (false, empty, true). Both flags, if supplied,
must be literal `true`/`false`. Test never falls back to production variables.
Public browser configuration must match the reviewed runtime configuration;
runtime env cannot repair a built frontend bundle.

The build/verification job requires the shared US `AmazonEC2DevOpsRole` identity
and checks the STS assumed-role ARN before publication. That role requires read-only EKS access to `ouraca-gitops` OCIRepository,
`botcord-prod` / `botcord-test` Flux Kustomizations, Deployments and Pods, plus
ECR build/push/read permissions in the fixed US account. Runtime secrets remain
in environment SSM/External Secrets and are not read by these verification
steps. No extra cross-repository credential is required.

## Disposable business acceptance

`backend/scripts/us_ouraca_acceptance.py` takes private JSON on stdin only and
runs with the existing backend environment plus installed frontend dependencies.
Required keys: `environment` (`test` or `prod`), `supabase_url`, `anon`, `service`,
`database_url`, `web`, `hub`, `frontend_root`, and
`execute_disposable_fixture=true`. Targets are fixed to the registered US
Supabase project and public URLs. Production additionally requires
`production_traffic_restored=true`; set this only after the cutover owner has
explicitly restored BotCord production traffic. Do not pass private input as
command arguments, persist it, or print it.

The fixture creates a confirmed temporary Auth identity without sending email,
checks password login and SSR cookies through the real frontend BFF, and
connects one local in-memory daemon through the ordinary install-ticket API.
It provisions two temporary agents without executing any runtime or supplier
call, joins only these agents to a private invite-only room, then checks a
signed Hub message, authenticated WebSocket inbox notification and inbox read.
Finally it deletes only rows proved to belong to this invocation and verifies
Auth absence. Room cleanup requires the exact captured creation response ID,
owner, invocation marker, private/invite-only properties and exact member set;
unrecorded rooms are preserved by failing closed. Personal space cleanup accepts
only the temporary identity’s single owner role, rejecting any extra binding.
Cleanup rejects external participants, unexpected owned agents or
financial balances; unknown foreign-key dependencies roll the transaction back
and leave the exact fixture marker/Auth ID for controlled recovery. It never
uses an existing user's agent, daemon, room or gateway connection.

Independently verify the existing gateway connection/credential pairing and
permissions from the storage cutover owner's private baseline; report counts
and comparison booleans only. Check formal-domain static assets and CloudFront
cache policy/response headers separately. Password/session/BFF checks do not
prove a third-party Google or email PKCE callback.
