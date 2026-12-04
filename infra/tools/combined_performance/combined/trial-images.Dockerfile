# syntax=docker/dockerfile:1
FROM mcr.microsoft.com/dotnet/sdk:10.0.402-noble AS mock-builder
WORKDIR /src
COPY global.json ./
COPY apps/mock-control/ apps/mock-control/
RUN dotnet restore apps/mock-control/MockControl.csproj --locked-mode && dotnet publish apps/mock-control/MockControl.csproj --configuration Release --no-restore --output /out

FROM mcr.microsoft.com/dotnet/aspnet:10.0-noble AS trial-mock
WORKDIR /app
COPY --from=mock-builder /out/ ./
COPY trial-fixtures/ ./trial-fixtures/
RUN mkdir -p /trial-scratch && touch /trial-scratch/.keep && chown -R 10001:10001 /trial-scratch && chmod 0700 /trial-scratch
VOLUME ["/trial-scratch"]
USER 10001:10001
ENTRYPOINT ["dotnet","MockControl.dll"]
CMD ["serve-jeyuk-suite","--fixture-dir","/app/trial-fixtures"]

FROM python:3.12-slim-trixie AS py-base
# Reuse the maintenance image's security floors for libzstd, OpenSSL and shadow.
RUN --mount=type=bind,source=infra/containers/check_maintenance_runtime_security.py,target=/tmp/check-runtime-security.py set -eu; packages="$(dpkg-query -W -f='${binary:Package} ${source:Package} ${db:Status-Status}\n')"; installed="$(printf '%s\n' "$packages" | awk '$3 == "installed" && ($2 == "openssl" || $2 == "shadow") {print $1}')"; test -n "$installed"; set -- $installed; apt-get update; apt-get install -y --no-install-recommends --only-upgrade libzstd1 "$@"; python /tmp/check-runtime-security.py; rm -rf /var/lib/apt/lists/*

FROM py-base AS py-builder
COPY --from=ghcr.io/astral-sh/uv:0.12.17 /uv /bin/
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY apps/ ./apps/
COPY packages/ ./packages/
RUN uv sync --locked --no-dev --no-editable --package foodtech-collection-adapter --package foodtech-standardization-worker

FROM py-base AS trial-python
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TMPDIR=/trial-scratch
WORKDIR /app
COPY --from=py-builder /app/.venv /app/.venv
COPY combined/ /app/combined/
COPY standardization-timeline-20261205/ /app/standardization-timeline-20261205/
RUN mkdir -p /trial-scratch && touch /trial-scratch/.keep && chown -R 10001:10001 /trial-scratch && chmod 0700 /trial-scratch
VOLUME ["/trial-scratch"]
USER 10001:10001
ENTRYPOINT ["python","/app/combined/trial-python-runtime.py"]

FROM trial-python AS trial-browser
USER root
COPY --from=py-builder /bin/uv /bin/uv
COPY browser-requirements.txt /app/browser-requirements.txt
RUN apt-get update && apt-get install -y --no-install-recommends chromium libnss3-tools && rm -rf /var/lib/apt/lists/* && uv pip install --python /app/.venv/bin/python --require-hashes --no-deps -r /app/browser-requirements.txt && uv pip check --python /app/.venv/bin/python
USER 10001:10001
