"""Fail-closed target boundaries for the manually invoked disposable fixture."""
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("ouraca_acceptance", Path(__file__).parents[1] / "scripts/us_ouraca_acceptance.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def config(environment="test"):
    ref = module.PROJECTS[environment]
    web, hub = module.ROOTS[environment][0]
    return dict(environment=environment, supabase_url=f"https://{ref}.supabase.co", web=web, hub=hub, database_url=f"postgresql://fixture@db.{ref}.supabase.co/postgres", anon="fixture", service="fixture", execute_disposable_fixture=True)


def test_test_target_is_allowed_without_production_gate():
    module.validate_config(config())


@pytest.mark.parametrize("web,hub", module.ROOTS["test"])
def test_registered_test_endpoint_pairs_are_allowed(web, hub):
    c = config()
    c.update(web=web, hub=hub)
    module.validate_config(c)


@pytest.mark.parametrize("web,hub", [
    (module.ROOTS["test"][0][0], module.ROOTS["test"][1][1]),
    (module.ROOTS["test"][1][0], module.ROOTS["test"][0][1]),
    tuple(reversed(module.ROOTS["test"][1])),
    ("https://www.test.botcord.chat/other", "https://api.test.botcord.chat"),
    ("https://www.test.botcord.chat", "https://api.botcord.chat"),
])
def test_partial_migration_or_unregistered_test_endpoint_pairs_are_rejected(web, hub):
    c = config()
    c.update(web=web, hub=hub)
    with pytest.raises(AssertionError, match="Acceptance boundary failed"):
        module.validate_config(c)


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


def fixture_room():
    return {"marker": "fixture", "rooms": {"rm_fixture": "ag_sender"}}


def room_row():
    return ("rm_fixture", "ag_sender", "fixture", "agent", "private", "invite_only", None)


def test_only_captured_room_with_exact_identity_is_accepted():
    module.validate_room_rows([room_row()], fixture_room())


def test_unrecorded_room_is_rejected_even_with_fixture_owner_and_members():
    row = ("rm_unrecorded", *room_row()[1:])
    with pytest.raises(AssertionError, match="Unexpected fixture room"):
        module.validate_room_rows([room_row(), row], fixture_room())


@pytest.mark.parametrize("index,value", [(1, "ag_other"), (2, "other-name"), (3, "human"), (4, "public"), (5, "open"), (6, "another-space")])
def test_captured_room_identity_change_is_rejected(index, value):
    row = list(room_row())
    row[index] = value
    with pytest.raises(AssertionError, match="room identity changed"):
        module.validate_room_rows([tuple(row)], fixture_room())


def test_missing_captured_room_is_rejected():
    with pytest.raises(AssertionError):
        module.validate_room_rows([], fixture_room())


def test_only_fixture_personal_space_owner_role_is_accepted():
    module.validate_space_bindings([("binding", "membership", None, "owner")], "membership")


@pytest.mark.parametrize("rows", [
    [],
    [("binding", "another-membership", None, "owner")],
    [("binding", "membership", None, "admin")],
    [("binding", None, "agent-membership", "participant")],
    [("binding", "membership", None, "owner"), ("extra", "membership", None, "member")],
])
def test_unexpected_personal_space_binding_is_preserved_by_rejection(rows):
    with pytest.raises(AssertionError, match="Unexpected personal space role binding"):
        module.validate_space_bindings(rows, "membership")


@pytest.mark.parametrize("members", [[("ag_sender",), ("ag_receiver",), ("ag_external",)], [("ag_sender",)]])
def test_extra_or_missing_room_member_aborts_cleanup(members):
    with pytest.raises(AssertionError, match="Unexpected fixture room member"):
        module.validate_room_members(members, ["ag_sender", "ag_receiver"])
