# SPDX-License-Identifier: Apache-2.0
FROM node:22-bookworm-slim AS build
WORKDIR /src
ENV COREPACK_ENABLE_DOWNLOAD_PROMPT=0
RUN corepack enable
# pnpm-workspace.yaml carries the build-script allowlist (esbuild only); pnpm 12 refuses others.
COPY frontend/package.json frontend/pnpm-lock.yaml frontend/pnpm-workspace.yaml ./
RUN pnpm install --frozen-lockfile
COPY frontend/ ./
RUN pnpm build

# The official image, run as its unprivileged `nginx` user (101): no `user` directive, the pid file and the temporary
# files under /tmp (the root filesystem is read-only, and a tmpfs elsewhere is root's), port 8080 from nginx.conf.
# nginxinc/nginx-unprivileged did this, but it stopped following nginx's fixes.
FROM nginx:1.30-alpine
# Pick up Alpine security fixes published after the base image was built.
RUN apk upgrade --no-cache \
 && sed -i -e '/^user /d' -e 's,^pid .*,pid /tmp/nginx.pid;,' \
      -e '/^http {/a \    client_body_temp_path /tmp/client_temp;\n    proxy_temp_path /tmp/proxy_temp;\n    fastcgi_temp_path /tmp/fastcgi_temp;\n    uwsgi_temp_path /tmp/uwsgi_temp;\n    scgi_temp_path /tmp/scgi_temp;' \
      /etc/nginx/nginx.conf \
 && grep -q '^pid /tmp/nginx.pid;' /etc/nginx/nginx.conf && ! grep -q '^user ' /etc/nginx/nginx.conf \
 && grep -q 'client_body_temp_path /tmp/client_temp;' /etc/nginx/nginx.conf
USER 101
COPY deploy/docker/nginx.conf /etc/nginx/conf.d/default.conf
COPY deploy/docker/security-headers.conf /etc/nginx/snippets/security-headers.conf
COPY --chmod=0755 deploy/docker/40-dewpoint-real-ip.sh /docker-entrypoint.d/40-dewpoint-real-ip.sh
COPY --from=build /src/dist /usr/share/nginx/html
EXPOSE 8080
