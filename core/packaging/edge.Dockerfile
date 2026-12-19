# BizHub 通用网页入口镜像：通用前端构建产物＋nginx 模板。
# 构建范围：通用导出树的根（含 frontend/、shared-frontend/、packaging/default.conf.template）。需要 BuildKit。
# 基础镜像按摘要钉死（官方会用同一标签重推），升级时现取摘要改这里。
ARG NODE_IMAGE=node:22-bookworm-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070
ARG EDGE_IMAGE=nginx:stable-alpine@sha256:f0727776f9401cbf050049551a438f4a5343b007220b14c9432af54a0bb9a849
FROM ${NODE_IMAGE} AS frontend
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
COPY shared-frontend/ /build/shared-frontend/
RUN --network=none BIZHUB_DESKTOP_PROFILE=generic npm run build-only
FROM ${EDGE_IMAGE}
# 安装器按站点挂载 access.conf，镜像不内置任何站点、权限或外发目标。
RUN rm /etc/nginx/conf.d/default.conf
COPY packaging/default.conf.template /etc/nginx/templates/
COPY --from=frontend /build/frontend/dist/ /usr/share/nginx/html/app/
RUN --network=none <<'SH'
set -eu
# 自检只连本机：构建方若传了代理参数，busybox wget 会去连代理被拒，先清掉。
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY
ERPNEXT_SITE=localhost ERPNEXT_UPSTREAM=127.0.0.1:9000 RUNTIME_UPSTREAM=127.0.0.1:8000 /docker-entrypoint.sh nginx -t
nginx
wget -qO- http://127.0.0.1:8080/edge-health | grep -qx ok
wget -qO- http://127.0.0.1:8080/app/opening | cmp - /usr/share/nginx/html/app/index.html
nginx -s quit
rm /etc/nginx/conf.d/default.conf
echo "edge loopback 127.0.0.1:8080 and SPA OK"
SH
