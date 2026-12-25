"""API docs endpoints follow ENVIRONMENT_TAG; each case imports the Hub in its own process."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

_DOC_PATHS = ["/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"]

# A developer's local .env must not decide the outcome, so the probe skips it.
_PROBE = """
import json
import sys

import dotenv

dotenv.load_dotenv = lambda *args, **kwargs: False

from fastapi.testclient import TestClient

from hub.main import app

client = TestClient(app)
paths = json.loads(sys.argv[1])
print(json.dumps({path: client.get(path).status_code for path in [*paths, "/health"]}))
"""


def _statuses(environment_tag: str | None) -> dict[str, int]:
    env = os.environ.copy()
    env.pop("ENVIRONMENT_TAG", None)
    if environment_tag is not None:
        env["ENVIRONMENT_TAG"] = environment_tag
    result = subprocess.run(
        [sys.executable, "-c", _PROBE, json.dumps(_DOC_PATHS)],
        capture_output=True,
        check=False,
        env=env,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("environment_tag", [None, "prod", "production", ""])
def test_api_docs_are_not_served_in_production(environment_tag: str | None):
    statuses = _statuses(environment_tag)

    assert statuses.pop("/health") == 200
    assert statuses == {path: 404 for path in _DOC_PATHS}


@pytest.mark.parametrize("environment_tag", ["dev", "preview", "test"])
def test_api_docs_are_served_outside_production(environment_tag: str):
    statuses = _statuses(environment_tag)

    assert statuses.pop("/health") == 200
    assert statuses == {path: 200 for path in _DOC_PATHS}
