#!/usr/bin/env python3
"""Move the current Dokploy images to the reviewed ECR namespace."""
import argparse
import re
import subprocess

import deploy

REGISTRY = "928112001319.dkr.ecr.us-east-1.amazonaws.com"


def verify_current(resource, current, source_sha, digest):
    deploy.validate_identity(resource, current, False)
    if current.get("branch") != deploy.compose_ref(source_sha):
        raise deploy.DeploymentError("Dokploy source changed before repository migration")
    old = f"{REGISTRY}/botlearn-ai/botcord-{resource.name if resource.name != 'gateway' else 'gateway-ingress'}@{digest}"
    new = old.replace("/botlearn-ai/", "/botcord/")
    pattern = re.compile(rf"^\s*(?:export\s+)?{re.escape(resource.image_key)}\s*=")
    entries = [entry for entry in (current.get("env") or "").splitlines()
               if pattern.match(entry)]
    if len(entries) != 1 or entries[0] not in (f"{resource.image_key}={old}", f"{resource.image_key}={new}"):
        raise deploy.DeploymentError("Dokploy image differs from the selected migration digest")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sha", required=True)
    for component in ("backend", "frontend", "gateway"):
        parser.add_argument(f"--{component}-digest", required=True)
    args = parser.parse_args()
    io = deploy.IO()
    ref = deploy.compose_ref(args.sha)
    endpoint = f"repos/{deploy.OWNER}/{deploy.REPOSITORY}/git/ref/tags/{ref}"
    deploy._verify_tag(io.gh(["api", endpoint]), args.sha)
    images = {}
    for resource in deploy.RESOURCES:
        digest = getattr(args, f"{resource.name}_digest")
        component = "gateway-ingress" if resource.name == "gateway" else resource.name
        image = f"{REGISTRY}/botcord/botcord-{component}@{digest}"
        deploy.merge_env("", resource.image_key, image)
        current = io.cli(["compose", "one", "--composeId", resource.compose_id])
        verify_current(resource, current, args.sha, digest)
        subprocess.run(["aws", "ecr", "describe-images", "--region", "us-east-1",
                        "--registry-id", "928112001319", "--repository-name",
                        f"botcord/botcord-{component}", "--image-ids", f"imageDigest={digest}"],
                       check=True, stdout=subprocess.DEVNULL)
        images[resource.name] = image
    deploy.deploy(args.sha, images, io=io)


if __name__ == "__main__":
    main()
