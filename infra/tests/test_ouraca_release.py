import argparse
import copy
import os
import tempfile
import shutil
import subprocess
import textwrap
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('ouraca_release', ROOT / 'infra/eks/ouraca_release.py')
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)
SHA = 'a' * 40
IMAGE = release.REGISTRY + '/botcord/botcord-backend@sha256:' + 'b' * 64


class RuntimeTests(unittest.TestCase):
    def state(self, image=IMAGE):
        deployment = {
            'metadata': {'generation': 2},
            'spec': {'replicas': 1, 'template': {'spec': {'containers': [{'name': 'hub', 'image': image}]}}},
            'status': {'observedGeneration': 2, 'replicas': 1, 'updatedReplicas': 1, 'readyReplicas': 1, 'availableReplicas': 1},
        }
        pods = {'items': [{'metadata': {}, 'spec': {'containers': [{'name': 'hub', 'image': image}]},
                           'status': {'containerStatuses': [{'name': 'hub', 'ready': True, 'imageID': image}]}}]}
        return deployment, pods

    def test_ready_counts_and_runtime_digest_are_required(self):
        deployment, pods = self.state()
        self.assertTrue(release.verify_runtime(deployment, pods, IMAGE))
        for field in ('replicas', 'updatedReplicas', 'readyReplicas', 'availableReplicas'):
            changed = copy.deepcopy(deployment)
            changed['status'][field] = 0
            self.assertFalse(release.verify_runtime(changed, pods, IMAGE))
        pods['items'][0]['status']['containerStatuses'][0]['imageID'] = 'sha256:' + 'c' * 64
        self.assertFalse(release.verify_runtime(deployment, pods, IMAGE))

    def test_mixed_old_pods_and_mutable_images_are_rejected(self):
        deployment, pods = self.state()
        pods['items'].append(copy.deepcopy(pods['items'][0]))
        self.assertFalse(release.verify_runtime(deployment, pods, IMAGE))
        deployment, pods = self.state()
        pods['items'][0]['spec']['containers'][0]['image'] = IMAGE.split('@')[0] + ':prod'
        self.assertFalse(release.verify_runtime(deployment, pods, IMAGE))

    def test_candidate_marker_is_separate_from_legacy_and_test(self):
        self.assertEqual(release.marker('prod', 'normal', SHA, '42'), f'ouraca-release-{SHA}-42')
        self.assertEqual(release.marker('test', 'normal', SHA, '42'), f'ouraca-test-release-{SHA}-42')
        self.assertEqual(release.marker('prod', 'rollback', SHA, '99'), f'ouraca-rollback-{SHA}-99')

    def test_candidate_validation_checks_platform_source_and_run(self):
        inspected = {'Os': 'linux', 'Architecture': 'arm64', 'RepoDigests': [IMAGE], 'Config': {'Labels': {
            'org.opencontainers.image.revision': SHA,
            'org.opencontainers.image.source': 'https://github.com/botlearn-ai/botcord',
            'com.botcord.release.run-id': '42',
        }}}
        def command(*args):
            return json.dumps([inspected]) if args[:3] == ('docker', 'image', 'inspect') else ''
        with patch.object(release, 'run', side_effect=command):
            release.validate_image('backend', IMAGE, SHA, '42')
            with self.assertRaisesRegex(ValueError, 'trusted application'):
                release.validate_image('backend', IMAGE, SHA, '43')
            inspected['Architecture'] = 'amd64'
            with self.assertRaisesRegex(ValueError, 'ARM64'):
                release.validate_image('backend', IMAGE, SHA, '42')
            with self.assertRaisesRegex(ValueError, 'fixed US registry'):
                release.validate_image('frontend', IMAGE, SHA, '42')


