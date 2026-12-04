"""Metadata gates for manual publishing of the three Foodtech performance probes."""
import argparse
import json
import os
from pathlib import Path
import re

import maintenance_publish as common

WORKFLOW = common.REPOSITORY + "/.github/workflows/publish-combined-performance.yml@refs/heads/main"
TARGETS = {
    "trial-mock": ("foodtech/mock-dev", "foodtech-mock-publish-dev"),
    "trial-python": ("foodtech/maintenance-dev", "foodtech-maintenance-publish-dev"),
    "trial-browser": ("foodtech/maintenance-dev", "foodtech-maintenance-publish-dev"),
}


def target(env):
    sha = common.context(env)
    if env.get("GITHUB_WORKFLOW_REF") != WORKFLOW or env.get("EXPECTED_SOURCE_SHA") != sha:
        raise ValueError("explicit source on trusted main workflow required")
    kind = env["PERFORMANCE_TARGET"]
    repository, role_name = TARGETS[kind]
    account = env["PUBLISH_ACCOUNT_ID"]
    if not re.fullmatch(r"[0-9]{12}", account):
        raise ValueError("configured AWS account required")
    if env.get("PUBLISH_ROLE_ARN") != f"arn:aws:iam::{account}:role/{role_name}":
        raise ValueError("target requires the existing repository-scoped publishing role")
    corpus = env["EXPECTED_WORKLOAD_SHA256"]
    if not re.fullmatch(r"[0-9a-f]{64}", corpus):
        raise ValueError("exact synthetic corpus hash required")
    registry = f"{account}.dkr.ecr.{common.REGION}.amazonaws.com"
    tag = f"sdf-{kind[6:]}-sha-{sha}-run-{env['GITHUB_RUN_ID']}-{env['GITHUB_RUN_ATTEMPT']}"
    return {
        "source_sha": sha, "workload_sha256": corpus, "target": kind, "account": account,
        "registry": registry, "repository_name": repository, "repository": f"{registry}/{repository}",
        "tag": tag, "platform": "linux/amd64",
    }


def verify_repository(t, response):
    repos = response["repositories"]
    if len(repos) != 1:
        raise ValueError("one ECR publication target required")
    r = repos[0]
    if (r.get("registryId"), r.get("repositoryName"), r.get("repositoryUri"), r.get("repositoryArn")) != (
        t["account"], t["repository_name"], t["repository"],
        f"arn:aws:ecr:{common.REGION}:{t['account']}:repository/{t['repository_name']}",
    ) or r.get("imageTagMutability") != "IMMUTABLE" or r.get("imageScanningConfiguration", {}).get("scanOnPush") is not True:
        raise ValueError("unexpected ECR repository or repository configuration")


def receipt(t, response):
    entries = response["imageDetails"]
    if len(entries) != 1:
        raise ValueError("one pushed image required")
    e = entries[0]
    digest, size = e.get("imageDigest", ""), e.get("imageSizeInBytes")
    if (e.get("registryId") != t["account"] or e.get("repositoryName") != t["repository_name"]
        or t["tag"] not in e.get("imageTags", []) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
        or type(size) is not int or size <= 0):
        raise ValueError("invalid ECR image readback")
    return {k: t[k] for k in ("source_sha", "target", "workload_sha256", "platform", "tag")} | {
        "image_uri": f"{t['repository']}@{digest}", "digest": digest, "compressed_bytes": size,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=("inspect", "target", "repository", "receipt"))
    p.add_argument("--input", type=Path)
    p.add_argument("--output", type=Path)
    args = p.parse_args()
    try:
        if args.mode == "inspect":
            result = common.inspect_claims(common.fetch_token(os.environ), os.environ, expected_workflow=WORKFLOW)
        else:
            result = target(os.environ)
            if args.mode == "repository":
                verify_repository(result, json.loads(args.input.read_text()))
                result = None
            elif args.mode == "receipt":
                result = receipt(result, json.loads(args.input.read_text()))
            else:
                with Path(os.environ["GITHUB_OUTPUT"]).open("a") as out:
                    for k, v in result.items():
                        print(f"{k}={v}", file=out)
        if args.output:
            args.output.write_text(json.dumps(result, indent=2) + "\n")
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        p.exit(1, "Performance probe publication metadata check failed.\n")


if __name__ == "__main__":
    main()
