import json
import os
import pathlib
import subprocess
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"


def workflow(name: str) -> str:
    return (WORKFLOWS / name).read_text()


class TestDokployWorkflowContracts(unittest.TestCase):
    def test_all_workflows_retire_the_persistent_ec2_runner(self):
        for path in WORKFLOWS.glob('*.yml'):
            content = path.read_text()
            for label in ('self-hosted', 'deploy-host', 'botlearn-runner-us'):
                self.assertNotIn(label, content, str(path))

    def test_database_jobs_remain_approved_and_do_not_gain_cloud_permissions(self):
        for name in ('db-migrate.yml', 'release.yml', 'deploy-ouraca.yml'):
            content = workflow(name)
            self.assertIn('environment: Production', content)
            self.assertIn('secrets.PRODUCTION_DATABASE_URL', content)
            self.assertIn('runs-on: ubuntu-latest', content)
        for name in ('release.yml', 'deploy-ouraca.yml'):
            content = workflow(name)
            global_permissions = content.split('permissions:\n', 1)[1].split('\nconcurrency:', 1)[0]
            self.assertNotIn('id-token: write', global_permissions)
        migration = workflow('db-migrate.yml')
        self.assertNotIn('id-token: write', migration)
        self.assertIn('"${{ inputs.confirm_prod }}" != "yes"', migration)
        self.assertIn("needs.prod-gate.result == 'success'", migration)
        content = workflow('deploy-ouraca.yml')
        gate = content.split('  backend-readonly-preflight:\n')[1].split('  release:\n')[0]
        self.assertIn('runs-on: ubuntu-latest', gate)
        self.assertNotIn('configure-aws-credentials', gate)
        self.assertIn('readonly-preflight', gate)

    def test_release_cloud_identity_is_ephemeral_and_dokploy_has_separate_scope(self):
        ouraca = workflow('deploy-ouraca.yml').split('  release:\n')[1]
        self.assertIn('codebuild-botlearn-runner-cb-hk-${{ github.run_id }}-${{ github.run_attempt }}', ouraca)
        self.assertIn('botcord-ouraca-${{ inputs.environment }}-${{ inputs.component }}', ouraca)
        self.assertIn('id-token: write', ouraca)
        self.assertNotIn('KUBECONFIG', ouraca)
        self.assertNotIn('update-kubeconfig', ouraca)
        self.assertNotIn('setup-kubectl', ouraca)
        self.assertIn('aws-actions/configure-aws-credentials@v5', ouraca)
        self.assertIn('role/botcord-github-ouraca-release', ouraca)
        self.assertIn("allowed-account-ids: '928112001319'", ouraca)
        dokploy = workflow('deploy-dokploy-test.yml')
        self.assertIn('runs-on: ubuntu-24.04-arm', dokploy)
        self.assertIn('environment: DokployTest', dokploy)
        self.assertIn('role/botcord-github-dokploy-test', dokploy)
        self.assertNotIn('botcord-github-ouraca-release', dokploy)
        self.assertNotIn('kubectl', dokploy)
        for name in ('release.yml', 'test-ouraca.yml', 'deploy-backend.yml',
                     'deploy-frontend.yml', 'deploy-gateway-ingress.yml',
                     'ci.yml', 'deploy-pr-backend-preview.yml'):
            self.assertIn('id-token: write', workflow(name), name)

    def test_hosted_database_verification_is_opt_in_and_readonly(self):
        content = workflow('infra-check.yml')
        job = content.split('  hosted-test-database:\n')[1]
        self.assertIn("github.event_name == 'workflow_dispatch' && inputs.verify_hosted_database", job)
        self.assertIn('environment: USTest', job)
        self.assertIn('runs-on: ubuntu-latest', job)
        self.assertIn('readonly-preflight', job)
        self.assertNotIn('run_sql_migrations', job)
        self.assertNotIn('PRODUCTION_DATABASE_URL', job)
        self.assertNotIn('configure-aws-credentials', job)

    def test_vercel_configuration_remains_and_legacy_production_entry_is_retired(self):
        config = json.loads((ROOT / "frontend" / "vercel.json").read_text())
        self.assertEqual(config["framework"], "nextjs")
        self.assertEqual(config["installCommand"], "pnpm install --ignore-workspace")
        self.assertEqual(config["git"], {"deploymentEnabled": False})
        self.assertNotIn("ignoreCommand", config)

        production_workflow = workflow("deploy-frontend.yml")
        self.assertNotIn("vercel build --prod", production_workflow)
        self.assertNotIn("vercel deploy --prebuilt --prod", production_workflow)
        self.assertIn("Reject retired production entry", production_workflow)
        self.assertNotIn("infra/eks/deploy_frontend.py", production_workflow)
        self.assertNotIn("self-hosted", production_workflow)
        self.assertIn("exit 1", production_workflow)

    def test_pull_requests_validate_but_only_main_push_deploys(self):
        content = workflow("ci.yml")

        self.assertIn("pull_request:\n    types: [opened, synchronize, reopened]", content)
        self.assertIn("pull-requests: read", content)
        self.assertIn("github.event_name == 'push'", content)
        self.assertIn("github.ref == 'refs/heads/main'", content)
        self.assertIn("uses: ./.github/workflows/deploy-dokploy-test.yml", content)
        self.assertIn("NODE_OPTIONS: --no-experimental-webstorage", content)
        self.assertEqual(
            content.count("dest: ${{ runner.temp }}/setup-pnpm-${{ github.job }}"),
            3,
        )
        self.assertNotIn("cache: 'pnpm'", content)
        self.assertNotIn("cache-dependency-path:", content)
        self.assertIn("python3 -m unittest discover -s infra/tests -v", content)
        self.assertIn("needs.infra-ci.result == 'success'", content)
        self.assertIn("if: always() && needs.changes.result == 'success'", content)
        self.assertIn('>> "$GITHUB_PATH"', content)
        self.assertNotIn("uses: ./.github/workflows/deploy-backend.yml", content)
        self.assertNotIn("uses: ./.github/workflows/deploy-frontend.yml", content)
        self.assertNotIn("uses: ./.github/workflows/deploy-gateway-ingress.yml", content)

    def test_test_deploy_is_commit_addressed_arm64_and_fail_closed(self):
        content = workflow("deploy-dokploy-test.yml")

        for required in (
            "workflow_call:",
            "workflow_dispatch:",
            "group: botcord-dokploy-test",
            "contents: write",
            "test -n \"$REQUESTED_REF\"",
            "[[ \"$SOURCE_SHA\" =~ ^[0-9a-f]{40}$ ]]",
            "test-$SOURCE_SHA-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}",
            "platforms: linux/arm64",
            "file: backend/Dockerfile",
            "file: frontend/Dockerfile",
            "file: packages/gateway-ingress/Dockerfile",
            "BOTCORD_TEST_SUPABASE_URL",
            "BOTCORD_TEST_SUPABASE_ANON_KEY",
            "@dokploy/cli@0.30.6",
            "python3 .deployment-control/infra/dokploy/deploy.py",
            '--sha "$SOURCE_SHA"',
            '--backend-image "$BACKEND_IMAGE"',
            '--frontend-image "$FRONTEND_IMAGE"',
            '--gateway-image "$GATEWAY_IMAGE"',
        ):
            self.assertIn(required, content)

        self.assertEqual(content.count("platforms: linux/arm64"), 3)
        self.assertIn("ref: ${{ github.workflow_sha }}", content)
        self.assertIn("path: .deployment-control", content)
        self.assertIn("sparse-checkout: infra/dokploy/deploy.py", content)
        self.assertIn("sparse-checkout-cone-mode: false", content)
        control_checkout = content[
            content.index("Checkout trusted deployment control") :
            content.index("Set up Node.js")
        ]
        self.assertIn("persist-credentials: false", control_checkout)
        self.assertNotIn("ref: ${{ inputs.ref", control_checkout)
        self.assertNotIn("python3 infra/dokploy/deploy.py", content)
        self.assertIn("botcord-backend@$BACKEND_DIGEST", content)
        self.assertIn("botcord-frontend@$FRONTEND_DIGEST", content)
        self.assertIn("botcord-gateway-ingress@$GATEWAY_DIGEST", content)
        self.assertNotIn("secrets.PREVIEW_DATABASE_URL", content)

    def test_manual_pr_deploy_targets_the_complete_dokploy_environment(self):
        content = workflow("deploy-pr-backend-preview.yml")

        self.assertIn("Deploy Complete Dokploy Test Environment", content)
        self.assertIn("pr.head.repo.full_name !== repoFullName", content)
        self.assertIn("ref: ${{ needs.prepare.outputs.head_sha }}", content)
        self.assertIn("uses: ./.github/workflows/deploy-dokploy-test.yml", content)
        self.assertIn("https://www.test.botcord.chat", content)
        self.assertIn("https://api.test.botcord.chat", content)
        self.assertIn("HEAD_REF: ${{ steps.pr.outputs.head_ref }}", content)
        self.assertIn("echo \"| Branch | \\`$HEAD_REF\\` |\"", content)
        self.assertNotIn(
            'echo "| Branch | \\`${{ steps.pr.outputs.head_ref }}\\` |"',
            content,
        )
        self.assertNotIn('echo "| Notes | ${{ inputs.notes', content)
        self.assertIn("permissions:\n  contents: read\n  pull-requests: read", content)
        self.assertIn(
            "backend-tests:\n    name: Backend Tests",
            content,
        )
        backend_tests = content[
            content.index("  backend-tests:") : content.index("  deploy-test:")
        ]
        self.assertIn("persist-credentials: false", backend_tests)
        self.assertIn("ref: ${{ needs.prepare.outputs.head_sha }}", backend_tests)
        self.assertNotIn("contents: write", backend_tests)

        deploy_test = content[
            content.index("  deploy-test:") : content.index("  pr-comment:")
        ]
        self.assertIn("contents: write", deploy_test)

        pr_comment = content[
            content.index("  pr-comment:") : content.index("  notify:")
        ]
        self.assertIn("pull-requests: write", pr_comment)

        notify = content[content.index("  notify:") :]
        self.assertIn("contents: read", notify)
        self.assertIn("persist-credentials: false", notify)
        self.assertIn("ref: ${{ github.workflow_sha }}", notify)
        self.assertNotIn("ref: ${{ needs.prepare.outputs.head_sha }}", notify)
        self.assertNotIn("contents: write", notify)
        self.assertNotIn("run_migrations", content)
        self.assertNotIn("PREVIEW_DATABASE_URL", content)
        self.assertNotIn("api.preview.botcord.chat", content)

    def test_legacy_reusable_workflows_are_production_only(self):
        for name in (
            "deploy-backend.yml",
            "deploy-gateway-ingress.yml",
        ):
            content = workflow(name)
            self.assertIn("only prod is supported", content)
            self.assertIn('test "$TARGET_ENV" = prod', content)
            self.assertIn('test "$PRODUCTION_CLUSTER" = us-ouraca', content)
            self.assertIn('needs: validate-production', content)
            self.assertNotIn('self-hosted', content)
            self.assertNotIn('kubectl ', content)

        self.assertNotIn("restart-preview:", workflow("deploy-gateway-ingress.yml"))
        frontend = workflow("deploy-frontend.yml")
        self.assertIn("Reject retired production entry", frontend)
        self.assertIn("exit 1", frontend)
        self.assertNotIn("self-hosted", frontend)
        self.assertNotIn("aws ", frontend)
        self.assertNotIn("uses: actions/checkout", frontend)

        release = workflow("release.yml")
        self.assertIn("uses: ./.github/workflows/deploy-backend.yml", release)
        self.assertIn("uses: ./.github/workflows/deploy-frontend.yml", release)
        self.assertIn("uses: ./.github/workflows/deploy-gateway-ingress.yml", release)
        self.assertGreaterEqual(release.count("env_name: prod"), 3)


if __name__ == "__main__":
    unittest.main()
