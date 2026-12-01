#!/usr/bin/env python3
"""Bind the approved existing Preview Supabase to US Test without logging values.

This imports credentials, never runs SQL/migrations or changes Supabase settings.
All six US-only parameters are create-only or equal-content idempotent.
Explicit repairs can add the control key or migrate registered preview URLs.
"""
import base64
import json
import os
import sys
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

ACCOUNT = '928112001319'
REGION = 'us-east-1'
TEST_REF = 'fzchrymqyrzolvkfwgds'
CONTROL_KEY = 'BOTCORD_HUB_CONTROL_PRIVATE_KEY'
SERVICES = ('botcord-frontend', 'botcord-backend', 'botcord-gateway-ingress')
LEGACY_ENDPOINTS = ('https://d10dq5ql2cnile.cloudfront.net', 'https://dyj0lk6smgyt2.cloudfront.net')
SHARED_ENDPOINTS = ('https://www.test.botcord.chat', 'https://api.test.botcord.chat')
ENDPOINT_FIELDS = {
    '/botcord/test/botcord-frontend/configs': ('NEXT_PUBLIC_APP_URL', 'NEXT_PUBLIC_HUB_BASE_URL'),
    '/botcord/test/botcord-backend/configs': ('FRONTEND_BASE_URL', 'HUB_PUBLIC_BASE_URL'),
}
SENSITIVE = ('SECRET', 'PASSWORD', 'PRIVATE_KEY', 'DATABASE_URL', 'SUPABASE_DB_URL', 'SERVICE_ROLE', 'API_KEY', 'REDIS_URL', 'TOKEN')


def required(environment, key):
    value = environment.get(key, '')
    if not value.strip():
        raise ValueError('Missing required input: ' + key)
    return value


def preview_database(value):
    url = urlsplit(value)
    if url.scheme not in ('postgres', 'postgresql', 'postgresql+asyncpg', 'postgresql+psycopg') or not url.password:
        raise ValueError('Preview database input is not a credentialed PostgreSQL URL')
    # Supabase direct DB: db.<ref>.supabase.co; pooler: username postgres.<ref>.
    if url.hostname != f'db.{TEST_REF}.supabase.co' and not (url.hostname and url.hostname.endswith('.pooler.supabase.com') and url.username == f'postgres.{TEST_REF}'):
        raise ValueError('Preview database must point to the explicitly approved Test project')
    return value


