# 版本探针：从实际锁定的账本底座读 frappe、erpnext、hrms 的已装版本（不能把标签推断成已安装版本）。
# 不需要构建范围；ERP_BASE 取 erpnext_apps/bizhub_erp/Containerfile 里 BIZHUB_BASE_IMAGE 的钉死值。
# 用法：docker buildx build --network none --build-arg ERP_BASE=<底座> --output type=local,dest=<目录> - < packaging/app-versions.Dockerfile
ARG ERP_BASE
FROM ${ERP_BASE} AS app
RUN ./env/bin/python - <<'PY'
import json
from importlib.metadata import version
with open("/tmp/apps.json", "w") as report:
    json.dump({name: version(name) for name in ("frappe", "erpnext", "hrms")}, report)
PY
FROM scratch
COPY --from=app /tmp/apps.json /
