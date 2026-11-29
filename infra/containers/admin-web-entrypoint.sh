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

if ! validate_upstream "${FOODTECH_ADMIN_API_UPSTREAM:-}"; then
    printf '%s\n' 'The private Admin API upstream must be configured as host:port.' >&2
    exit 2
fi

umask 077
envsubst '${FOODTECH_ADMIN_API_UPSTREAM}' \
    < /etc/nginx/admin-web.conf.template > /tmp/admin-web.conf
exec nginx -e stderr -c /tmp/admin-web.conf -g 'daemon off;'
