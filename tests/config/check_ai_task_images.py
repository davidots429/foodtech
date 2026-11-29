"""Synthesize both AI tasks; reject tags and invalid digest/repository inputs."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from check_ai_principal_mode import main as check_principal_mode

ROOT = Path(__file__).resolve().parents[2]
DIGESTS = {'registrationImage': 'sha256:' + 'a' * 64, 'gatewayImage': 'sha256:' + 'b' * 64}
CONTEXT = {
    'provisionCredentialVault': 'true', 'provisionAiServiceTasks': 'true',
    'credentialKeyPeriod': '2026-11', 'credentialHmacVersion': 'synthetic-v1',
    'registrationImageRepository': 'foodtech/credential-registration',
    'gatewayImageRepository': 'foodtech/ai-gateway',
    'registrationTlsSecretArn': 'arn:aws:secretsmanager:ap-southeast-2:123456789012:secret:synthetic-registration-aaaaaa',
    'gatewayTlsSecretArn': 'arn:aws:secretsmanager:ap-southeast-2:123456789012:secret:synthetic-gateway-bbbbbb',
    **{name + 'Digest': value for name, value in DIGESTS.items()},
}


def synth(output, changes, *, stack="FoodtechAiServiceTasks-dev", baseline=CONTEXT):
    context = {**baseline, **changes}
    command = [str(ROOT / 'node_modules/.bin/cdk'), '--app', 'node --import tsx bin/app.ts',
               'synth', stack, '--strict', '--no-lookups', '--output', str(output)]
    for key, value in context.items():
        if value is not None:
            command.extend(['-c', f'{key}={value}'])
    return subprocess.run(command, cwd=ROOT / 'infra/cdk', capture_output=True, text=True,
                          env={**os.environ, 'CDK_DEFAULT_ACCOUNT': '123456789012'}, timeout=90)


def task_policy(template, role_arn):
    role, _ = role_arn['Fn::GetAtt']
    policy, = [resource['Properties']['PolicyDocument']['Statement'] for resource in template['Resources'].values()
               if resource['Type'] == 'AWS::IAM::Policy' and {'Ref': role} in resource['Properties']['Roles']]
    return policy


def check_standalone_intake(output, previous_environment, previous_policy):
    stack = 'FoodtechAiClaimIntakeTask-dev'
    result = synth(output, {'provisionAiClaimIntakeTask': 'true'}, stack=stack, baseline={})
    assert result.returncode == 0, result.stderr
    assert {path.name for path in output.glob('*.template.json')} == {'FoodtechAuthSessions-dev.template.json', f'{stack}.template.json'}
    template = json.loads((output / f'{stack}.template.json').read_text())
    resources = list(template['Resources'].values())
    assert sorted(item['Type'] for item in resources if item['Type'] != 'AWS::CDK::Metadata') == [
        'AWS::ECS::TaskDefinition', 'AWS::IAM::Policy', 'AWS::IAM::Policy', 'AWS::IAM::Role',
        'AWS::IAM::Role', 'AWS::Logs::LogGroup',
    ]
    definition, = [item['Properties'] for item in resources if item['Type'] == 'AWS::ECS::TaskDefinition']
    assert definition['Family'] == 'foodtech-ai-claim-intake-dev'
    assert definition['NetworkMode'] == 'awsvpc' and definition['RequiresCompatibilities'] == ['FARGATE']
    assert definition['TaskRoleArn'] != definition['ExecutionRoleArn']
    app, = definition['ContainerDefinitions']
    assert app['Image'] == {'Ref': 'IntakeImageUri'}
    assert app['User'] == '10001:10001' and app['ReadonlyRootFilesystem'] and not app['Privileged']
    assert app['LinuxParameters'] == {'Capabilities': {'Drop': ['ALL']}}
    assert app['PortMappings'] == [{'ContainerPort': 8443, 'Protocol': 'tcp'}]
    assert app['MountPoints'] == [{'SourceVolume': 'tls', 'ContainerPath': '/run/foodtech-tls', 'ReadOnly': False}]
    assert {item['Name']: item['Value'] for item in app['Environment']} == {
        **previous_environment, 'TMPDIR': '/run/foodtech-tls', 'PYTHONDONTWRITEBYTECODE': '1',
    }
    assert task_policy(template, definition['TaskRoleArn']) == previous_policy
    tls_secret, tls_version, tls_key = ({'Ref': name} for name in (
        'IntakeTlsBundleArn', 'IntakeTlsVersion', 'IntakeTlsKeyArn'))
    assert app['Secrets'] == [
        {'Name': name, 'ValueFrom': {'Fn::Join': ['', [tls_secret, f':{field}::', tls_version]]}}
        for name, field in {
            'FOODTECH_TLS_SERVER_CERT_PEM': 'server_cert_pem',
            'FOODTECH_TLS_SERVER_KEY_PEM': 'server_key_pem',
            'FOODTECH_TLS_BUSINESS_CA_PEM': 'business_ca_pem',
        }.items()
    ]
    actions = {action: statement for statement in task_policy(template, definition['ExecutionRoleArn'])
               for action in (statement['Action'] if isinstance(statement['Action'], list) else [statement['Action']])}
    assert set(actions) == {
        'kms:Decrypt', 'secretsmanager:GetSecretValue', 'ecr:GetAuthorizationToken', 'ecr:BatchGetImage',
        'ecr:BatchCheckLayerAvailability', 'ecr:GetDownloadUrlForLayer', 'logs:CreateLogStream', 'logs:PutLogEvents',
    }
    assert actions['secretsmanager:GetSecretValue']['Resource'] == tls_secret
    assert actions['kms:Decrypt']['Resource'] == tls_key
    assert actions['kms:Decrypt']['Condition']['StringEquals'] == {
        'aws:RequestedRegion': 'ap-southeast-2', 'kms:ViaService': 'secretsmanager.ap-southeast-2.amazonaws.com',
        'kms:EncryptionContext:SecretARN': tls_secret,
    }
    assert actions['logs:PutLogEvents']['Resource'].endswith('/foodtech/dev/aiclaimintake:log-stream:app/App/*')
    patterns = template['Parameters']
    image = '123456789012.dkr.ecr.ap-southeast-2.amazonaws.com/foodtech/ai-gateway'
    for name, accepted, rejected in (
        ('IntakeImageUri', f'{image}@sha256:' + 'a' * 64, image + ':latest'),
        ('IntakeTlsVersion', '11111111-1111-4111-8111-111111111111', 'AWSCURRENT'),
        ('IntakeTlsBundleArn',
         'arn:aws:secretsmanager:ap-southeast-2:123456789012:secret:foodtech/ai-claim-intake-dev/tls-cccccc',
         'arn:aws:secretsmanager:ap-southeast-2:123456789012:secret:foodtech/ai-claim-business-api-dev/tls-cccccc'),
    ):
        assert 'Default' not in patterns[name]
        assert re.fullmatch(patterns[name]['AllowedPattern'], accepted)
        assert not re.fullmatch(patterns[name]['AllowedPattern'], rejected)
    assert len(template['Rules']['SeparateIntakeTlsKey']['Assertions']) == 2


def check_claim_intake(output):
    secret = 'arn:aws:secretsmanager:ap-southeast-2:123456789012:secret:foodtech/ai-claim-intake-dev/tls-cccccc'
    kms = 'arn:aws:kms:ap-southeast-2:123456789012:key/11111111-1111-1111-1111-111111111111'
    version = '11111111-1111-4111-8111-111111111111'
    changes = {'provisionAiClaimIntakeTask': 'true', 'claimIntakeTlsSecretArn': secret,
               'claimIntakeTlsKeyArn': kms, 'claimIntakeTlsVersion': version}
    result = synth(output, changes)
    assert result.returncode == 0, result.stderr
    template = json.loads((output / 'FoodtechAiServiceTasks-dev.template.json').read_text())
    tasks = [item['Properties'] for item in template['Resources'].values()
             if item['Type'] == 'AWS::ECS::TaskDefinition']
    assert len(tasks) == 3
    environment = lambda task: {value['Name']: value['Value']
                                for value in task['ContainerDefinitions'][0]['Environment']}
    intake, = [task for task in tasks if environment(task).get('FOODTECH_AI_CLAIM_INTAKE_ONLY') == 'true']
    gateway, = [task for task in tasks if environment(task)['FOODTECH_SERVICE'] == 'ai-gateway' and task != intake]
    assert environment(gateway)['FOODTECH_EXTERNAL_EXECUTION_ENABLED'] == 'false'
    assert intake['Family'] == 'foodtech-ai-claim-intake-dev'
    health = intake['ContainerDefinitions'][0]['HealthCheck']
    assert "127.0.0.1" in health['Command'][-1] and "8443" in health['Command'][-1]
    values = environment(intake)
    assert values['FOODTECH_EXTERNAL_EXECUTION_ENABLED'] == values['FOODTECH_AI_CLAIM_ENABLED'] == 'true'
    assert values['FOODTECH_AI_CLAIM_QUEUE_URL'].endswith('/foodtech-ai-claims-dev')
    assert values['FOODTECH_AI_CLAIM_ENVELOPE_KEY_ARN'] == {'Ref': 'ClaimIntakeEnvelopeKeyArn'}
    assert values['FOODTECH_AI_CLAIM_PSEUDONYM_KEY_ARN'] == {'Ref': 'ClaimIntakePseudonymKeyArn'}
    assert 'FOODTECH_CREDENTIAL_VAULT_TABLE' not in values and 'FOODTECH_CREDENTIAL_KMS_KEY_ARNS' not in values
    assert intake['ContainerDefinitions'][0]['Image'] == gateway['ContainerDefinitions'][0]['Image']
    assert {item['ValueFrom'] for item in intake['ContainerDefinitions'][0]['Secrets']} == {
        f'{secret}:{key}::{version}' for key in ('server_cert_pem', 'server_key_pem', 'business_ca_pem')}
    execution_role, _ = intake['ExecutionRoleArn']['Fn::GetAtt']
    decryption, = [statement for resource in template['Resources'].values()
                   if resource['Type'] == 'AWS::IAM::Policy' and {'Ref': execution_role} in resource['Properties']['Roles']
                   for statement in resource['Properties']['PolicyDocument']['Statement'] if statement['Action'] == 'kms:Decrypt']
    assert decryption['Resource'] == kms
    assert decryption['Condition']['StringEquals'] == {
        'kms:ViaService': 'secretsmanager.ap-southeast-2.amazonaws.com', 'kms:EncryptionContext:SecretARN': secret}
    policy = task_policy(template, intake['TaskRoleArn'])
    actions = {action for item in policy for action in (
        item['Action'] if isinstance(item['Action'], list) else [item['Action']])}
    assert actions == {'sqs:SendMessage', 'kms:GenerateMac', 'kms:GenerateDataKey', 'dynamodb:GetItem',
                       'dynamodb:PutItem', 'dynamodb:UpdateItem', 'dynamodb:DeleteItem', 'dynamodb:ConditionCheckItem'}
    assert all('credential-vault' not in json.dumps(item['Resource']) and item['Resource'] != '*' for item in policy)
    assert not any(item['Type'] in {'AWS::ECS::Service', 'AWS::Events::Rule'} for item in template['Resources'].values())
    result = synth(output / 'tls-reuse', {**changes, 'claimIntakeTlsSecretArn': CONTEXT['gatewayTlsSecretArn']})
    assert result.returncode != 0 and 'separate TLS material' in result.stderr
    result = synth(output / 'unversioned-intake', {**changes, 'claimIntakeTlsVersion': 'AWSCURRENT'})
    assert result.returncode != 0 and 'exact version' in result.stderr
    check_standalone_intake(output / 'standalone', values, policy)


def main():
    with tempfile.TemporaryDirectory(prefix='foodtech-ai-task-image-') as temp:
        for mode in ('false', 'true'):
            output = Path(temp) / mode
            result = synth(output, {'principalProvisioningEnabled': mode})
            assert result.returncode == 0, result.stderr
            path = output / 'FoodtechAiServiceTasks-dev.template.json'
            check_principal_mode(path, mode)
            template = json.loads(path.read_text())
            tasks = [r['Properties'] for r in template['Resources'].values() if r['Type'] == 'AWS::ECS::TaskDefinition']
            assert len(tasks) == 2
            found = {}
            for task in tasks:
                container, = task['ContainerDefinitions']
                service = next(e['Value'] for e in container['Environment'] if e['Name'] == 'FOODTECH_SERVICE')
                found[service] = container['Image']
            assert found == {service: {'Fn::Join': ['', [
                '123456789012.dkr.ecr.ap-southeast-2.', {'Ref': 'AWS::URLSuffix'},
                '/foodtech/' + service + '@' + DIGESTS[name]]]} for service, name in (
                    ('credential-registration', 'registrationImage'), ('ai-gateway', 'gatewayImage'))}
        for name in DIGESTS:
            for label, changes, error in (
                ('tag', {name + 'Tag': 'synthetic-test'}, name + 'Tag is not supported'),
                ('missing', {name + 'Digest': None}, name + 'Digest context is required'),
                ('latest', {name + 'Digest': 'latest'}, 'immutable sha256 digest'),
                ('short', {name + 'Digest': 'sha256:' + 'a' * 63}, 'immutable sha256 digest'),
                ('uppercase', {name + 'Digest': 'sha256:' + 'A' * 64}, 'immutable sha256 digest'),
                ('uri', {name + 'Repository': '123456789012.dkr.ecr.ap-southeast-2.amazonaws.com/foodtech/ai'}, 'repository name'),
                ('fips-uri', {name + 'Repository': '123456789012.dkr.ecr-fips.ap-southeast-2.amazonaws.com/foodtech/ai'}, 'repository name'),
                ('public-uri', {name + 'Repository': 'public.ecr.aws/synthetic/ai'}, 'repository name'),
            ):
                result = synth(Path(temp) / (name + label), changes)
                assert result.returncode != 0 and error in result.stderr, (name, label, result.stderr)
        check_claim_intake(Path(temp) / 'claim-intake')
    print('AI task digest and dedicated Claim Check intake contracts verified.')


if __name__ == '__main__':
    main()
