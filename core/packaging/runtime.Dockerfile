# BizHub 通用运行时镜像（后端＋后台任务，只绑通用读单角色，不含任何企业模块）。
# 构建范围：通用导出树的根（含 backend/ 和运行时锁）。需要 BuildKit（ADD --checksum、RUN --network=none、heredoc）。
# 只支持 linux/amd64：下面按校验和取的 libseccomp2 包只有 amd64 版。
# 基础镜像按摘要钉死（官方会用同一标签重推），升级时现取摘要改这里。
ARG PYTHON_IMAGE=python:3.12.12-slim-bookworm@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c
FROM ${PYTHON_IMAGE}
# 运行时依赖锁的文件名：通用名 requirements-runtime.lock；沿用旧名的构建方用构建参数传入。
ARG RUNTIME_LOCK=requirements-runtime.lock
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 BIZHUB_RUNTIME_PROFILE_ID=generic BIZHUB_RUN_BACKGROUND_LOOPS=0 BIZHUB_DEPLOY_ROOT=/var/lib/bizhub-runtime
WORKDIR /opt/bizhub
ADD --checksum=sha256:108fe67957ca7cf9ba51d801118a1b37d404bea7b6e365025cd00779e9eca38d https://deb.debian.org/debian/pool/main/libs/libseccomp/libseccomp2_2.5.4-1+deb12u1_amd64.deb /tmp/libseccomp.deb
RUN dpkg -i /tmp/libseccomp.deb && rm /tmp/libseccomp.deb
COPY ${RUNTIME_LOCK} ./
RUN python -m pip install --no-cache-dir --disable-pip-version-check --no-deps -r ${RUNTIME_LOCK} && python -m pip check
COPY backend/ backend/
RUN install -d -m 0750 -o 10001 -g 10001 /var/lib/bizhub-runtime /var/lib/bizhub-runtime/data /var/lib/bizhub-runtime/runtime /var/lib/bizhub-runtime/state
USER 10001:10001
# 断网自检：能启动、后台任务都可调用、只绑通用读单角色、没有加载任何企业模块。
RUN --network=none python - <<'PY'
import sys
from backend import worker_main
from backend.architecture.runtime_startup import initialize_runtime
from backend.modules.platform.agent_runtime.agent_runtime_bindings import agent_runtime_bindings
initialize_runtime()
workers = worker_main.build_worker_loop_factories()
assert all(callable(f) for f in workers.values())
assert set(agent_runtime_bindings()) == {"generic-reader"}
assert not any(name.startswith("backend.modules.customer") for name in sys.modules)
print("offline runtime:", sorted(workers))
PY
CMD ["python","-m","uvicorn","backend.main:create_app","--factory","--host","0.0.0.0","--port","8000"]