class ObserverTests(unittest.TestCase):
    def observed(self, owner='botcord-test', image=IMAGE):
        deployment, pods = RuntimeTests.state(self, image)
        deployment['metadata']['labels'] = {
            'kustomize.toolkit.fluxcd.io/name': owner,
            'kustomize.toolkit.fluxcd.io/namespace': 'flux-system',
        }
        revision = 'sha256:' + 'c' * 64
        return {
            'source': {
                'metadata': {'generation': 3},
                'spec': {'verify': {'provider': 'cosign'}},
                'status': {'observedGeneration': 3, 'conditions': [{'type': 'Ready', 'status': 'True'}],
                           'artifact': {'revision': revision, 'metadata': {'org.opencontainers.image.revision': 'main@sha1:' + SHA}}},
            },
            'flux': {'metadata': {'generation': 4}, 'status': {
                'observedGeneration': 4, 'conditions': [{'type': 'Ready', 'status': 'True'}],
                'lastAppliedRevision': revision,
            }},
            'deployment': deployment,
            'pods': pods,
        }

    def test_observer_invokes_only_fixed_function_and_registered_target(self):
        expected = self.observed()
        def invoke(*args):
            self.assertEqual(args[:3], ('aws', 'lambda', 'invoke'))
            self.assertEqual(args[args.index('--function-name') + 1], 'botcord-ouraca-release-observer')
            self.assertEqual(args[args.index('--region') + 1], 'us-east-1')
            self.assertEqual(json.loads(args[args.index('--payload') + 1]), {'environment': 'test', 'component': 'backend'})
            Path(args[-3]).write_text(json.dumps(expected))
            return json.dumps({'StatusCode': 200})
        with patch.object(release, 'run', side_effect=invoke):
            self.assertEqual(release.observe_runtime('test', 'backend'), expected)
        with patch.object(release, 'run') as command:
            for environment, component in [('other', 'backend'), ('test', 'arbitrary')]:
                with self.assertRaisesRegex(ValueError, 'unregistered'):
                    release.observe_runtime(environment, component)
            command.assert_not_called()

    def test_observer_function_errors_and_malformed_payloads_fail_closed(self):
        for metadata, payload in [
            ({'StatusCode': 200, 'FunctionError': 'Unhandled'}, self.observed()),
            ({'StatusCode': 202}, self.observed()),
            ({'StatusCode': 200}, {'errorMessage': 'private diagnostic'}),
            ({'StatusCode': 200}, dict(self.observed(), pods=[])),
            ({'StatusCode': 200}, dict(self.observed(), secrets={})),
        ]:
            def invoke(*args):
                Path(args[-3]).write_text(json.dumps(payload))
                return json.dumps(metadata)
            with self.subTest(metadata=metadata), patch.object(release, 'run', side_effect=invoke):
                with self.assertRaises(ValueError) as raised:
                    release.observe_runtime('test', 'backend')
                self.assertNotIn('private diagnostic', str(raised.exception))

    def test_wait_accepts_product_and_component_owners_in_each_environment(self):
        for env in ('test', 'prod'):
            for component in release.COMPONENTS:
                image = IMAGE.replace('botcord-backend@', f'botcord-{component}@')
                args = argparse.Namespace(environment=env, component=component, image=image, timeout=1)
                for owner in (f'botcord-{env}', f'botcord-{component}-{env}'):
                    observed = self.observed(owner, image)
                    with self.subTest(env=env, component=component, owner=owner), patch.object(
                        release, 'observe_runtime', return_value=observed
                    ), patch.object(release.time, 'monotonic', side_effect=[0, 0, 2]), patch.object(
                        release.time, 'sleep'
                    ):
                        release.wait(args)

    def test_wait_still_requires_signed_flux_and_actual_runtime_identity(self):
        args = argparse.Namespace(environment='test', component='backend', image=IMAGE, timeout=1)
        valid = self.observed('botcord-backend-test')
        with patch.object(release, 'observe_runtime', return_value=valid):
            release.wait(args)
        changes = [
            ('source', ('spec', 'verify', 'provider'), 'other'),
            ('source', ('status', 'observedGeneration'), 0),
            ('source', ('status', 'artifact', 'metadata', 'org.opencontainers.image.revision'), 'unreviewed'),
            ('flux', ('status', 'lastAppliedRevision'), 'stale'),
            ('deployment', ('metadata', 'labels', 'kustomize.toolkit.fluxcd.io/name'), 'botcord-prod'),
            ('deployment', ('metadata', 'labels', 'kustomize.toolkit.fluxcd.io/name'), 'botcord-backend-prod'),
            ('deployment', ('metadata', 'labels', 'kustomize.toolkit.fluxcd.io/name'), 'botcord-frontend-test'),
            ('deployment', ('metadata', 'labels', 'kustomize.toolkit.fluxcd.io/name'), 'botcord-common-test'),
            ('deployment', ('metadata', 'labels', 'kustomize.toolkit.fluxcd.io/namespace'), 'botcord-test'),
            ('deployment', ('metadata', 'labels'), {}),
            ('deployment', ('status', 'readyReplicas'), 0),
            ('deployment', ('spec', 'template', 'spec', 'containers'), [{'name': 'hub', 'image': IMAGE + '0'}]),
            ('pods', ('items',), []),
        ]
        for resource, keys, value in changes:
            observed = copy.deepcopy(valid)
            target = observed[resource]
            for key in keys[:-1]:
                target = target[key]
            target[keys[-1]] = value
            with self.subTest(resource=resource, keys=keys), patch.object(release, 'observe_runtime', return_value=observed), patch.object(release.time, 'monotonic', side_effect=[0, 0, 2]), patch.object(release.time, 'sleep'):
                with self.assertRaises(TimeoutError):
                    release.wait(args)


