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
if synth "$task" ordinary-s3-only -c provisionS3RecoveryVerification=true \
    -c s3RecoveryVerificationMode=synthetic-s3-only 2>"$tmp/rejection"; then
  echo 'Accepted S3-only verification for an ordinary recovery set'; exit 1
fi
grep -q "S3-only mode requires an explicit bounded synthetic fixture" "$tmp/rejection"
python3 ../../tests/config/check_s3_recovery_verification.py \
  "$tmp/task/$task.template.json" "$tmp/isolation/$isolation.template.json" "$tmp/network/$network.template.json"

fixture_id=6a3302b5-e5a3-4c36-8d4e-635a7ed9676c
scope=("${scope[@]/s3RecoverySourceBucket=foodtech-synthetic-source-dev/s3RecoverySourceBucket=foodtech-rf-$fixture_id-src-dev}")
scope=("${scope[@]/s3RecoveryRestoredBucket=foodtech-synthetic-restore-dev/s3RecoveryRestoredBucket=foodtech-rf-$fixture_id-dst-dev}")
scope=("${scope[@]/s3RecoveryObjectPrefix=sample\/history\//s3RecoveryObjectPrefix=trial\/restore-v1\/}")
scope=("${scope[@]/s3RecoveryVerificationAdditionalStores=auth,prompts/s3RecoveryVerificationAdditionalStores=}")
scope=("${scope[@]/s3RecoveryVerificationMaxSteps=12/s3RecoveryVerificationMaxSteps=10}")
scope+=(-c s3RecoveryVerificationSynthetic=true)
fixture=FoodtechSyntheticRestoreFixture-dev
synth "$fixture" fixture-closed -c provisionSyntheticRestoreFixture=true
synth "$fixture" fixture-seed -c provisionSyntheticRestoreFixture=true -c s3RecoverySyntheticSeedWrites=true \
  -c s3RecoverySyntheticSeederRoleArn=arn:aws:iam::123456789012:role/foodtech-fixture-seeder
synth "$task" fixture-task -c provisionS3RecoveryVerification=true \
  -c "s3RecoveryVerificationImageUri=123456789012.dkr.ecr.ap-southeast-2.amazonaws.com/foodtech/maintenance-dev@sha256:$(printf '%064d' 0)"
synth "$isolation" fixture-isolation -c provisionS3RecoveryIsolation=true -c s3RecoveryVerificationReads=true
synth "$network" fixture-network -c provisionRuntimeFoundation=true -c runtimeEgressMode=nat -c runtimeImageRepositoryMode=existing \
  -c runtimeS3RecoveryMode=isolated-verify
access=FoodtechS3RecoveryAccess-dev
synth "$access" fixture-access -c provisionS3RecoveryAccess=true
runtime=FoodtechS3RecoveryRuntime-dev
image="s3RecoveryImageUri=123456789012.dkr.ecr.ap-southeast-2.amazonaws.com/foodtech/maintenance-dev@sha256:$(printf '%064d' 0)"
synth "$runtime" fixture-runtime -c provisionS3RecoveryRuntime=true -c "$image"
if synth "$runtime" mixed-fixture -c provisionS3RecoveryRuntime=true -c "$image" \
    -c s3RecoveryRestoredBucket=foodtech-synthetic-restore-dev 2>"$tmp/rejection"; then
  echo 'Accepted mismatched fixture scope in the replay runtime'; exit 1
fi
grep -q "fixture buckets and prefix must match" "$tmp/rejection"
synth "$network" fixture-replay -c provisionRuntimeFoundation=true -c runtimeEgressMode=nat -c runtimeImageRepositoryMode=existing \
  -c runtimeS3RecoveryMode=isolated-replay
python3 ../../tests/config/check_s3_recovery_verification.py \
  "$tmp/fixture-task/$task.template.json" "$tmp/fixture-isolation/$isolation.template.json" \
  "$tmp/fixture-network/$network.template.json" "$tmp/fixture-closed/$fixture.template.json" "$tmp/fixture-seed/$fixture.template.json" \
  "$tmp/fixture-access/$access.template.json" "$tmp/fixture-replay/$network.template.json" \
  "$tmp/fixture-runtime/$runtime.template.json"

receipt_operator=arn:aws:iam::123456789012:role/local-reviewed-reader
receipt_flag="s3RecoverySyntheticEvidenceReaderOperatorRoleArn=$receipt_operator"
verify_image="s3RecoveryVerificationImageUri=123456789012.dkr.ecr.ap-southeast-2.amazonaws.com/foodtech/maintenance-dev@sha256:$(printf '%064d' 0)"
synth "$task" fixture-s3-only -c provisionS3RecoveryVerification=true -c "$verify_image" \
  -c s3RecoveryVerificationMode=synthetic-s3-only
if synth "$task" fixture-s3-only-short -c provisionS3RecoveryVerification=true -c "$verify_image" \
    -c s3RecoveryVerificationMode=synthetic-s3-only -c s3RecoveryVerificationMaxSteps=4 2>"$tmp/rejection"; then
  echo 'Accepted a source history bound smaller than the complete fixture'; exit 1
fi
grep -q 'S3-only mode requires an explicit bounded synthetic fixture' "$tmp/rejection"
python3 ../../tests/config/check_s3_recovery_partial_verification.py \
  "$tmp/fixture-task/$task.template.json" "$tmp/fixture-s3-only/$task.template.json"
