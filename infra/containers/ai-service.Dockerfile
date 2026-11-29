FROM python:3.12-slim-trixie AS base
# DSA-6657-1: use Debian 13's security update, without unstable repositories.
RUN apt-get update \
    && apt-get install -y --no-install-recommends --only-upgrade libzstd1 \
    && dpkg --compare-versions "$(dpkg-query --show --showformat='${Version}' libzstd1)" ge '1.5.7+dfsg-1+deb13u1' \
    && rm -rf /var/lib/apt/lists/*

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
USER 10001:10001
ENTRYPOINT ["python", "/app/ai_service_entrypoint.py"]
