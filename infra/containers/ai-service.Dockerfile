# syntax=docker/dockerfile:1
FROM python:3.12-slim-trixie AS base
# Apply Debian stable security updates for libzstd, OpenSSL and shadow
# (DSA-6657-1, DSA-6682-1 and DSA-6661-1).
RUN set -eu; \
    packages="$(dpkg-query -W -f='${binary:Package} ${source:Package} ${db:Status-Status}\n')"; \
    openssl_packages="$(printf '%s\n' "$packages" | awk '$3 == "installed" && $2 == "openssl" {print $1}')"; \
    shadow_packages="$(printf '%s\n' "$packages" | awk '$3 == "installed" && $2 == "shadow" {print $1}')"; \
    test -n "$openssl_packages"; \
    test -n "$shadow_packages"; \
    apt-get update; \
    apt-get install -y --no-install-recommends --only-upgrade libzstd1 $openssl_packages $shadow_packages; \
    dpkg --compare-versions "$(dpkg-query -W -f='${Version}' libzstd1)" ge '1.5.7+dfsg-1+deb13u1'; \
    for pkg in $openssl_packages; do \
      dpkg --compare-versions "$(dpkg-query -W -f='${Version}' "$pkg")" ge '3.5.10-1~deb13u1'; \
    done; \
    for pkg in $shadow_packages; do \
      dpkg --compare-versions "$(dpkg-query -W -f='${Version}' "$pkg")" ge '1:4.17.4-2+deb13u1'; \
    done; \
    python -c 'import re,ssl; m=re.match(r"OpenSSL (\d+)\.(\d+)\.(\d+)",ssl.OPENSSL_VERSION); assert m and tuple(map(int,m.groups())) >= (3,5,10), ssl.OPENSSL_VERSION'; \
    rm -rf /var/lib/apt/lists/*

FROM base AS builder
COPY --from=ghcr.io/astral-sh/uv:0.12.17 /uv /uvx /bin/
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY apps/ai-gateway apps/ai-gateway
COPY apps/credential-registration apps/credential-registration
COPY apps/business-api apps/business-api
COPY apps/capsule-crypto apps/capsule-crypto
COPY apps/collection-adapter apps/collection-adapter
COPY apps/standardization-worker apps/standardization-worker
COPY packages/contracts packages/contracts
ARG FOODTECH_PACKAGE
RUN case "$FOODTECH_PACKAGE" in \
      foodtech-ai-gateway|foodtech-credential-registration|foodtech-business-api) ;; \
      *) echo "Unsupported package" >&2; exit 1 ;; \
    esac && uv sync --locked --no-dev --no-editable --package "$FOODTECH_PACKAGE"

FROM base
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY infra/containers/ai_service_entrypoint.py /app/ai_service_entrypoint.py
COPY infra/containers/tonkatsu_transport_probe.py /app/tonkatsu_transport_probe.py
RUN install -d -m 0700 -o 10001 -g 10001 /run/foodtech-tls
VOLUME ["/run/foodtech-tls"]
# Trixie has no DSA fix for four local util-linux findings. These
# launchers never mount or enter namespaces. Remove the executable paths
# from the final image while preserving Debian's package ownership metadata.
RUN set -eu; \
    for directory in /bin /sbin /usr/bin /usr/sbin; do \
      for binary in mount umount nsenter; do rm -f "$directory/$binary"; done; \
    done; \
    for binary in mount umount nsenter; do ! command -v "$binary"; done
USER 10001:10001
ENTRYPOINT ["python", "/app/ai_service_entrypoint.py"]
