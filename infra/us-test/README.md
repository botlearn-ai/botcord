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

Inputs remain in GitHub's existing secret stores:

- Repository `PREVIEW_DATABASE_URL` remains unchanged and is consumed directly.
- USTest `BOTCORD_US_TEST_RUNTIME_JSON` contains the existing Test project's
  `SUPABASE_SERVICE_ROLE_KEY`, plus US-only `JWT_SECRET`, `INTERNAL_API_SECRET`,
  `CLOUD_GATEWAY_INGRESS_SECRET`, and `BOTCORD_HUB_CONTROL_PRIVATE_KEY` (a persistent
  base64 Ed25519 seed of exactly 32 bytes). It must contain exactly these fields.
- Public USTest variables match the image release workflow: `BOTCORD_APP_URL`,
  `BOTCORD_HUB_BASE_URL`, `BOTCORD_SUPABASE_URL`, `BOTCORD_SUPABASE_ANON_KEY`,
  `BOTCORD_BETA_GATE_ENABLED=false`, `BOTCORD_SHOW_MESSAGE_STATUS=false`.
  App/Hub URLs must be the dedicated CloudFront HTTPS preview domains.

The script validates the database host or pooler project identity, both legacy
Supabase key roles/ref, AWS account/region and all six existing targets before
writing. Different existing content is rejected, equal content is idempotent,
and new SecureStrings use `Overwrite=False`. The explicit one-time workflow
input `add_missing_control_key=true` may add only the missing Hub control seed to
the existing US Test backend secrets document, while every existing field must
remain exactly equal. It refuses rotation or any other difference. Successful writes are decrypted
and compared in memory. No credential values enter arguments, files or logs.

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
