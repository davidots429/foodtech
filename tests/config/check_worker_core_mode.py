from fnmatch import fnmatchcase
import json
import sys
from pathlib import Path


def main(path):
    template = json.loads(Path(path).read_text())
    resources = template['Resources'].values()
    assert all(r['Type'] in {'AWS::DynamoDB::Table', 'AWS::SQS::Queue', 'AWS::SQS::QueuePolicy',
        'AWS::IAM::Role', 'AWS::IAM::Policy', 'AWS::CDK::Metadata'} for r in resources)
    role, = [r for r in resources if r['Type'] == 'AWS::IAM::Role']
    assert 'standardization' in role['Properties']['Description']
    assert 'IngestionDlqBucketName' not in template['Outputs']
    assert 'CollectionAdapterTaskRoleArn' not in template['Outputs']
    assert 'StandardizationWorkerTaskRoleArn' in template['Outputs']
    assert len([r for r in resources if r['Type'] == 'AWS::DynamoDB::Table']) == 1
    assert len([r for r in resources if r['Type'] == 'AWS::SQS::Queue']) == 3
    policy, = [r['Properties']['PolicyDocument'] for r in resources if r['Type'] == 'AWS::IAM::Policy']
    def resource_strings(statement):
        values = statement["Resource"]
        if not isinstance(values, list):
            values = [values]
        return [json.dumps(value, sort_keys=True) for value in values]

    cooking, = [s for s in policy["Statement"] if any(
        "table/foodtech-cooking-jobs-dev" in r for r in resource_strings(s))]
    assert cooking["Effect"] == "Allow"
    assert set(cooking["Action"]) == {"dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem", "dynamodb:ConditionCheckItem"}
    assert len(resource_strings(cooking)) == 1 and "/index/" not in resource_strings(cooking)[0]
    condition = cooking["Condition"]
    key = "dynamodb:LeadingKeys"
    assert set(condition) == {"ForAllValues:StringLike", "ForAllValues:StringNotLike", "Null"}
    assert condition["Null"] == {key: "false"}
    allow = condition["ForAllValues:StringLike"][key]
    reject = condition["ForAllValues:StringNotLike"][key]
    assert set(allow) == {"STREAM#*", "SCOPE#USER#*#JOB#*", "SCOPE#USER#*#JOBS", "SCOPE#USER#*#AGGREGATE#*"}
    assert set(reject) == {"SCOPE#USER#*#COMBI_MEAL#*", "SCOPE#USER#*#COMBI_MEALS*", "SCOPE#USER#*#MEAL_AGGREGATE*"}

    def permitted(*keys):
        return bool(keys) and all(any(fnmatchcase(key, pattern) for pattern in allow)
            and all(not fnmatchcase(key, pattern) for pattern in reject) for key in keys)

    job = "SCOPE#USER#customer-a#JOB#3c2a"
    history = "SCOPE#USER#customer-a#JOBS"
    assert permitted("STREAM#source|device|batch", job, history, "SCOPE#USER#customer-a#AGGREGATE#group")
    assert not permitted()
    for key in ("SCOPE#USER#customer-a#COMBI_MEALS", "SCOPE#USER#customer-a#COMBI_MEAL#meal",
        "SCOPE#USER#customer-a#COMBI_MEAL#meal#LIVE", "SCOPE#USER#customer-a#COMBI_MEAL#meal#SOURCE",
        "SCOPE#USER#customer-a#MEAL_AGGREGATE#group", "SCOPE#USER#customer-a#COMBI_MEAL#meal#JOB#lookalike",
        "SCOPE#USER#customer-a#MEAL_AGGREGATE#group#AGGREGATE#lookalike", "USER#customer-a"):
        assert not permitted(key) and not permitted(job, key)

    auth, = [s for s in policy['Statement'] if 'foodtech-auth-sessions-dev' in json.dumps(s['Resource'])]
    assert auth['Action'] == 'dynamodb:ConditionCheckItem'
    assert auth['Condition'] == {
        'ForAllValues:StringLike': {'dynamodb:LeadingKeys': ['USER#*']},
        'Null': {'dynamodb:LeadingKeys': 'false'},
        'StringEqualsIfExists': {'dynamodb:ReturnValues': 'NONE'}}



if __name__ == '__main__':
    main(sys.argv[1])
