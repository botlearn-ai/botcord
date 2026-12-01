# US Test parameter binding

The US Kubernetes Test environment deliberately reuses existing Supabase Preview
project `fzchrymqyrzolvkfwgds`, as approved by the owner. It shares that project's
Auth, database and private `botcord_upload` bucket with personal development.
US Test has separate application signing/ingress secrets, Redis and gateway PVCs.
No new Supabase project, password reset, schema change, data copy or HK deployment
is performed by this workflow.

`sync-us-test-parameters.yml` is manual, main-only and bound to GitHub Environment
`USTest`, whose deployment branch policy must permit only `main`. The OIDC role
`botcord-test-us-params` can access exactly six `/botcord/test/...` SSM parameters
in AWS account `928112001319`, region `us-east-1`; it has no cluster, database,
production SSM or Supabase management permission. Its reviewed template is in
DevOps `cloud/botcord-frontend/test-us/parameter-sync-identity.yaml`.

US Test Hub uses `aibrary-test` DB 8 over TLS, with username `botcord-test`.
The environment owner provisions `BOTCORD_REDIS_URL` in the existing SSM
`/botcord/test/botcord-backend/secrets` document. Parameter sync reads and preserves
that value in memory and validates the exact primary host, port 6379, DB 8,
username, password presence and TLS scheme. The binding must exist before sync;
legacy in-cluster Redis and production hosts are rejected. Credential rotation
uses this SSM source. The reviewed DevOps Deployment owns the environment-specific
`OWNER_CHAT_FANOUT_CHANNEL` value because logical Redis DBs share Pub/Sub channels.

Other inputs remain in GitHub's existing secret stores:

- Repository `PREVIEW_DATABASE_URL` remains unchanged and is consumed directly.
- USTest `BOTCORD_US_TEST_RUNTIME_JSON` contains the existing Test project's
  `SUPABASE_SERVICE_ROLE_KEY`, plus US-only `JWT_SECRET`, `INTERNAL_API_SECRET`,
  `CLOUD_GATEWAY_INGRESS_SECRET`, and `BOTCORD_HUB_CONTROL_PRIVATE_KEY` (a persistent
  base64 Ed25519 seed of exactly 32 bytes). It must contain exactly these fields.
- Public USTest variables match the image release workflow: `BOTCORD_APP_URL`,
  `BOTCORD_HUB_BASE_URL`, `BOTCORD_SUPABASE_URL`, `BOTCORD_SUPABASE_ANON_KEY`,
  `BOTCORD_BETA_GATE_ENABLED=false`, `BOTCORD_SHOW_MESSAGE_STATUS=false`.
  App/Hub URLs must match one registered pair in role order. The existing pair is
  `https://d10dq5ql2cnile.cloudfront.net` and `https://dyj0lk6smgyt2.cloudfront.net`.
  The shared CloudFront pair is `https://www.test.botcord.chat` and
  `https://api.test.botcord.chat`. Mixed pairs, production hosts, credentials,
  explicit ports and additional URL components are rejected.

The script validates the database host or pooler project identity, both legacy
Supabase key roles/ref, AWS account/region and all six existing targets before
writing. Different existing content is rejected, equal content is idempotent,
and new SecureStrings use `Overwrite=False`. The explicit one-time workflow
input `add_missing_control_key=true` may add only the missing Hub control seed to
the existing US Test backend secrets document, while every existing field must
remain exactly equal. It refuses rotation or any other difference. Successful writes are decrypted
and compared in memory. No credential values enter arguments, files or logs.

After the shared CloudFront aliases, DNS, browser CORS and Test Supabase callbacks
are prepared, set the two USTest public variables to the shared pair and dispatch
`sync-us-test-parameters.yml` with `migrate_preview_endpoints=true`. This explicit
operation permits only the two frontend URL fields and two backend URL fields to
move from the exact registered legacy URLs to the shared URLs. Every other field
and all six documents are checked before the first write. Rerunning after an
interrupted write completes the same transition. The flag does not permit a
reverse transition or another configuration change.

Parameter sync does not rebuild the compiled frontend or refresh existing Pod
environment variables. Publish the frontend through `deploy-ouraca.yml` with
`environment=test`, `component=frontend` and an exact previously CI-verified
source SHA, then promote its digest through DevOps review and signed Flux.
Refresh the backend through the reviewed DevOps configuration rollout after
External Secrets has observed the new config. Keep the legacy previews available
until both new hosts pass login, Hub API and WebSocket verification.

Schema auto-create, cloud-agent execution and background tasks are initially
disabled in US Test to avoid incidental work against the shared Preview data.
Changing those flags requires reviewing both the application and DevOps runtime
configuration. Existing Auth allowed-redirect settings may need the new preview
URLs added while retaining all existing development URLs; this workflow does
not modify Supabase Auth settings.

Run the manual workflow only after this file is merged and the Test-only IAM role
is deployed. Verify success before enabling US workloads. This imports parameters;
it does not deploy Pods or prove end-user login/Storage/WebSocket behavior.

```sh
python3 -m unittest infra/tests/test_us_test_parameters.py -v
actionlint .github/workflows/sync-us-test-parameters.yml
```
