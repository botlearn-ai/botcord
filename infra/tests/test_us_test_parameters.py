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


def environment():
    return {'PREVIEW_DATABASE_URL': 'postgresql://postgres.fixture:fixture@db.' + MODULE.TEST_REF + '.supabase.co:5432/postgres',
            'BOTCORD_US_TEST_RUNTIME_JSON': json.dumps({'SUPABASE_SERVICE_ROLE_KEY': key('service_role'), 'JWT_SECRET': 'fixture-jwt', 'INTERNAL_API_SECRET': 'fixture-internal', 'CLOUD_GATEWAY_INGRESS_SECRET': 'fixture-gateway', 'BOTCORD_HUB_CONTROL_PRIVATE_KEY': base64.b64encode(b'x' * 32).decode()}),
            'BOTCORD_APP_URL': 'https://fixture-web.cloudfront.net',
            'BOTCORD_HUB_BASE_URL': 'https://fixture-api.cloudfront.net',
            'BOTCORD_SUPABASE_URL': 'https://' + MODULE.TEST_REF + '.supabase.co',
            'BOTCORD_SUPABASE_ANON_KEY': key('anon')}


class TestUSParameters(unittest.TestCase):
    def test_only_approved_project_and_private_db_are_accepted(self):
        values = MODULE.prepare(environment())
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
            MODULE.prepare(source)
        with self.assertRaises(ValueError):
            MODULE.preview_database('postgresql://postgres:fixture@localhost/postgres?project=' + MODULE.TEST_REF)

    def test_rejects_wrong_project_public_key_and_missing_credential(self):
        source = environment()
        source['BOTCORD_SUPABASE_ANON_KEY'] = key('anon', 'wrong-project')
        with self.assertRaisesRegex(ValueError, 'another project'):
            MODULE.prepare(source)
        source = environment()
        source['PREVIEW_DATABASE_URL'] = ''
        with self.assertRaisesRegex(ValueError, 'Missing required input'):
            MODULE.prepare(source)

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
        prepared = MODULE.prepare(environment())
        MODULE.reconcile(sts, ssm, prepared)
        MODULE.reconcile(sts, ssm, prepared)
        self.assertEqual(len(writes), 6)
        changed = MODULE.prepare(environment())
        changed['/botcord/test/botcord-backend/secrets']['JWT_SECRET'] = 'changed'
        with self.assertRaisesRegex(ValueError, 'conflicts'):
            MODULE.reconcile(sts, ssm, changed)
        self.assertEqual(len(writes), 6)

    def test_explicit_control_key_repair_cannot_change_existing_credentials(self):
        prepared = MODULE.prepare(environment())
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

    def test_account_or_region_mismatch_does_not_read_or_write(self):
        class SSM:
            meta = SimpleNamespace(region_name='cn-north-1')
            def get_parameters(self, **kwargs):
                raise AssertionError('Region gate must precede parameter access')
        sts = SimpleNamespace(get_caller_identity=lambda: {'Account': MODULE.ACCOUNT})
        with self.assertRaisesRegex(ValueError, 'Unexpected AWS'):
            MODULE.reconcile(sts, SSM(), MODULE.prepare(environment()))


if __name__ == '__main__':
    unittest.main()
