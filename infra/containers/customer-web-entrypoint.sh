#!/bin/sh
set -eu

validate_upstream() {
    case "$1" in
        ''|*[!a-zA-Z0-9.:-]*) return 1 ;;
    esac
    port=${1##*:}
    label='[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?'
    printf '%s\n' "$1" | grep -Eq "^${label}(\.${label})*:[0-9]{1,5}$" &&
        [ "$port" -ge 1 ] && [ "$port" -le 65535 ]
}

if ! validate_upstream "${FOODTECH_CUSTOMER_API_UPSTREAM:-}" ||
    ! validate_upstream "${FOODTECH_CLAIM_API_UPSTREAM:-}" ||
    [ "$FOODTECH_CUSTOMER_API_UPSTREAM" = "$FOODTECH_CLAIM_API_UPSTREAM" ]; then
    printf '%s\n' 'Two distinct Customer API and Claim API upstreams must be configured as host:port.' >&2
    exit 2
fi

umask 077
envsubst '${FOODTECH_CUSTOMER_API_UPSTREAM} ${FOODTECH_CLAIM_API_UPSTREAM}' \
    < /etc/nginx/customer-web.conf.template > /tmp/customer-web.conf
exec nginx -e stderr -c /tmp/customer-web.conf -g 'daemon off;'
