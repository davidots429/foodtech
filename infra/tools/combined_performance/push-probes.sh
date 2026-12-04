#!/usr/bin/env bash
set -euo pipefail
# This program is invoked only after every local image has built and its smoke test has passed.
case "$*" in
  trial-mock | "trial-python trial-browser") ;;
  *) exit 2 ;;
esac
export DOCKER_CONFIG
DOCKER_CONFIG="$(mktemp -d "$RUNNER_TEMP/performance-docker.XXXXXX")"
REGISTRY=""
trap 'if [[ -n "$REGISTRY" ]]; then docker logout "$REGISTRY" >/dev/null 2>&1 || true; fi; rm -f -- "$DOCKER_CONFIG/config.json"' EXIT
for PERFORMANCE_TARGET in "$@"; do
  export PERFORMANCE_TARGET GITHUB_OUTPUT
  GITHUB_OUTPUT="$(mktemp "$RUNNER_TEMP/performance-target.XXXXXX")"
  python3 infra/scripts/performance_publish.py target
  REGISTRY="$(sed -n 's/^registry=//p' "$GITHUB_OUTPUT")"
  REPOSITORY="$(sed -n 's/^repository=//p' "$GITHUB_OUTPUT")"
  REPOSITORY_NAME="$(sed -n 's/^repository_name=//p' "$GITHUB_OUTPUT")"
  TAG="$(sed -n 's/^tag=//p' "$GITHUB_OUTPUT")"
  test -n "$REGISTRY" && test -n "$REPOSITORY" && test -n "$REPOSITORY_NAME" && test -n "$TAG"
  if [[ "$PERFORMANCE_TARGET" = trial-mock ]]; then
    R="$(mktemp "$RUNNER_TEMP/performance-repository.XXXXXX")"
    aws ecr describe-repositories --repository-names "$REPOSITORY_NAME" --region ap-southeast-2 --output json > "$R"
    python3 infra/scripts/performance_publish.py repository --input "$R"
  fi
  aws ecr get-login-password --region ap-southeast-2 | docker login --username AWS --password-stdin "$REGISTRY"
  docker tag "foodtech-sdf:$PERFORMANCE_TARGET" "$REPOSITORY:$TAG"
  docker push "$REPOSITORY:$TAG"
  aws ecr describe-images --repository-name "$REPOSITORY_NAME" --image-ids "imageTag=$TAG" \
    --region ap-southeast-2 --output json > "$RUNNER_TEMP/performance-image-$PERFORMANCE_TARGET-readback.json"
  python3 infra/scripts/performance_publish.py receipt --input "$RUNNER_TEMP/performance-image-$PERFORMANCE_TARGET-readback.json" \
    --output "$RUNNER_TEMP/performance-image-$PERFORMANCE_TARGET-receipt.json"
done
