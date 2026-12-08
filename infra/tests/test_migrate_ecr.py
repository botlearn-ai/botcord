import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

CONTROL = Path(__file__).resolve().parents[1] / "dokploy"
sys.path.insert(0, str(CONTROL))
SPEC = importlib.util.spec_from_file_location("migrate_ecr", CONTROL / "migrate_ecr.py")
migration = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(migration)


class MigrationPreflightTests(unittest.TestCase):
    def test_rejects_source_or_image_drift_before_deployment(self):
        sha = "a" * 40
        digest = "sha256:" + "b" * 64
        for resource in migration.deploy.RESOURCES:
            component = "gateway-ingress" if resource.name == "gateway" else resource.name
            current = {
                "branch": migration.deploy.compose_ref(sha),
                "env": f"{resource.image_key}={migration.REGISTRY}/botlearn-ai/botcord-{component}@{digest}",
            }
            with patch.object(migration.deploy, "validate_identity"):
                migration.verify_current(resource, current, sha, digest)
                old = current["env"]
                current["env"] = old.replace("/botlearn-ai/", "/botcord/")
                migration.verify_current(resource, current, sha, digest)
                current["env"] += "\n" + old
                with self.assertRaises(migration.deploy.DeploymentError):
                    migration.verify_current(resource, current, sha, digest)
                current["env"] = old + "\nexport " + old
                with self.assertRaises(migration.deploy.DeploymentError):
                    migration.verify_current(resource, current, sha, digest)
                current["env"] = old
                with self.assertRaises(migration.deploy.DeploymentError):
                    migration.verify_current(resource, current, "c" * 40, digest)
                with self.assertRaises(migration.deploy.DeploymentError):
                    migration.verify_current(resource, current, sha, "sha256:" + "d" * 64)
