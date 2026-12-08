# BotCord EKS delivery

Production uses only the reviewed us-ouraca delivery path.
`BOTCORD_PRODUCTION_CLUSTER` must equal `us-ouraca`; a missing or different
value fails before Release migrations or candidate publication. The backend
and gateway reusable workflows permanently remove old host builds and direct
rollouts, including the old us-aibrary apply/restart path. Their callable
inputs remain available to Release and delegate only to `deploy-ouraca.yml`.
`BOTCORD_TEST_CLUSTER=us-ouraca` remains independent; manual Hong Kong Dokploy
development is unchanged. Never change production phase during an active Release.

## Production Release

Run **Release** from `main`, selecting the existing source and `targets`.
Preparation freezes the exact source/version and requires successful source CI.
The common preflight requires the production phase;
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

The image build job uses the existing ephemeral ARM64 CodeBuild GitHub
Actions runner `botlearn-runner-cb-hk` in Hong Kong. Its organization webhook
must allow BotCord workflow jobs. The label includes run ID, attempt,
environment and component, so concurrent components do not compete for a
persistent deployment host.

The job assumes `botcord-github-ouraca-release` using GitHub OIDC and checks its
STS ARN before publication. The role must allow a 10800-second session and
trust only the approved BotCord `Production`, `FrontendProduction`, and
`USTest` environments. Its permissions cover the three fixed US BotCord ECR
repositories and invocation of `botcord-ouraca-release-observer` in `us-east-1`.
The runner has no direct EKS access or runtime Secret permissions.

After the candidate is frozen, a separate GitHub hosted verification job in the
same reusable workflow and environment assumes its own OIDC session. Only the
immutable candidate digest crosses the job boundary, and the fixed registry
and component repository are reconstructed by reviewed control code. The
hosted job waits up to two hours for review/Flux and checks the observer. It
never rebuilds an image or receives the build job credentials. The shared HK
builder is released before the human review wait begins.

The observer is a dedicated read-only Lambda inside the Ouraca VPC. It accepts
only registered environment/component pairs and returns the fixed
`source`, `flux`, `deployment`, and `pods` observations with unrelated fields
removed. The application still verifies the signed OCI source, exact Flux
revision, ownership, replica counts, immutable deployment image and actual Pod
imageIDs before completing a release. The Deployment owner must be in
`flux-system` and match either `botcord-<environment>` or the requested
`botcord-<component>-<environment>`. Function errors and malformed responses
fail closed. No kubeconfig, SSH hop or EKS public CIDR change is required.
No extra cross-repository credential is required.

SQL migration jobs and the backend read-only schema gate use `ubuntu-latest`.
Existing `Production` approvals and the explicit production migration opt-in
remain required. Infrastructure contracts have an opt-in
`verify_hosted_database` dispatch input for the USTest read-only gate; run it
from approved `main` after review, without changing environment protection.
It neither executes migrations nor repairs capture data.

Manual Ouraca releases use the thin `release-ouraca.yml` dispatch wrapper;
`deploy-ouraca.yml` is reusable only, so OIDC always receives the trusted
`job_workflow_ref` claim. All component, environment, source, migration,
rollback/redeploy and exact-image inputs remain available through the wrapper.

After merging the runner migration, verify without publishing a candidate:
read the backend image from the reviewed current Test GitOps manifest, then
run `infra-check.yml` on `main` with `verify_ouraca_runner=true` and
`expected_test_image` set to that full immutable image. This invokes the same
HK release job and backend read-only database gate. It verifies AWS identity,
ARM64 Docker and ECR login on HK, then checks signed Flux/Pod state on the hosted
verification job against the supplied reviewed image; `verify_only` skips candidate build, tag publication and artifact upload.
It is restricted to Test, normal mode and `run_migrations=false`. Never obtain
the expected digest from the workload being verified.

The separate manually invoked Dokploy personal-development path uses
`ubuntu-24.04-arm` with the `DokployTest` environment and the independent
ECR-only OIDC role `botcord-github-dokploy-test`. It retains the existing
same-repository PR source selection, exact image digests and Dokploy API
deployment. It has no EKS permissions or access to the retired EC2 runner.
The DokployTest environment must permit only reviewed `main` workflow control;
the application source may still be the explicitly selected same-repository PR.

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

美国 ECR 仓库为 `botcord/botcord-{backend,frontend,gateway-ingress}`。
生产与 Test 沿用独立标签和摘要发布，GitHub 源仓库仍为 `botlearn-ai/botcord`。
