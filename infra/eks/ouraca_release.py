#!/usr/bin/env python3
"""Immutable BotCord candidates and read-only us-ouraca acceptance gates."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

REGISTRY = "928112001319.dkr.ecr.us-east-1.amazonaws.com"
COMPONENTS = ("frontend", "backend", "gateway-ingress")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def run(*args: str, timeout: int = 120) -> str:
    return subprocess.check_output(args, text=True, timeout=timeout).strip()


def aws(*args: str):
    return json.loads(run("aws", "--region", "us-east-1", "ecr", *args, "--output", "json"))


def validate_image(component, image, sha, marker_run=None):
    repository = f"{REGISTRY}/botlearn-ai/botcord-{component}"
    if not image.startswith(repository + "@") or not DIGEST.fullmatch(image.split("@")[-1]):
        raise ValueError("expected immutable component image in the fixed US registry")
    run("docker", "pull", image)
    inspected = json.loads(run("docker", "image", "inspect", image))[0]
    labels = inspected.get("Config", {}).get("Labels") or {}
    if (inspected.get("Architecture") != "arm64" or inspected.get("Os") != "linux"
            or image not in inspected.get("RepoDigests", [])
            or labels.get("org.opencontainers.image.revision") != sha):
        raise ValueError("candidate digest, ARM64 platform or source revision mismatch")
    if marker_run and (labels.get("org.opencontainers.image.source") != "https://github.com/botlearn-ai/botcord"
                       or labels.get("com.botcord.release.run-id") != marker_run):
        raise ValueError("candidate is not from this trusted application build")


def marker(environment, mode, sha, run_id):
    prefix = "ouraca-" if environment == "prod" else "ouraca-test-"
    return f"{prefix}{'release' if mode == 'normal' else 'rollback'}-{sha}-{run_id}"


def existing_tag(repository, tag):
    # Query all details so absent tags are distinct from AWS authorization failures.
    details = aws("describe-images", "--repository-name", repository)["imageDetails"]
    matches = [d["imageDigest"] for d in details if tag in d.get("imageTags", [])]
    if len(matches) > 1:
        raise ValueError("ambiguous candidate tag")
    return matches[0] if matches else None


def candidate(args):
    sha = run("git", "rev-parse", "HEAD")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("invalid source commit")
    run_id = os.environ["GITHUB_RUN_ID"]
    repository = f"botlearn-ai/botcord-{args.component}"
    image_repository = f"{REGISTRY}/{repository}"
    tag = marker(args.environment, args.mode, sha, run_id)
    record = None
    if args.record:
        if os.environ["GITHUB_RUN_ATTEMPT"] != "1" and not args.record.is_file():
            raise ValueError("rerun requires the original immutable candidate record")
        if args.record.exists():
            record = json.loads(args.record.read_text())
            if record.get("source_sha") != sha or record.get("marker") != tag:
                raise ValueError("candidate record does not match this frozen request")
            if args.image and args.image != record["image"]:
                raise ValueError("candidate record conflicts with the requested image")
            args.image = record["image"]
    digest = existing_tag(repository, tag)
    if record and digest != record["image"].split("@")[-1]:
        raise ValueError("immutable candidate marker drifted from its original run record")
    if digest:
        image = f"{image_repository}@{digest}"
        if args.image and args.image != image:
            raise ValueError("rerun cannot replace an immutable candidate")
    elif args.mode != "normal":
        image = args.image
        if not image:
            details = aws("describe-images", "--repository-name", repository)["imageDetails"]
            images = {d["imageDigest"] for d in details if any(
                re.fullmatch(rf"prod-{sha}-[1-9][0-9]*-[1-9][0-9]*", t)
                for t in d.get("imageTags", []))}
            if len(images) != 1:
                raise ValueError("historical source requires exactly one prod artifact or an explicit image")
            image = f"{image_repository}@{images.pop()}"
    else:
        tag_build = f"{args.environment}-{sha}-{run_id}-{os.environ['GITHUB_RUN_ATTEMPT']}"
        image_tag = f"{image_repository}:{tag_build}"
        contexts = {"frontend": ("frontend/Dockerfile", "frontend"),
                    "backend": ("backend/Dockerfile", "backend"),
                    "gateway-ingress": ("packages/gateway-ingress/Dockerfile", ".")}
        dockerfile, context = contexts[args.component]
        command = ["docker", "buildx", "build", "--platform", "linux/arm64", "--provenance=false",
                   "--push", "--label", f"org.opencontainers.image.revision={sha}",
                   "--label", "org.opencontainers.image.source=https://github.com/botlearn-ai/botcord",
                   "--label", f"com.botcord.release.run-id={run_id}", "-f", dockerfile, "-t", image_tag]
        if args.component == "frontend":
            app_url, hub_url = os.environ.get("NEXT_PUBLIC_APP_URL", ""), os.environ.get("NEXT_PUBLIC_HUB_BASE_URL", "")
            if args.environment == "prod" and (app_url != "https://www.botcord.chat" or hub_url != "https://api.botcord.chat"):
                raise ValueError("production public URLs must remain canonical")
            if args.environment == "test" and (not app_url.startswith("https://") or not hub_url.startswith("https://")
                    or app_url == "https://www.botcord.chat" or hub_url == "https://api.botcord.chat"):
                raise ValueError("test requires independent HTTPS preview URLs")
            for key in ("NEXT_PUBLIC_APP_URL", "NEXT_PUBLIC_HUB_BASE_URL", "NEXT_PUBLIC_SUPABASE_URL",
                        "NEXT_PUBLIC_SUPABASE_ANON_KEY"):
                if not os.environ.get(key):
                    raise ValueError(f"missing environment-specific public build variable: {key}")
            for key in ("NEXT_PUBLIC_APP_URL", "NEXT_PUBLIC_HUB_BASE_URL", "NEXT_PUBLIC_SUPABASE_URL",
                        "NEXT_PUBLIC_SUPABASE_ANON_KEY", "NEXT_PUBLIC_BETA_GATE_ENABLED", "NEXT_PUBLIC_GA_ID", "SHOW_MESSAGE_STATUS"):
                value = os.environ.get(key, "")
                if not value and key in ("NEXT_PUBLIC_BETA_GATE_ENABLED", "SHOW_MESSAGE_STATUS"):
                    value = "false" if key == "NEXT_PUBLIC_BETA_GATE_ENABLED" else "true"
                if key in ("NEXT_PUBLIC_BETA_GATE_ENABLED", "SHOW_MESSAGE_STATUS") and value not in ("true", "false"):
                    raise ValueError("public feature flags must be true or false")
                command.extend(["--build-arg", f"{key}={value}"])
        run(*command, context, timeout=1800)
        digest = existing_tag(repository, tag_build)
        if not digest:
            raise ValueError("pushed candidate is missing")
        image = f"{image_repository}@{digest}"
    validate_image(args.component, image, sha, run_id if args.mode == "normal" else None)
    digest = image.split("@")[1]
    if args.mode != "normal":
        # DevOps verifies historical prod provenance as well as architecture/revision.
        details = aws("describe-images", "--repository-name", repository,
                      "--image-ids", f"imageDigest={digest}")["imageDetails"]
        if not any(re.fullmatch(rf"prod-{sha}-[1-9][0-9]*-[1-9][0-9]*", t)
                   for t in details[0].get("imageTags", [])):
            raise ValueError("rollback requires original prod artifact provenance")
    if not existing_tag(repository, tag):
        manifest = aws("batch-get-image", "--repository-name", repository,
                       "--image-ids", f"imageDigest={digest}")["images"][0]["imageManifest"]
        aws("put-image", "--repository-name", repository, "--image-tag", tag, "--image-manifest", manifest)
    if args.record:
        args.record.parent.mkdir(parents=True, exist_ok=True)
        args.record.write_text(json.dumps(dict(source_sha=sha, marker=tag, image=image)) + "\n")
    print(f"Review {tag}: {image}", flush=True)
    print("Review workflow: https://github.com/readai-team/aibrary-devops/actions/workflows/"
          f"botcord-ouraca-release-pr.yml (environment={args.environment}, component={args.component}, candidate_tag={tag})", flush=True)
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        output.write(f"image={image}\ndigest={digest}\nsource_sha={sha}\n")


def verify_runtime(deployment, pods, image):
    spec = deployment["spec"]
    count = spec.get("replicas", 1)
    status = deployment.get("status", {})
    if count < 1 or status.get("observedGeneration", 0) < deployment["metadata"]["generation"]:
        return False
    if any(status.get(k, 0) != count for k in ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas")):
        return False
    containers = spec["template"]["spec"]["containers"]
    expected = [c["name"] for c in containers if c["image"] == image]
    if len(expected) != 1:
        return False
    live = [p for p in pods["items"] if not p["metadata"].get("deletionTimestamp")]
    if len(live) != count:
        return False
    for pod in live:
        statuses = [s for s in pod.get("status", {}).get("containerStatuses", []) if s["name"] == expected[0]]
        if len(statuses) != 1 or not statuses[0].get("ready") or not statuses[0].get("imageID", "").endswith("@" + image.split("@")[1]):
            return False
        if not any(c["name"] == expected[0] and c["image"] == image for c in pod["spec"]["containers"]):
            return False
    return True


def observe_runtime(environment, component):
    if environment not in ("prod", "test") or component not in COMPONENTS:
        raise ValueError("unregistered Ouraca observation target")
    with tempfile.TemporaryDirectory(prefix="botcord-ouraca-observer-") as directory:
        response = Path(directory) / "response.json"
        metadata = json.loads(run(
            "aws", "lambda", "invoke", "--region", "us-east-1",
            "--function-name", "botcord-ouraca-release-observer",
            "--cli-binary-format", "raw-in-base64-out",
            "--payload", json.dumps(dict(environment=environment, component=component)),
            str(response), "--output", "json"))
        if metadata.get("StatusCode") != 200 or metadata.get("FunctionError"):
            raise ValueError("Ouraca read-only observer failed")
        observed = json.loads(response.read_text())
        if (not isinstance(observed, dict)
                or set(observed) != {"source", "flux", "deployment", "pods"}
                or not all(isinstance(value, dict) for value in observed.values())):
            raise ValueError("invalid Ouraca read-only observer response")
        return observed


def wait(args):
    deadline = time.monotonic() + args.timeout
    namespace = f"botcord-{args.environment}"
    deployment = f"botcord-{args.component}"
    expected_owners = (namespace, f"{deployment}-{args.environment}")
    while time.monotonic() < deadline:
        observed = observe_runtime(args.environment, args.component)
        source = observed["source"]
        artifact = source.get("status", {}).get("artifact", {})
        git_revision = artifact.get("metadata", {}).get("org.opencontainers.image.revision", "")
        signed = source.get("spec", {}).get("verify", {}).get("provider") == "cosign"
        source_ready = any(c["type"] == "Ready" and c["status"] == "True" for c in source.get("status", {}).get("conditions", []))
        flux = observed["flux"]
        ready = any(c["type"] == "Ready" and c["status"] == "True" for c in flux.get("status", {}).get("conditions", []))
        if (signed and source_ready and source.get("status", {}).get("observedGeneration") == source["metadata"]["generation"]
                and re.fullmatch(r"main@sha1:[0-9a-f]{40}", git_revision)
                and ready and flux.get("status", {}).get("observedGeneration") == flux["metadata"]["generation"]
                and flux.get("status", {}).get("lastAppliedRevision") == artifact.get("revision")):
            dep = observed["deployment"]
            pods = observed["pods"]
            owner = dep["metadata"].get("labels", {})
            if (owner.get("kustomize.toolkit.fluxcd.io/name") in expected_owners
                    and owner.get("kustomize.toolkit.fluxcd.io/namespace") == "flux-system"
                    and verify_runtime(dep, pods, args.image)):
                print(f"Reviewed DevOps {git_revision}; signed Flux {artifact['revision']}; {namespace}/{deployment} ready at {args.image}")
                return
        print("Waiting for reviewed digest and healthy Flux/Pod imageIDs", flush=True)
        time.sleep(30)
    raise TimeoutError("review or Flux runtime verification did not complete")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("candidate", "wait"))
    parser.add_argument("--component", choices=COMPONENTS, required=True)
    parser.add_argument("--environment", choices=("prod", "test"), required=True)
    parser.add_argument("--mode", choices=("normal", "rollback", "redeploy"), default="normal")
    parser.add_argument("--image", default="")
    parser.add_argument("--record", type=Path)
    parser.add_argument("--timeout", type=int, default=7200)
    args = parser.parse_args()
    if os.environ.get("GITHUB_REF") != "refs/heads/main":
        raise ValueError("release control must run from reviewed main")
    if args.command == "candidate": candidate(args)
    else: wait(args)

if __name__ == "__main__":
    main()
