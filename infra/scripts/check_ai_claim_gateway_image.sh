#!/usr/bin/env bash
# Run against the locally built Gateway image before obtaining AWS credentials.
set -euo pipefail
test "$#" -eq 1
image="$1"

docker run --rm --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --entrypoint sh "$image" -ec '
    version=$(dpkg-query --show --showformat="\${Version}" libzstd1)
    dpkg --compare-versions "$version" ge "1.5.7+dfsg-1+deb13u1"
  '

check_disabled() {
  local service="$1" expected="$2" status=0 output
  output=$(docker run --rm --network none --read-only --cap-drop ALL \
    --security-opt no-new-privileges -e "FOODTECH_SERVICE=$service" "$image" 2>&1) || status=$?
  if [[ "$status" != 1 || "$output" != "$expected" ]]; then
    printf '%s failed the disabled entrypoint check (exit %s).\n' "$service" "$status" >&2
    return 1
  fi
}

check_disabled ai-claim-worker AI_CLAIM_WORKER_FAILED
check_disabled ai-claim-sweeper AI_CLAIM_SWEEP_DISABLED
