#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../../infra/cdk"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
export CDK_DEFAULT_ACCOUNT=123456789012
scope=(
  -c s3RecoverySourceBucket=foodtech-synthetic-source-dev
  -c s3RecoveryRestoredBucket=foodtech-synthetic-restore-dev
  -c s3RecoveryObjectPrefix=sample/history/
  -c s3RecoveryVerificationSetId=6a3302b5-e5a3-4c36-8d4e-635a7ed9676c
  -c s3RecoveryAttemptId=6a3302b5-e5a3-4c36-8d4e-635a7ed9676d
  -c s3RecoveryRestoreAt=2026-11-29T00:01:04Z
  -c "s3RecoveryPlanDigest=$(printf '%064d' 0)"
  -c s3RecoverySourceKeyArn=arn:aws:kms:ap-southeast-2:123456789012:key/00000000-0000-0000-0000-000000000011
  -c s3RecoveryRestoredKeyArn=arn:aws:kms:ap-southeast-2:123456789012:key/00000000-0000-0000-0000-000000000022
  -c s3RecoveryMappingKeyArn=arn:aws:kms:ap-southeast-2:123456789012:key/00000000-0000-0000-0000-000000000033
  -c s3RecoveryProgressKeyArn=arn:aws:kms:ap-southeast-2:123456789012:key/00000000-0000-0000-0000-000000000044
  -c s3RecoveryVerificationMaxSteps=12
  -c s3RecoveryVerificationMaxBytes=1048576
  -c s3RecoveryVerificationAdditionalStores=auth,prompts
)
synth() {
  local stack=$1 target=$2
  shift 2
  npx --no-install cdk --app 'node --import tsx bin/app.ts' synth "$stack" --strict --no-lookups \
    "${scope[@]}" "$@" --output "$tmp/$target" > /dev/null
}
task=FoodtechS3RecoveryVerification-dev
isolation=FoodtechS3RecoveryIsolation-dev
network=FoodtechRuntimeFoundation-dev
synth "$task" task -c provisionS3RecoveryVerification=true \
  -c "s3RecoveryVerificationImageUri=123456789012.dkr.ecr.ap-southeast-2.amazonaws.com/foodtech/maintenance-dev@sha256:$(printf '%064d' 0)"
synth "$isolation" isolation -c provisionS3RecoveryIsolation=true -c s3RecoveryVerificationReads=true
synth "$network" network -c provisionRuntimeFoundation=true -c runtimeEgressMode=nat -c runtimeImageRepositoryMode=existing \
  -c runtimeS3RecoveryMode=isolated-verify
if synth "$isolation" invalid-phase -c provisionS3RecoveryIsolation=true -c s3RecoveryVerificationReads=true \
   -c s3RecoveryReplayWrites=true 2>"$tmp/rejection"; then
  echo 'Accepted simultaneous verification and replay writes'; exit 1
fi
grep -q "verification reads and replay writes must be separate" "$tmp/rejection"
if synth "$task" invalid-image -c provisionS3RecoveryVerification=true \
   -c s3RecoveryVerificationImageUri=123456789012.dkr.ecr.ap-southeast-2.amazonaws.com/foodtech/maintenance-dev:latest 2>"$tmp/rejection"; then
  echo 'Accepted mutable tag'; exit 1
fi
grep -q "requires the reviewed maintenance image digest" "$tmp/rejection"
python3 ../../tests/config/check_s3_recovery_verification.py \
  "$tmp/task/$task.template.json" "$tmp/isolation/$isolation.template.json" "$tmp/network/$network.template.json"
