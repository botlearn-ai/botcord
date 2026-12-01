import base64
import importlib.util
import json
from pathlib import Path
import unittest
from types import SimpleNamespace

PATH = Path(__file__).resolve().parents[1] / 'us-test/sync_parameters.py'
SPEC = importlib.util.spec_from_file_location('us_test_parameters', PATH)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def key(role, ref=MODULE.TEST_REF):
    payload = base64.urlsafe_b64encode(json.dumps({'role': role, 'ref': ref}).encode()).decode().rstrip('=')
    return 'fixture.' + payload + '.fixture'


REDIS_URL = 'rediss://botcord-test:fixture@master.aibrary-test.zlu43y.use1.cache.amazonaws.com:6379/8'


def prepare_fixture(source):
    return MODULE.prepare(source, redis_url=REDIS_URL)


def environment():
    return {'PREVIEW_DATABASE_URL': 'postgresql://postgres.fixture:fixture@db.' + MODULE.TEST_REF + '.supabase.co:5432/postgres',
            'BOTCORD_US_TEST_RUNTIME_JSON': json.dumps({'SUPABASE_SERVICE_ROLE_KEY': key('service_role'), 'JWT_SECRET': 'fixture-jwt', 'INTERNAL_API_SECRET': 'fixture-internal', 'CLOUD_GATEWAY_INGRESS_SECRET': 'fixture-gateway', 'BOTCORD_HUB_CONTROL_PRIVATE_KEY': base64.b64encode(b'x' * 32).decode()}),
            'BOTCORD_APP_URL': MODULE.LEGACY_ENDPOINTS[0],
            'BOTCORD_HUB_BASE_URL': MODULE.LEGACY_ENDPOINTS[1],
            'BOTCORD_SUPABASE_URL': 'https://' + MODULE.TEST_REF + '.supabase.co',
            'BOTCORD_SUPABASE_ANON_KEY': key('anon')}