synth "$task" receipt-task -c provisionS3RecoveryVerification=true -c "$verify_image" -c "$receipt_flag"
synth "$isolation" receipt-target -c provisionS3RecoveryIsolation=true -c s3RecoveryVerificationReads=true -c "$receipt_flag"
python3 ../../tests/config/check_s3_recovery_receipt_reader.py "$tmp/receipt-task/$task.template.json" \
  "$tmp/receipt-target/$isolation.template.json" "$receipt_operator" "$fixture_id"
if synth "$isolation" receipt-ordinary -c provisionS3RecoveryIsolation=true -c s3RecoveryVerificationReads=true -c "$receipt_flag" \
  -c s3RecoveryVerificationSynthetic=false -c s3RecoverySourceBucket=foodtech-synthetic-source-dev \
  -c s3RecoveryRestoredBucket=foodtech-synthetic-restore-dev -c s3RecoveryObjectPrefix=sample/history/ \
  2>"$tmp/rejection"; then
  echo 'Allowed receipt reader for ordinary recovery buckets'; exit 1
fi
grep -q 'receipt metadata reader requires one exact fixture' "$tmp/rejection"
if synth "$task" receipt-external -c provisionS3RecoveryVerification=true -c "$verify_image" \
  -c s3RecoverySyntheticEvidenceReaderOperatorRoleArn=arn:aws:iam::999999999999:role/external \
  2>"$tmp/rejection"; then
  echo 'Allowed a receipt reader operator from another account'; exit 1
fi
grep -q 'receipt metadata reader requires one exact fixture' "$tmp/rejection"

receipt_inventory=$(python3 - "$fixture_id" <<'PYFIXTURES'
import json, sys
run = sys.argv[1]
def rows(phase, n):
    return [{"key": "trial/restore-v1/" + name, "version_id": phase + str(i), "delete_marker": kind}
            for i, (name, kind) in enumerate([("replaced.txt", False)] * n + [("deleted.txt", False), ("deleted.txt", True)])]
print(json.dumps({f"foodtech-rf-{run}-src-dev": rows("src", 3), f"foodtech-rf-{run}-dst-dev": rows("dst", 2)}))
PYFIXTURES
)
cleanup_flags=(
  -c "s3RecoverySyntheticCleanupVersions=$receipt_inventory"
  -c s3RecoverySyntheticCleanupOperatorRoleArn=arn:aws:iam::123456789012:role/local-reviewed-cleaner
)
synth "$fixture" cleanup-source -c provisionSyntheticRestoreFixture=true "${cleanup_flags[@]}"
synth "$isolation" cleanup-target -c provisionS3RecoveryIsolation=true "${cleanup_flags[@]}"
if synth "$isolation" cleanup-replay -c provisionS3RecoveryIsolation=true "${cleanup_flags[@]}" \
  -c s3RecoveryReplayWrites=true 2>"$tmp/rejection"; then
  echo 'Allowed replay alongside cleanup'; exit 1
fi
grep -q 'cleanup cannot be combined' "$tmp/rejection"
if synth "$isolation" cleanup-verifier -c provisionS3RecoveryIsolation=true "${cleanup_flags[@]}" \
  -c s3RecoveryVerificationReads=true 2>"$tmp/rejection"; then
  echo 'Allowed verification alongside cleanup'; exit 1
fi
grep -q 'cleanup cannot be combined' "$tmp/rejection"
if synth "$fixture" cleanup-seed -c provisionSyntheticRestoreFixture=true "${cleanup_flags[@]}" \
  -c s3RecoverySyntheticSeedWrites=true -c s3RecoverySyntheticSeederRoleArn=arn:aws:iam::123456789012:role/seeder \
  2>"$tmp/rejection"; then
  echo 'Allowed seeding alongside cleanup'; exit 1
fi
grep -q 'seeding and cleanup must be separate' "$tmp/rejection"
if synth "$isolation" cleanup-ordinary -c provisionS3RecoveryIsolation=true "${cleanup_flags[@]}" \
  -c s3RecoveryVerificationSynthetic=false -c s3RecoverySourceBucket=foodtech-synthetic-source-dev \
  -c s3RecoveryRestoredBucket=foodtech-synthetic-restore-dev -c s3RecoveryObjectPrefix=sample/history/ \
  2>"$tmp/rejection"; then
  echo 'Allowed cleanup for ordinary recovery buckets'; exit 1
fi
grep -q 'cleanup requires one exact fixture' "$tmp/rejection"
if synth "$fixture" cleanup-incomplete -c provisionSyntheticRestoreFixture=true "${cleanup_flags[@]}" \
  -c "s3RecoverySyntheticCleanupVersions=${receipt_inventory/src2/null}" 2>"$tmp/rejection"; then
  echo 'Allowed a null version identifier'; exit 1
fi
grep -q 'Invalid synthetic cleanup version receipt' "$tmp/rejection"
python3 ../../tests/config/check_s3_recovery_cleanup.py "$tmp/cleanup-source/$fixture.template.json" \
  "$tmp/cleanup-target/$isolation.template.json" "$receipt_inventory"

seed_operator=arn:aws:iam::123456789012:role/local-reviewed-seeder
synth "$fixture" bounded-seeder -c provisionSyntheticRestoreFixture=true -c s3RecoverySyntheticSeedWrites=true \
  -c "s3RecoverySyntheticSeedOperatorRoleArn=$seed_operator"
python3 ../../tests/config/check_s3_recovery_seeder.py "$tmp/bounded-seeder/$fixture.template.json" "$seed_operator" "$fixture_id"