class CandidateRecordTests(unittest.TestCase):
    def test_rerun_uses_original_record_and_rejects_marker_drift(self):
        with tempfile.TemporaryDirectory() as directory:
            record = Path(directory) / 'record.json'
            record.write_text(json.dumps({'source_sha': SHA, 'marker': release.marker('prod', 'normal', SHA, '42'), 'image': IMAGE}))
            output = Path(directory) / 'output'
            args = argparse.Namespace(component='backend', environment='prod', mode='normal', image='', record=record)
            env = {'GITHUB_RUN_ID': '42', 'GITHUB_RUN_ATTEMPT': '2', 'GITHUB_OUTPUT': str(output)}
            with patch.dict(os.environ, env), patch.object(release, 'run', return_value=SHA), patch.object(release, 'validate_image') as validate, patch.object(release, 'existing_tag', return_value=IMAGE.split('@')[1]), patch.object(release, 'aws') as aws:
                release.candidate(args)
                validate.assert_called_once_with('backend', IMAGE, SHA, '42')
                aws.assert_not_called()
                self.assertIn(IMAGE, output.read_text())
                self.assertIn('digest=' + IMAGE.split('@')[1], output.read_text())
            args.image = ''
            with patch.dict(os.environ, env), patch.object(release, 'run', return_value=SHA), patch.object(release, 'existing_tag', return_value='sha256:' + 'c' * 64):
                with self.assertRaisesRegex(ValueError, 'drifted'):
                    release.candidate(args)

    def test_rerun_without_saved_record_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            args = argparse.Namespace(component='backend', environment='prod', mode='normal', image='', record=Path(directory)/'missing')
            with patch.dict(os.environ, {'GITHUB_RUN_ID': '42', 'GITHUB_RUN_ATTEMPT': '2'}), patch.object(release, 'run', return_value=SHA):
                with self.assertRaisesRegex(ValueError, 'original immutable'):
                    release.candidate(args)


