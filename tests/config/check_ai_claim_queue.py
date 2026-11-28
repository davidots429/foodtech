"""Verify synthesized retention, encryption and dead-letter boundaries."""

import json
import sys
from pathlib import Path


def verify(template):
    resources = template['Resources']
    queues = {resource['Properties']['QueueName']: (name, resource['Properties'])
              for name, resource in resources.items() if resource['Type'] == 'AWS::SQS::Queue'}
    queue_id, queue = queues['foodtech-ai-claims-dev']
    dead_id, dead = queues['foodtech-ai-claims-dlq-dev']
    assert len(queues) == 2
    assert queue['RedrivePolicy'] == {'deadLetterTargetArn': {'Fn::GetAtt': [dead_id, 'Arn']}, 'maxReceiveCount': 3}
    assert queue['SqsManagedSseEnabled'] is dead['SqsManagedSseEnabled'] is True
    assert dead['RedriveAllowPolicy'] == {
        'redrivePermission': 'byQueue',
        'sourceQueueArns': [{'Fn::Join': ['', ['arn:', {'Ref': 'AWS::Partition'},
                                              ':sqs:ap-southeast-2:123456789012:foodtech-ai-claims-dev']]}],
    }
    assert queue['VisibilityTimeout'] == {'Ref': 'VisibilityTimeoutSeconds'}
    assert 'Default' not in template['Parameters']['VisibilityTimeoutSeconds']
    assert dead['MessageRetentionPeriod'] > queue['MessageRetentionPeriod']
    protected = {resource['Properties']['Queues'][0]['Ref'] for resource in resources.values()
                 if resource['Type'] == 'AWS::SQS::QueuePolicy'
                 and resource['Properties']['PolicyDocument']['Statement'][0]['Condition']
                 == {'Bool': {'aws:SecureTransport': 'false'}}}
    assert protected == {queue_id, dead_id}

    table, = [resource['Properties'] for resource in resources.values() if resource['Type'] == 'AWS::DynamoDB::Table']
    assert table['TableName'] == 'foodtech-ai-claims-dev'
    assert table['TimeToLiveSpecification'] == {'AttributeName': 'expires_at', 'Enabled': True}
    assert table['PointInTimeRecoverySpecification'] == {'PointInTimeRecoveryEnabled': False}
    assert table['SSESpecification'] == {'SSEEnabled': True}
    index, = table['GlobalSecondaryIndexes']
    assert index['IndexName'] == 'claim-expiry'
    assert index['KeySchema'] == [{'AttributeName': 'expiry_bucket', 'KeyType': 'HASH'},
                                  {'AttributeName': 'expires_at', 'KeyType': 'RANGE'}]
    assert index['Projection'] == {'ProjectionType': 'INCLUDE', 'NonKeyAttributes': ['attempt_id', 'tenant_pseudonym']}
    keys = {name: resource for name, resource in resources.items() if resource['Type'] == 'AWS::KMS::Key'}
    outputs = template['Outputs']
    envelope_id, envelope_attr = outputs['ClaimEnvelopeKeyArn']['Value']['Fn::GetAtt']
    hmac_id, hmac_attr = outputs['ClaimPseudonymKeyArn']['Value']['Fn::GetAtt']
    assert len(keys) == 2 and envelope_id != hmac_id and envelope_attr == hmac_attr == 'Arn'
    envelope, hmac = keys[envelope_id]['Properties'], keys[hmac_id]['Properties']
    assert envelope.get('KeySpec', 'SYMMETRIC_DEFAULT') == 'SYMMETRIC_DEFAULT'
    assert envelope['EnableKeyRotation'] is True
    assert hmac['KeySpec'] == 'HMAC_256' and hmac['KeyUsage'] == 'GENERATE_VERIFY_MAC'
    assert not hmac.get('EnableKeyRotation', False)
    assert keys[envelope_id]['DeletionPolicy'] == keys[hmac_id]['DeletionPolicy'] == 'Retain'
    assert not any(resource['Type'].startswith(('AWS::IAM::', 'AWS::ECS::')) for resource in resources.values())


if __name__ == '__main__':
    verify(json.loads(Path(sys.argv[1]).read_text()))