def validate_supabase_key(value, role):
    try:
        payload = value.split('.')[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
    except (IndexError, ValueError):
        raise ValueError('Expected the registered legacy Supabase key') from None
    if claims.get('ref') != TEST_REF or claims.get('role') != role:
        raise ValueError('Supabase key belongs to another project or role')


def validate_redis_url(value):
    url = urlsplit(value)
    if (url.scheme != 'rediss'
            or url.hostname != 'master.aibrary-test.zlu43y.use1.cache.amazonaws.com'
            or url.port != 6379 or url.path != '/8'
            or url.username != 'botcord-test' or not url.password
            or url.query or url.fragment):
        raise ValueError('US Test Redis must use its registered TLS identity and DB 8')
    return value


def prepare(environment, *, redis_url=None):
    database = preview_database(required(environment, 'PREVIEW_DATABASE_URL'))
    runtime = json.loads(required(environment, 'BOTCORD_US_TEST_RUNTIME_JSON'))
    if set(runtime) != {'SUPABASE_SERVICE_ROLE_KEY', 'JWT_SECRET', 'INTERNAL_API_SECRET', 'CLOUD_GATEWAY_INGRESS_SECRET', CONTROL_KEY}:
        raise ValueError('US Test runtime input has unregistered fields')
    if not all(isinstance(value, str) and value.strip() for value in runtime.values()):
        raise ValueError('US Test runtime inputs must be nonempty strings')
    if len(base64.b64decode(runtime[CONTROL_KEY], validate=True)) != 32:
        raise ValueError('US Test Hub control key must be a base64 32-byte Ed25519 seed')
    public = {name: required(environment, name) for name in ('BOTCORD_APP_URL', 'BOTCORD_HUB_BASE_URL', 'BOTCORD_SUPABASE_URL', 'BOTCORD_SUPABASE_ANON_KEY')}
    validate_supabase_key(runtime['SUPABASE_SERVICE_ROLE_KEY'], 'service_role')
    validate_supabase_key(public['BOTCORD_SUPABASE_ANON_KEY'], 'anon')
    if public['BOTCORD_SUPABASE_URL'] != f'https://{TEST_REF}.supabase.co':
        raise ValueError('US Test public Supabase URL differs from approved Test project')
    endpoints = (public['BOTCORD_APP_URL'], public['BOTCORD_HUB_BASE_URL'])
    if endpoints not in (LEGACY_ENDPOINTS, SHARED_ENDPOINTS):
        raise ValueError('US Test public entries must match a registered Web and Hub pair')
    parsed_database = urlsplit(database)
    backend_query = [('ssl' if name == 'sslmode' else name, value) for name, value in parse_qsl(parsed_database.query)]
    backend_database = urlunsplit(parsed_database._replace(scheme='postgresql+asyncpg', query=urlencode(backend_query)))
    common = {'ENVIRONMENT_TAG': 'test'}
    values = {
        'botcord-frontend': {
            **common, 'NODE_ENV': 'production', 'HOSTNAME': '0.0.0.0', 'PORT': '3000',
            'NEXT_PUBLIC_APP_URL': public['BOTCORD_APP_URL'],
            'NEXT_PUBLIC_HUB_BASE_URL': public['BOTCORD_HUB_BASE_URL'],
            'NEXT_PUBLIC_SUPABASE_URL': public['BOTCORD_SUPABASE_URL'],
            'NEXT_PUBLIC_SUPABASE_ANON_KEY': public['BOTCORD_SUPABASE_ANON_KEY'],
            'NEXT_PUBLIC_BETA_GATE_ENABLED': 'false', 'SHOW_MESSAGE_STATUS': 'false',
            'HUB_INTERNAL_URL': 'http://botcord-backend:8000',
            'SUPABASE_INTERNAL_URL': public['BOTCORD_SUPABASE_URL'],
            'SUPABASE_DB_URL': database.replace('postgresql+asyncpg:', 'postgresql:').replace('postgresql+psycopg:', 'postgresql:'), 'SUPABASE_DB_POOL_MAX': '5', 'SUPABASE_DB_PREPARE': 'false',
        },
        'botcord-backend': {
            **common, **runtime, 'DATABASE_URL': backend_database, 'DATABASE_SCHEMA': 'public',
            'SUPABASE_URL': public['BOTCORD_SUPABASE_URL'],
            'SUPABASE_JWT_JWKS_URL': public['BOTCORD_SUPABASE_URL'] + '/auth/v1/.well-known/jwks.json',
            'FILE_STORAGE_BACKEND': 'supabase',
            'SUPABASE_STORAGE_BUCKET': 'botcord_upload', 'BETA_GATE_ENABLED': 'false',
            'FRONTEND_BASE_URL': public['BOTCORD_APP_URL'], 'HUB_PUBLIC_BASE_URL': public['BOTCORD_HUB_BASE_URL'],
            'BOTCORD_SCHEMA_AUTO_CREATE': 'false', 'BOTCORD_BACKGROUND_TASKS_ENABLED': 'false',
            'CLOUD_AGENT_FEATURE_ENABLED': 'false',
            'CLOUD_GATEWAY_INGRESS_BASE_URL': 'http://botcord-gateway-ingress:9101',
            'CLOUD_GATEWAY_INGRESS_ADMIN_URL': 'http://botcord-gateway-ingress:9102',
            'CLOUD_GATEWAY_RUNTIME_ENDPOINT': 'ws://botcord-backend:8000/cloud-gateway/runtime',
        },
        'botcord-gateway-ingress': {
            **common, 'BOTCORD_INGRESS_SECRET': runtime['CLOUD_GATEWAY_INGRESS_SECRET'],
            'BOTCORD_INGRESS_HUB_URL': 'http://botcord-backend:8000',
            'BOTCORD_INGRESS_DATA_DIR': '/data', 'BOTCORD_INGRESS_SECRET_DIR': '/secrets',
            'BOTCORD_INGRESS_HEALTH_HOST': '0.0.0.0', 'BOTCORD_INGRESS_HEALTH_PORT': '9100',
            'BOTCORD_INGRESS_SETUP_HOST': '0.0.0.0', 'BOTCORD_INGRESS_SETUP_PORT': '9101',
        },
    }
    if redis_url is not None:
        values['botcord-backend']['BOTCORD_REDIS_URL'] = validate_redis_url(redis_url)
    result = {}
    for service, fields in values.items():
        for kind in ('configs', 'secrets'):
            selected = {key: value for key, value in fields.items() if (key != 'NEXT_PUBLIC_SUPABASE_ANON_KEY' and any(part in key for part in SENSITIVE)) == (kind == 'secrets')}
            result[f'/botcord/test/{service}/{kind}'] = selected
    return result


def reconcile(sts, ssm, values, *, add_missing_control_key=False, migrate_preview_endpoints=False):
    if sts.get_caller_identity()['Account'] != ACCOUNT or ssm.meta.region_name != REGION:
        raise ValueError('Unexpected AWS account or SSM region')
    response = ssm.get_parameters(Names=list(values), WithDecryption=True)
    existing = {item['Name']: item for item in response['Parameters']}
    # Redis credentials are provisioned in SSM by the environment owner. Preserve
    # the current approved binding without adding a second GitHub secret source.
    backend = '/botcord/test/botcord-backend/secrets'
    values = {name: dict(fields) for name, fields in values.items()}
    if 'BOTCORD_REDIS_URL' not in values[backend]:
        if backend not in existing or existing[backend]['Type'] != 'SecureString':
            raise ValueError('US Test Redis binding must be provisioned before parameter sync')
        values[backend]['BOTCORD_REDIS_URL'] = json.loads(existing[backend]['Value']).get('BOTCORD_REDIS_URL', '')
    validate_redis_url(values[backend]['BOTCORD_REDIS_URL'])
    # Check every conflict before any write. Repairs permit only the registered
    # missing control seed or exact legacy-to-shared preview URL transition.
    repair = set()
    for name, item in existing.items():
        old = json.loads(item['Value'])
        if item['Type'] != 'SecureString':
            raise ValueError('Existing US Test parameter is not a SecureString')
        if old != values[name]:
            additive_control = (add_missing_control_key
                                and name == '/botcord/test/botcord-backend/secrets'
                                and CONTROL_KEY not in old
                                and CONTROL_KEY in values[name]
                                and old == {key: value for key, value in values[name].items() if key != CONTROL_KEY})
            endpoint_migration = False
            if migrate_preview_endpoints and name in ENDPOINT_FIELDS:
                fields = ENDPOINT_FIELDS[name]
                migrated = dict(old)
                for field, legacy, shared in zip(fields, LEGACY_ENDPOINTS, SHARED_ENDPOINTS):
                    if migrated.get(field) == legacy:
                        migrated[field] = shared
                endpoint_migration = (tuple(values[name].get(field) for field in fields) == SHARED_ENDPOINTS
                                      and migrated == values[name])
            if not additive_control and not endpoint_migration:
                raise ValueError('Existing US Test parameter conflicts with approved input')
            repair.add(name)
    for name, fields in values.items():
        if name not in existing or name in repair:
            ssm.put_parameter(Name=name, Type='SecureString', Value=json.dumps(fields), Overwrite=name in repair)
    verified = ssm.get_parameters(Names=list(values), WithDecryption=True)
    actual = {item['Name']: json.loads(item['Value']) for item in verified['Parameters'] if item['Type'] == 'SecureString'}
    if actual != values:
        raise ValueError('US Test parameter readback differs from approved input')


def main():
    try:
        if os.environ.get('GITHUB_REPOSITORY') != 'botlearn-ai/botcord' or os.environ.get('GITHUB_REF') != 'refs/heads/main':
            raise ValueError('Only reviewed application main may bind US Test')
        import boto3
        session = boto3.Session(region_name=REGION)
        reconcile(session.client('sts'), session.client('ssm'), prepare(os.environ),
                  add_missing_control_key=os.environ.get('BOTCORD_US_TEST_ADD_MISSING_CONTROL_KEY') == 'true',
                  migrate_preview_endpoints=os.environ.get('BOTCORD_US_TEST_MIGRATE_PREVIEW_ENDPOINTS') == 'true')
        print('US Test: six parameters synchronized and verified; no values printed')
    except Exception:
        # Credentials can occur in SDK or URL parsing exceptions; do not print them.
        print('US Test parameter binding failed; no values printed', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
