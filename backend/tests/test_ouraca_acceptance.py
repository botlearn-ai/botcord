"""Fail-closed target boundaries for the manually invoked disposable fixture."""
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("ouraca_acceptance", Path(__file__).parents[1] / "scripts/us_ouraca_acceptance.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def config(environment="test"):
    ref = module.PROJECTS[environment]
    return dict(environment=environment, supabase_url=f"https://{ref}.supabase.co", web=module.ROOTS[environment][0], hub=module.ROOTS[environment][1], database_url=f"postgresql://fixture@db.{ref}.supabase.co/postgres", anon="fixture", service="fixture", execute_disposable_fixture=True)


def test_test_target_is_allowed_without_production_gate():
    module.validate_config(config())


def test_prod_requires_explicit_restored_traffic_gate():
    c = config("prod")
    with pytest.raises(AssertionError):
        module.validate_config(c)
    c["production_traffic_restored"] = True
    module.validate_config(c)


@pytest.mark.parametrize("key,value", [("supabase_url", "https://czgzvulavmtexfqagccy.supabase.co"), ("database_url", "postgresql://fixture@db.czgzvulavmtexfqagccy.supabase.co/postgres"), ("web", "https://www.botcord.chat"), ("hub", "https://api.botcord.chat"), ("execute_disposable_fixture", False), ("service", "")])
def test_mixed_or_incomplete_environment_is_rejected(key, value):
    c = config()
    c[key] = value
    with pytest.raises(AssertionError):
        module.validate_config(c)


@pytest.mark.parametrize("database", [
    "postgresql://postgres@evil.example/postgres?ref=fzchrymqyrzolvkfwgds",
    "postgresql://postgres.fzchrymqyrzolvkfwgds@evil.example/postgres",
    "postgresql://postgres.czgzvulavmtexfqagccy@aws-0-us-east-1.pooler.supabase.com/postgres",
])
def test_database_ref_substring_does_not_authorize_unrelated_host(database):
    c = config()
    c["database_url"] = database
    with pytest.raises(AssertionError):
        module.validate_config(c)


def test_matching_supavisor_pooler_identity_is_allowed():
    c = config()
    c["database_url"] = "postgresql://postgres.fzchrymqyrzolvkfwgds@aws-0-us-east-1.pooler.supabase.com/postgres"
    module.validate_config(c)
