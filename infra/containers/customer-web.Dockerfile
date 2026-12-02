FROM node:24.21.0-bookworm-slim AS build
WORKDIR /app
COPY package.json package-lock.json ./
COPY apps/customer-web/package.json apps/customer-web/package.json
COPY apps/admin-web/package.json apps/admin-web/package.json
COPY infra/cdk/package.json infra/cdk/package.json
RUN npm ci --workspace=@foodtech/customer-web --include-workspace-root=false
COPY apps/customer-web apps/customer-web
RUN npm run build --workspace=@foodtech/customer-web

FROM ghcr.io/nginx/nginx-unprivileged:1.30.8-alpine@sha256:637c35e46af7bc0dd3d3bcf7162e004e13ab3b370fde7cd416e2ac410b5a985a
COPY --from=build /app/apps/customer-web/dist /usr/share/nginx/html
COPY infra/containers/customer-web.nginx.conf.template /etc/nginx/customer-web.conf.template
COPY --chmod=755 infra/containers/customer-web-entrypoint.sh /usr/local/bin/customer-web-entrypoint
USER 0:0
# Alpine 3.23 provides the OpenSSL security fixes in 3.5.10-r0.
RUN apk add --no-cache --upgrade \
      'zlib>=1.4-r0' 'libxml2>=2.13.9-r5' 'libexpat>=2.11.0-r0' \
      'libcrypto3>=3.5.10-r0' 'libssl3>=3.5.10-r0' \
    && chmod 1777 /tmp
VOLUME ["/tmp"]
USER 101:101
EXPOSE 8080
ENTRYPOINT ["/usr/local/bin/customer-web-entrypoint"]
