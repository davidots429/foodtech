"""One bounded ECS standardization pass using the reviewed task identity.

No Cognito, schedule, account deletion or infrastructure mutation. Raw SQS
references/results and SDK errors never leave this command's process output.
"""
from contextlib import contextmanager
import json
import os
import re
import signal
import sys
import time

import boto3
from botocore.config import Config

from .aws_flow import DynamoStandardizationWorker


def settings(env):
    if env.get('FOODTECH_STANDARDIZATION_RUNTIME_ENABLED') != 'true' or \
            env.get('FOODTECH_PRINCIPAL_PROVISIONING_ENABLED') != 'true' or \
            env.get('AWS_EXECUTION_ENV') != 'AWS_ECS_FARGATE':
        raise ValueError('explicit strict ECS runtime required')
    account, stage = env.get('FOODTECH_WORKER_ACCOUNT', ''), env.get('FOODTECH_WORKER_STAGE', '')
    if not re.fullmatch(r'[0-9]{12}', account) or not re.fullmatch(r'[a-z0-9-]{1,32}', stage):
        raise ValueError('invalid runtime project')
    expected = {
        'FOODTECH_DATA_TABLE': f'foodtech-data-flow-{stage}',
        'FOODTECH_COOKING_TABLE': f'foodtech-cooking-jobs-{stage}',
        'FOODTECH_AUTH_TABLE': f'foodtech-auth-sessions-{stage}',
        'FOODTECH_ORDERED_QUEUE_URL': f'https://sqs.ap-southeast-2.amazonaws.com/{account}/foodtech-ordered-{stage}.fifo',
        'FOODTECH_STANDARDIZATION_DLQ_URL': f'https://sqs.ap-southeast-2.amazonaws.com/{account}/foodtech-standardizationdlq-{stage}.fifo',
    }
    if any(env.get(name) != value for name, value in expected.items()):
        raise ValueError('runtime resources do not match reviewed project')
    role = re.fullmatch(r'arn:aws:iam::' + account + r':role/([A-Za-z0-9+=,.@_-]{1,64})',
                        env.get('FOODTECH_WORKER_TASK_ROLE_ARN', ''))
    if not role:
        raise ValueError('explicit reviewed task role required')
    seconds = int(env.get('FOODTECH_WORKER_MAX_SECONDS', '600'))
    if not 10 <= seconds <= 600:
        raise ValueError('invalid runtime deadline')
    return account, role[1], seconds


def measurement_limits(env):
    """Optional bounded measurement. No change to the default single pass."""
    messages = env.get('FOODTECH_WORKER_MEASUREMENT_MAX_MESSAGES')
    receives = env.get('FOODTECH_WORKER_MEASUREMENT_MAX_RECEIVES')
    if messages is None and receives is None:
        return None
    for value in (messages, receives):
        if not isinstance(value, str) or not re.fullmatch(r'[1-9][0-9]{0,2}', value):
            raise ValueError('explicit limits required for measurement')
    total, polls = int(messages), int(receives)
    if not 1 <= total <= 600 or not 1 <= polls <= 120 or total > polls * 10:
        raise ValueError('measurement limits out of range')
    return total, polls


def _checked_count(results, allowed):
    if not isinstance(results, list) or len(results) > allowed or any(not isinstance(x, dict) for x in results):
        raise ValueError('invalid bounded processing result')
    return len(results)


def _p95(values):
    # Nearest rank. Empty and missing timestamps are not reported as zero.
    return sorted(values)[(95 * len(values) + 99) // 100 - 1] if values else None


def measure_pass(worker, message_cap, receive_cap):
    timings = {'queue_to_receive_ms': [], 'wait_after_receive_ms': [],
               'processing_ms': [], 'acknowledge_ms': [], 'enqueue_to_acknowledge_ms': []}
    missing_clock = 0

    def observe(*, queue_to_receive_ms, wait_after_receive_ns, processing_ns, acknowledge_ns):
        nonlocal missing_clock
        if queue_to_receive_ms is None:
            missing_clock += 1
        else:
            timings['queue_to_receive_ms'].append(queue_to_receive_ms)
            combined_ms = (wait_after_receive_ns + processing_ns + acknowledge_ns) / 1_000_000
            timings['enqueue_to_acknowledge_ms'].append(round(queue_to_receive_ms + combined_ms, 3))
        for name, value in (('wait_after_receive_ms', wait_after_receive_ns),
                            ('processing_ms', processing_ns), ('acknowledge_ms', acknowledge_ns)):
            timings[name].append(round(value / 1_000_000, 3))

    started_ns = time.monotonic_ns()
    count = idle = 0
    reason = 'RECEIVE_LIMIT'
    for receives in range(1, receive_cap + 1):
        wanted = min(10, message_cap - count)
        observed = len(timings['processing_ms'])
        received = _checked_count(worker.run_once(wanted, observe=observe), wanted)
        if len(timings['processing_ms']) - observed != received:
            raise ValueError('incomplete timing observations')
        count += received
        idle = 0 if received else idle + 1
        if count == message_cap:
            reason = 'MESSAGE_LIMIT'
            break
        if idle == 3:
            reason = 'IDLE'
            break
    return {'schema': 2, 'messages_processed': count, 'receive_calls': receives,
            'stop_reason': reason, 'pass_finished': True,
            'measurement_elapsed_ms': round((time.monotonic_ns() - started_ns) / 1_000_000, 3),
            'queue_clock_samples_missing': missing_clock,
            'p95': {name: _p95(values) for name, values in timings.items()}}


@contextmanager
def deadline(seconds):
    def expire(*_):
        raise TimeoutError('bounded worker deadline')
    prior = signal.signal(signal.SIGALRM, expire)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, prior)


def configured_worker(account, role_name):
    session = boto3.Session(region_name='ap-southeast-2')
    credentials = session.get_credentials()
    if credentials is None or credentials.method != 'container-role':
        raise ValueError('ECS task credentials required')
    config = Config(retries={'mode': 'standard', 'total_max_attempts': 2},
                    connect_timeout=5, read_timeout=15, ignore_configured_endpoint_urls=True)
    identity = session.client('sts', config=config).get_caller_identity()
    expected = rf'arn:aws:sts::{account}:assumed-role/{re.escape(role_name)}/[A-Za-z0-9+=,.@_-]{{2,64}}'
    if identity.get('Account') != account or not re.fullmatch(expected, identity.get('Arn', '')):
        raise ValueError('unexpected ECS task identity')
    return DynamoStandardizationWorker(os.environ['FOODTECH_DATA_TABLE'],
        os.environ['FOODTECH_ORDERED_QUEUE_URL'], os.environ['FOODTECH_STANDARDIZATION_DLQ_URL'],
        aws_session=session, aws_config=config)


def main():
    try:
        account, role, seconds = settings(os.environ)
        limits = measurement_limits(os.environ)
    except (TypeError, ValueError):
        print('Explicit valid standardization runtime configuration is required.', file=sys.stderr)
        return 2
    try:
        with deadline(seconds):
            worker = configured_worker(account, role)
            if limits is None:
                count = _checked_count(worker.run_once(), 10)
                report = {'schema': 1, 'messages_processed': count, 'pass_finished': True}
            else:
                report = measure_pass(worker, *limits)
    except Exception:
        print('Standardization pass failed; reconcile durable records before retrying.', file=sys.stderr)
        return 1
    # Only aggregate metrics; references, normalized values and receipt handles stay private.
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