class TestUSParameters(unittest.TestCase):
    def test_redis_binding_comes_from_ssm_and_rejects_wrong_targets(self):
        desired = MODULE.prepare(environment())
        state = {path: {'Name': path, 'Type': 'SecureString', 'Value': json.dumps(fields)}
                 for path, fields in prepare_fixture(environment()).items()}
        class SSM:
            meta = SimpleNamespace(region_name='us-east-1')
            def get_parameters(self, **kwargs):
                return {'Parameters': list(state.values())}
            def put_parameter(self, **kwargs):
                raise AssertionError('Equal SSM binding must not be rewritten')
        sts = SimpleNamespace(get_caller_identity=lambda: {'Account': MODULE.ACCOUNT})
        MODULE.reconcile(sts, SSM(), desired)
        self.assertNotIn('BOTCORD_REDIS_URL', desired['/botcord/test/botcord-backend/secrets'])
        for bad in (REDIS_URL.replace('rediss:', 'redis:'),
                    REDIS_URL.replace('aibrary-test.', 'aibrary-cache-prod.'),
                    REDIS_URL.replace('/8', '/0'), REDIS_URL.replace(':6379', ':6380'),
                    REDIS_URL.replace('botcord-test:', 'admin:'),
                    REDIS_URL.replace(':fixture@', ':@'), REDIS_URL + '?db=0',
                    REDIS_URL + '#fragment', 'redis://botcord-redis:6379/0'):
            state['/botcord/test/botcord-backend/secrets']['Value'] = json.dumps({
                **prepare_fixture(environment())['/botcord/test/botcord-backend/secrets'],
                'BOTCORD_REDIS_URL': bad,
            })
            with self.subTest(binding=bad):
                with self.assertRaises(ValueError):
                    MODULE.reconcile(sts, SSM(), desired)
        state.clear()
        with self.assertRaisesRegex(ValueError, 'provisioned'):
            MODULE.reconcile(sts, SSM(), desired)

    def test_only_approved_project_and_private_db_are_accepted(self):
        values = prepare_fixture(environment())
        self.assertEqual(len(values), 6)
        self.assertTrue(values['/botcord/test/botcord-backend/secrets']['DATABASE_URL'].startswith('postgresql+asyncpg://'))
        self.assertTrue(values['/botcord/test/botcord-backend/configs']['SUPABASE_JWT_JWKS_URL'].endswith('/auth/v1/.well-known/jwks.json'))
        self.assertTrue(all(name.startswith('/botcord/test/') for name in values))
        self.assertNotIn('DATABASE_URL', values['/botcord/test/botcord-backend/configs'])
        self.assertEqual(values['/botcord/test/botcord-backend/configs']['BOTCORD_BACKGROUND_TASKS_ENABLED'], 'false')
        self.assertEqual(values['/botcord/test/botcord-backend/configs']['SUPABASE_STORAGE_BUCKET'], 'botcord_upload')
        self.assertEqual(values['/botcord/test/botcord-gateway-ingress/secrets']['BOTCORD_INGRESS_SECRET'], 'fixture-gateway')
        source = environment()
        source['PREVIEW_DATABASE_URL'] = source['PREVIEW_DATABASE_URL'].replace(MODULE.TEST_REF, 'production')
        with self.assertRaisesRegex(ValueError, 'approved Test project'):
            prepare_fixture(source)
        with self.assertRaises(ValueError):
            MODULE.preview_database('postgresql://postgres:fixture@localhost/postgres?project=' + MODULE.TEST_REF)

    def test_rejects_wrong_project_public_key_and_missing_credential(self):
        source = environment()
        source['BOTCORD_SUPABASE_ANON_KEY'] = key('anon', 'wrong-project')
        with self.assertRaisesRegex(ValueError, 'another project'):
            prepare_fixture(source)
        source = environment()
        source['PREVIEW_DATABASE_URL'] = ''
        with self.assertRaisesRegex(ValueError, 'Missing required input'):
            prepare_fixture(source)

    def test_create_only_and_equal_value_rerun(self):
        state = {}
        writes = []
        class SSM:
            meta = SimpleNamespace(region_name='us-east-1')
            def get_parameters(self, **kwargs):
                return {'Parameters': list(state.values())}
            def put_parameter(self, **kwargs):
                self.assert_write(kwargs)
                writes.append(kwargs)
                state[kwargs['Name']] = kwargs
            def assert_write(self, kwargs):
                assert kwargs['Overwrite'] is False
                assert kwargs['Type'] == 'SecureString'
        sts = SimpleNamespace(get_caller_identity=lambda: {'Account': MODULE.ACCOUNT})
        ssm = SSM()
        prepared = prepare_fixture(environment())
        MODULE.reconcile(sts, ssm, prepared)
        MODULE.reconcile(sts, ssm, prepared)
        self.assertEqual(len(writes), 6)
        changed = prepare_fixture(environment())
        changed['/botcord/test/botcord-backend/secrets']['JWT_SECRET'] = 'changed'
        with self.assertRaisesRegex(ValueError, 'conflicts'):
            MODULE.reconcile(sts, ssm, changed)
        self.assertEqual(len(writes), 6)

    def test_explicit_control_key_repair_cannot_change_existing_credentials(self):
        prepared = prepare_fixture(environment())
        name = '/botcord/test/botcord-backend/secrets'
        old = dict(prepared[name])
        old.pop(MODULE.CONTROL_KEY)
        state = {path: {'Name': path, 'Type': 'SecureString', 'Value': json.dumps(old if path == name else fields)} for path, fields in prepared.items()}
        writes = []
        class SSM:
            meta = SimpleNamespace(region_name='us-east-1')
            def get_parameters(self, **kwargs):
                return {'Parameters': list(state.values())}
            def put_parameter(self, **kwargs):
                writes.append(kwargs)
                state[kwargs['Name']] = kwargs
        sts = SimpleNamespace(get_caller_identity=lambda: {'Account': MODULE.ACCOUNT})
        with self.assertRaisesRegex(ValueError, 'conflicts'):
            MODULE.reconcile(sts, SSM(), prepared)
        self.assertEqual(writes, [])
        MODULE.reconcile(sts, SSM(), prepared, add_missing_control_key=True)
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]['Name'], name)
        self.assertTrue(writes[0]['Overwrite'])
        MODULE.reconcile(sts, SSM(), prepared)
        prepared[name]['JWT_SECRET'] = 'must-not-rotate'
        with self.assertRaisesRegex(ValueError, 'conflicts'):
            MODULE.reconcile(sts, SSM(), prepared, add_missing_control_key=True)
        self.assertEqual(len(writes), 1)

    def test_registered_endpoint_pairs_reject_cross_environment_or_ambiguous_urls(self):
        source = environment()
        source['BOTCORD_APP_URL'], source['BOTCORD_HUB_BASE_URL'] = MODULE.SHARED_ENDPOINTS
        prepare_fixture(source)
        for app, hub in (
            (MODULE.LEGACY_ENDPOINTS[0], MODULE.SHARED_ENDPOINTS[1]),
            (MODULE.SHARED_ENDPOINTS[0], MODULE.LEGACY_ENDPOINTS[1]),
            tuple(reversed(MODULE.SHARED_ENDPOINTS)),
            ('https://www.botcord.chat', 'https://api.botcord.chat'),
            ('https://fixture.cloudfront.net', MODULE.LEGACY_ENDPOINTS[1]),
            ('https://user@www.test.botcord.chat', MODULE.SHARED_ENDPOINTS[1]),
            ('https://www.test.botcord.chat:443', MODULE.SHARED_ENDPOINTS[1]),
            (MODULE.SHARED_ENDPOINTS[0] + '/callback', MODULE.SHARED_ENDPOINTS[1]),
            (MODULE.SHARED_ENDPOINTS[0] + '?next=/', MODULE.SHARED_ENDPOINTS[1]),
        ):
            with self.subTest(app=app, hub=hub):
                source['BOTCORD_APP_URL'], source['BOTCORD_HUB_BASE_URL'] = app, hub
                with self.assertRaisesRegex(ValueError, 'registered Web and Hub pair'):
                    prepare_fixture(source)

    def test_explicit_endpoint_migration_updates_only_two_configs_and_is_retryable(self):
        old = prepare_fixture(environment())
        source = environment()
        source['BOTCORD_APP_URL'], source['BOTCORD_HUB_BASE_URL'] = MODULE.SHARED_ENDPOINTS
        desired = prepare_fixture(source)
        state = {name: {'Name': name, 'Type': 'SecureString', 'Value': json.dumps(fields)}
                 for name, fields in old.items()}
        writes = []
        class SSM:
            meta = SimpleNamespace(region_name='us-east-1')
            fail_backend_once = True
            def get_parameters(self, **kwargs):
                return {'Parameters': list(state.values())}
            def put_parameter(self, **kwargs):
                if self.fail_backend_once and kwargs['Name'] == '/botcord/test/botcord-backend/configs':
                    self.fail_backend_once = False
                    raise RuntimeError('fixture interruption')
                writes.append(kwargs)
                state[kwargs['Name']] = kwargs
        sts = SimpleNamespace(get_caller_identity=lambda: {'Account': MODULE.ACCOUNT})
        ssm = SSM()
        with self.assertRaisesRegex(ValueError, 'conflicts'):
            MODULE.reconcile(sts, ssm, desired)
        self.assertEqual(writes, [])
        with self.assertRaisesRegex(RuntimeError, 'fixture interruption'):
            MODULE.reconcile(sts, ssm, desired, migrate_preview_endpoints=True)
        self.assertEqual(len(writes), 1)
        MODULE.reconcile(sts, ssm, desired, migrate_preview_endpoints=True)
        MODULE.reconcile(sts, ssm, desired)
        self.assertEqual({item['Name'] for item in writes}, set(MODULE.ENDPOINT_FIELDS))
        self.assertEqual(len(writes), 2)
        self.assertTrue(all(item['Overwrite'] for item in writes))
        with self.assertRaisesRegex(ValueError, 'conflicts'):
            MODULE.reconcile(sts, ssm, old, migrate_preview_endpoints=True)
        self.assertEqual(len(writes), 2)

    def test_endpoint_migration_checks_all_conflicts_before_writing(self):
        source = environment()
        source['BOTCORD_APP_URL'], source['BOTCORD_HUB_BASE_URL'] = MODULE.SHARED_ENDPOINTS
        desired = prepare_fixture(source)
        original = prepare_fixture(environment())
        for name, field, bad_value in (
            ('/botcord/test/botcord-backend/secrets', 'JWT_SECRET', 'unexpected'),
            ('/botcord/test/botcord-backend/configs', 'BOTCORD_BACKGROUND_TASKS_ENABLED', 'true'),
            ('/botcord/test/botcord-backend/configs', 'HUB_PUBLIC_BASE_URL', 'https://api.botcord.chat'),
        ):
            state = {path: {'Name': path, 'Type': 'SecureString', 'Value': json.dumps(fields)}
                     for path, fields in original.items()}
            conflicted = json.loads(state[name]['Value'])
            conflicted[field] = bad_value
            state[name]['Value'] = json.dumps(conflicted)
            class SSM:
                meta = SimpleNamespace(region_name='us-east-1')
                def get_parameters(self, **kwargs):
                    return {'Parameters': list(state.values())}
                def put_parameter(self, **kwargs):
                    raise AssertionError('Every conflict must be checked before any write')
            sts = SimpleNamespace(get_caller_identity=lambda: {'Account': MODULE.ACCOUNT})
            with self.subTest(name=name, field=field):
                with self.assertRaisesRegex(ValueError, 'conflicts'):
                    MODULE.reconcile(sts, SSM(), desired, migrate_preview_endpoints=True)

    def test_account_or_region_mismatch_does_not_read_or_write(self):
        class SSM:
            meta = SimpleNamespace(region_name='cn-north-1')
            def get_parameters(self, **kwargs):
                raise AssertionError('Region gate must precede parameter access')
        sts = SimpleNamespace(get_caller_identity=lambda: {'Account': MODULE.ACCOUNT})
        with self.assertRaisesRegex(ValueError, 'Unexpected AWS'):
            MODULE.reconcile(sts, SSM(), prepare_fixture(environment()))


if __name__ == '__main__':
    unittest.main()
