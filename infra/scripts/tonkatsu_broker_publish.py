"""Public metadata for manual main-only private image publishing."""
import argparse
import json
import os
from pathlib import Path
import re

import maintenance_publish as common

def workload(service):
    if service in ("customer-web", "admin-web", "credential-registration"):
        return service
    if service == "business-api":
        return "claim-business-api"
    if service == "withdrawal":
        return "withdrawal-gateway"
    if service not in ("broker", "gateway", "ollama"):
        raise ValueError("unknown private publishing service")
    return f"tonkatsu-{service}"


def workflow(service):
    return common.REPOSITORY + f"/.github/workflows/publish-{workload(service)}-image.yml@refs/heads/main"


WORKFLOW = workflow("broker")


def target(env, *, service="broker"):
    image_workload = workload(service)
    sha = common.context(env)
    if env.get("EXPECTED_SOURCE_SHA") != sha:
        raise ValueError("source commit differs from the reviewed commit")
    role = re.fullmatch(rf'arn:aws:iam::([0-9]{{12}}):role/foodtech-{image_workload}-publish-dev', env.get('PUBLISH_ROLE_ARN', ''))
    if not role or role[1] != env.get('PUBLISH_ACCOUNT_ID'):
        raise ValueError('reviewed publishing identity required')
    registry = role[1] + '.dkr.ecr.ap-southeast-2.amazonaws.com'
    private_names = {"withdrawal": "foodtech/ai-gateway", "business-api": "foodtech/business-api",
                     "credential-registration": "foodtech/credential-registration"}
    name = private_names.get(service, f"foodtech/{image_workload}-dev")
    return {'account': role[1], 'registry': registry, 'repository_name': name,
        'repository': registry + "/" + name, 'workload': image_workload,
        'tag': f'sha-{sha}-run-{env["GITHUB_RUN_ID"]}-{env["GITHUB_RUN_ATTEMPT"]}'}


def manifest(env, digest, *, service="broker"):
    values = target(env, service=service)
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
        raise ValueError('invalid registry digest')
    return {'schema': 1, 'workload': values['workload'], 'source_sha': common.context(env),
        'image_uri': values['repository'] + '@' + digest, 'image_tag': values['tag'], 'digest': digest,
        'platform': 'linux/amd64', 'workflow_run_id': env['GITHUB_RUN_ID'], 'workflow_attempt': env['GITHUB_RUN_ATTEMPT']}


def verify_repository(env, document, *, service="broker"):
    """Reject an unexpected repository or mutable destination before Docker login."""
    values = target(env, service=service)
    repositories = document.get('repositories', [])
    if len(repositories) != 1:
        raise ValueError('one reviewed repository required')
    repository = repositories[0]
    if repository.get('registryId') != values['account'] or \
            repository.get('repositoryName') != values['repository_name'] or \
            repository.get('repositoryUri') != values['repository'] or \
            repository.get('repositoryArn') != f'arn:aws:ecr:ap-southeast-2:{values["account"]}:repository/{values["repository_name"]}' or \
            repository.get('imageTagMutability') != 'IMMUTABLE' or \
            repository.get('encryptionConfiguration', {}).get('encryptionType') != 'AES256' or \
            repository.get('imageScanningConfiguration', {}).get('scanOnPush') is not True:
        raise ValueError('destination settings differ from reviewed contract')
    return {'repository_verified': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['inspect', 'target', 'verify-repository', 'manifest'])
    parser.add_argument('--service', choices=['broker', 'gateway', 'ollama', 'withdrawal', 'business-api',
                        'customer-web', 'admin-web', 'credential-registration'], default='broker')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--input', type=Path)
    options = parser.parse_args()
    try:
        if options.mode == 'inspect':
            values = common.inspect_claims(common.fetch_token(os.environ), os.environ, expected_workflow=workflow(options.service))
            values['inspection_only'] = True
        elif options.mode == 'target':
            values = target(os.environ, service=options.service)
        elif options.mode == 'verify-repository':
            if options.input is None:
                raise ValueError('repository metadata input required')
            values = verify_repository(os.environ, json.loads(options.input.read_text()), service=options.service)
        else:
            values = manifest(os.environ, os.environ.get('IMAGE_DIGEST', ''), service=options.service)
        if options.output:
            options.output.write_text(json.dumps(values, indent=2) + '\n')
        if options.mode == 'target':
            with Path(os.environ['GITHUB_OUTPUT']).open('a') as stream:
                for key, value in values.items():
                    stream.write(f'{key}={value}\n')
        print(json.dumps(values, sort_keys=True))
        return 0
    except Exception:
        print('Tonkatsu publishing metadata check failed; credential and token values were not printed.')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