class WorkflowTests(unittest.TestCase):
    def test_readonly_runner_verification_is_test_only_and_cannot_publish(self):
        workflow = (ROOT / '.github/workflows/deploy-ouraca.yml').read_text()
        preflight = workflow.split('  preflight:\n', 1)[1].split('  migrate:\n', 1)[0]
        script = textwrap.dedent(preflight.split('        run: |\n', 1)[1].split('      - uses:', 1)[0])
        base = dict(os.environ, GITHUB_REF='refs/heads/main', SOURCE_SHA=SHA,
                    RELEASE_COMPONENT='backend', RELEASE_ENVIRONMENT='test',
                    RELEASE_MODE='normal', VERIFY_ONLY='true', RUN_MIGRATIONS='false',
                    VERIFY_IMAGE=IMAGE, PROD_CLUSTER='us-ouraca', TEST_CLUSTER='us-ouraca')
        for changed, succeeds in [({}, True), ({'RELEASE_ENVIRONMENT': 'prod'}, False),
                                  ({'RUN_MIGRATIONS': 'true'}, False),
                                  ({'VERIFY_IMAGE': ''}, False),
                                  ({'VERIFY_IMAGE': IMAGE.split('@')[0] + ':test'}, False),
                                  ({'VERIFY_IMAGE': IMAGE.replace('backend@', 'frontend@')}, False),
                                  ({'RELEASE_MODE': 'rollback'}, False)]:
            result = subprocess.run(['bash', '-c', script], env=dict(base, **changed), capture_output=True)
            with self.subTest(changed=changed):
                self.assertEqual(result.returncode == 0, succeeds)
        self.assertIn('if: ${{ !inputs.verify_only }}', workflow.split('        id: candidate\n', 1)[1])
        self.assertIn('if: ${{ !inputs.verify_only && github.run_attempt == 1 }}', workflow)
        self.assertIn('if: ${{ !inputs.verify_only && github.run_attempt != 1 }}', workflow)
        self.assertIn('candidate_digest: ${{ steps.candidate.outputs.digest }}', workflow)
        self.assertIn('CANDIDATE_DIGEST: ${{ needs.release.outputs.candidate_digest }}', workflow)
        dispatch = (ROOT / '.github/workflows/release-ouraca.yml').read_text()
        for field in ('component', 'environment', 'ref', 'publish_mode', 'verify_only', 'run_migrations', 'image'):
            self.assertIn(field + ': ${{ inputs.' + field + ' }}', dispatch)
        infra = (ROOT / '.github/workflows/infra-check.yml').read_text().split('  ouraca-runner:\n')[1]
        self.assertIn('uses: ./.github/workflows/deploy-ouraca.yml', infra)
        self.assertIn('verify_only: true', infra)
        self.assertIn('run_migrations: false', infra)
        self.assertIn('image: ${{ inputs.expected_test_image }}', infra)

    def test_review_wait_releases_the_shared_builder_and_passes_only_digest(self):
        workflow = (ROOT / '.github/workflows/deploy-ouraca.yml').read_text()
        build, verify = workflow.split('  release:\n', 1)[1].split('\n  verify:\n', 1)
        self.assertNotIn('ouraca_release.py" wait', build)
        self.assertIn('candidate_digest: ${{ steps.candidate.outputs.digest }}', build)
        self.assertIn('needs: release', verify)
        self.assertIn("if: always() && needs.release.result == 'success'", verify)
        self.assertIn('runs-on: ubuntu-latest', verify)
        self.assertIn('ref: ${{ github.workflow_sha }}', verify)
        self.assertIn('role/botcord-github-ouraca-release', verify)
        self.assertIn("'FrontendProduction' || 'Production'", verify)
        self.assertIn('CANDIDATE_DIGEST: ${{ needs.release.outputs.candidate_digest }}', verify)
        self.assertIn('python3 infra/eks/ouraca_release.py wait', verify)
        for forbidden in ('docker ', 'candidate --', 'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY',
                          'steps.candidate.outputs.image', 'secrets.PRODUCTION_DATABASE_URL'):
            self.assertNotIn(forbidden, verify)

    def test_old_backend_and_gateway_writes_are_permanently_removed(self):
        for filename in ('deploy-backend.yml', 'deploy-gateway-ingress.yml'):
            content = (ROOT / '.github/workflows' / filename).read_text()
            self.assertIn('needs: validate-production', content)
            self.assertIn('uses: ./.github/workflows/deploy-ouraca.yml', content)
            self.assertIn('environment: prod', content)
            for forbidden in ('self-hosted', 'deploy_backend.py', 'kubectl ', '/www/devops',
                              'docker build', 'docker push', "!= 'us-ouraca'"):
                self.assertNotIn(forbidden, content)

    def test_production_gates_execute_fail_closed_for_unset_and_old_cluster(self):
        for filename in ('deploy-backend.yml', 'deploy-gateway-ingress.yml', 'release.yml'):
            content = (ROOT / '.github/workflows' / filename).read_text()
            job = 'release-preflight' if filename == 'release.yml' else 'validate-production'
            section = content.split('  ' + job + ':\n', 1)[1]
            script = textwrap.dedent(section.split('        run: |\n', 1)[1].split('\n\n', 1)[0])
            for cluster in (None, '', 'us-aibrary', 'unknown', 'us-ouraca'):
                for target in ('prod', 'test') if filename != 'release.yml' else ('prod',):
                    env = dict(os.environ, PREPARE='success', TARGET_ENV=target)
                    env.pop('PRODUCTION_CLUSTER', None)
                    if cluster is not None:
                        env['PRODUCTION_CLUSTER'] = cluster
                    result = subprocess.run(['bash', '-c', script], env=env, capture_output=True)
                    with self.subTest(workflow=filename, cluster=cluster, target=target):
                        self.assertEqual(result.returncode == 0, cluster == 'us-ouraca' and target == 'prod')

    def test_release_keeps_all_three_new_deployments_reachable_after_migrations(self):
        content = (ROOT / '.github/workflows/release.yml').read_text()
        for job in ('deploy-backend-prod', 'deploy-frontend-prod', 'deploy-gateway-ingress-prod'):
            section = content.split('  ' + job + ':\n')[1].split('    uses:', 1)[0]
            self.assertIn("needs.release-preflight.result == 'success'", section)
            self.assertIn("needs.migrate-prod.result == 'success'", section)
        self.assertNotIn('frontend-candidate', content)
        self.assertNotIn('frontend-ready', content)
        self.assertIn('expected_image: ${{ inputs.frontend_image }}', content)
        manual = (ROOT / '.github/workflows/deploy-ouraca.yml').read_text()
        self.assertNotIn('workflow_dispatch:', manual)
        dispatch = (ROOT / '.github/workflows/release-ouraca.yml').read_text()
        self.assertIn('workflow_dispatch:', dispatch)
        self.assertIn('uses: ./.github/workflows/deploy-ouraca.yml', dispatch)
        self.assertIn('id-token: write', dispatch)
        self.assertIn('options: [normal, rollback, redeploy]', dispatch)
        self.assertIn('needs: [preflight, migrate]', manual)
        self.assertLess(manual.index('test "$PROD_CLUSTER" = us-ouraca'), manual.index('  migrate:'))

    def test_migrations_precede_candidate_and_trusted_control_is_separate(self):
        content = (ROOT / '.github/workflows/deploy-ouraca.yml').read_text()
        self.assertLess(content.index('uv run python scripts/run_sql_migrations.py'), content.index('ouraca_release.py" candidate'))
        self.assertIn('ref: ${{ github.workflow_sha }}', content)
        self.assertIn('python3 "$BOTCORD_RELEASE_CONTROL_ROOT/infra/eks/ouraca_release.py" candidate', content)
        self.assertNotIn('kubectl apply', content)
        self.assertNotIn('/www/devops', content)
        self.assertNotIn('DEVOPS_READ_TOKEN', content)

    def test_isolated_docker_config_precedes_native_arm_builder(self):
        workflow = (ROOT / '.github/workflows/deploy-ouraca.yml').read_text()
        release_job = workflow.split('  release:\n', 1)[1]
        self.assertLess(release_job.index('echo "DOCKER_CONFIG=$DOCKER_CONFIG" >> "$GITHUB_ENV"'),
                        release_job.index('uses: docker/setup-buildx-action'))
        self.assertIn('case "$(uname -m)" in aarch64|arm64)', release_job)
        self.assertIn("docker version --format '{{.Server.Arch}}'", release_job)
        self.assertIn('run: docker buildx version', release_job)
        self.assertNotIn('docker/setup-qemu-action', release_job)
        self.assertIn('rm -f -- "$DOCKER_CONFIG/config.json"', release_job)
        self.assertNotIn('rm -rf -- "$DOCKER_CONFIG"', release_job)

    def test_control_survives_source_checkout_workspace_cleanup(self):
        workflow = (ROOT / '.github/workflows/deploy-ouraca.yml').read_text()
        for job in ('backend-readonly-preflight', 'release'):
            section = workflow.split('  ' + job + ':\n', 1)[1]
            step = section.split('      - name: Freeze reviewed release control outside the mutable workspace', 1)[1]
            script = textwrap.dedent(step.split('        run: |\n', 1)[1].split('      - uses:', 1)[0])
            with self.subTest(job=job), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                workspace, runner_temp = root / 'workspace', root / 'runner-temp'
                control = workspace / '.deployment-control'
                control.mkdir(parents=True)
                runner_temp.mkdir()
                for file in ('infra/eks/ouraca_release.py', 'backend/scripts/conversation_release_gate.py'):
                    path = control / file
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text('print("reviewed control")\n')
                def git(*args):
                    return subprocess.check_output(['git', '-C', str(control), *args], text=True).strip()
                git('init', '-q')
                git('add', '.')
                git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'reviewed')
                env_file = root / 'environment'
                env = dict(os.environ, GITHUB_WORKSPACE=str(workspace), RUNNER_TEMP=str(runner_temp),
                           CONTROL_SHA=git('rev-parse', 'HEAD'), GITHUB_ENV=str(env_file))
                subprocess.run(['bash', '-c', script], env=env, check=True, capture_output=True)
                frozen = Path(env_file.read_text().strip().split('=', 1)[1])
                self.assertEqual(frozen.parent, runner_temp)
                shutil.rmtree(workspace)
                result = subprocess.check_output(['python3', str(frozen / 'infra/eks/ouraca_release.py')], text=True)
                self.assertEqual(result.strip(), 'reviewed control')

    def test_backend_schema_capture_gate_cannot_be_skipped_with_optional_migrations(self):
        content = (ROOT / '.github/workflows/deploy-ouraca.yml').read_text()
        gate = content.split('  backend-readonly-preflight:\n')[1].split('  release:\n')[0]
        self.assertNotIn('inputs.run_migrations', gate)
        self.assertIn("needs.migrate.result == 'skipped'", gate)
        self.assertIn("inputs.component == 'backend'", gate)
        self.assertIn("'Production' || 'USTest'", gate)
        self.assertIn('readonly-preflight --source-root "$GITHUB_WORKSPACE/source/backend"', gate)
        self.assertIn('ref: ${{ github.workflow_sha }}', gate)
        self.assertIn('ref: ${{ inputs.ref }}', gate)
        release_job = content.split('  release:\n')[1]
        self.assertIn('needs: [preflight, migrate, backend-readonly-preflight]', release_job)
        self.assertIn("needs.backend-readonly-preflight.result == 'success'", release_job)
        self.assertIn("inputs.component != 'backend'", release_job)
        self.assertNotIn('secrets: inherit', content)
        self.assertNotIn('kubectl exec', content)

    def test_main_test_waits_for_successful_ci_in_separate_workflow(self):
        content = (ROOT / '.github/workflows/test-ouraca.yml').read_text()
        self.assertIn('workflow_run:', content)
        self.assertIn("github.event.workflow_run.conclusion == 'success'", content)
        self.assertIn("github.event.workflow_run.head_repository.full_name == 'botlearn-ai/botcord'", content)
        self.assertIn('component: [frontend, backend, gateway-ingress]', content)
        self.assertIn('environment: test', content)
        ci = (ROOT / '.github/workflows/ci.yml').read_text()
        self.assertIn("vars.BOTCORD_TEST_CLUSTER != 'us-ouraca'", ci)

    def test_signed_source_and_flux_ownership_are_verified(self):
        content = (ROOT / 'infra/eks/ouraca_release.py').read_text()
        self.assertIn('== "cosign"', content)
        self.assertIn('"botcord-ouraca-release-observer"', content)
        self.assertNotIn('"kubectl"', content)
        self.assertIn('lastAppliedRevision', content)
        self.assertIn('artifact.get("revision")', content)
        self.assertIn('org.opencontainers.image.revision', content)
        self.assertIn('kustomize.toolkit.fluxcd.io/name', content)
        workflow = (ROOT / '.github/workflows/deploy-ouraca.yml').read_text()
        self.assertIn('arn:aws:sts::928112001319:assumed-role/botcord-github-ouraca-release/*', workflow)
        self.assertNotIn('rollout restart', content)
        self.assertIn('botcord-ouraca-release-pr.yml', content)
        self.assertNotIn('botcord-frontend-release-pr.yml', content)


if __name__ == '__main__':
    unittest.main()

class RepositoryNamespaceTests(unittest.TestCase):
    def test_components_reject_legacy_namespace_before_registry_access(self):
        for component in ('backend', 'frontend', 'gateway-ingress'):
            image = release.REGISTRY + f'/botlearn-ai/botcord-{component}@sha256:' + 'b' * 64
            with patch.object(release, 'run') as command:
                with self.assertRaisesRegex(ValueError, 'fixed US registry'):
                    release.validate_image(component, image, SHA)
                command.assert_not_called()
