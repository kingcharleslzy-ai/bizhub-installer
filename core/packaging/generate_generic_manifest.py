#!/usr/bin/env python3
"""通用三镜像推送后，按镜像仓回读核对并写来源清单 manifest.json（安装器只认这份清单里的镜像摘要）。

在仓库根运行（读扩展包版本号）。镜像摘要取自本次推送的构建元数据，再从镜像仓按摘要回读清单与配置核对，不下载镜像层。
构建出处取 GitHub Actions 自带的环境变量（GITHUB_SHA、GITHUB_RUN_ID、GITHUB_RUN_ATTEMPT、GITHUB_WORKFLOW_REF），
写进清单，安装器按它核是哪个仓库、哪条构建工作流出的包。

其余输入：
- 环境变量 PLATFORM、IMAGE_PREFIX、INSTALLER_MIN，以及四个基础镜像钉死值 ERP_BASE、PYTHON_IMAGE、NODE_IMAGE、EDGE_IMAGE；
- --stage 目录：runtime/、edge/ 两个构建范围，versions/apps.json（版本探针产物），erp.json、runtime.json、edge.json
  （各镜像的构建元数据，docker buildx build --metadata-file），清单写到 out/manifest.json；
- --runtime-lock：运行时依赖锁在 runtime/ 下的文件名，锁摘要按这个名字记。
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

REPOSITORIES = {"erp": "bizhub-erp", "runtime": "bizhub-generic-runtime", "edge": "bizhub-generic-edge"}


def file_sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def checked(condition) -> None:
    if not condition:
        raise ValueError("镜像、平台、来源或登记不一致")


def inspect(ref: str, *extra: str) -> bytes:
    # 镜像仓下载存储偶发单次连接断开（EOF），一轮要连读 9 次，零重试会整轮打挂（#4412）。
    # 只重试读取，读到的内容照旧逐项核对。
    command = ["docker", "buildx", "imagetools", "inspect", ref, *extra]
    for wait in (2, 4, 6, 8):
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if result.returncode == 0:
            return result.stdout
        print(f"回读 {ref} 失败（退出码 {result.returncode}），{wait} 秒后重试：",
              re.sub(r"sig=[^&\s\"]+", "sig=***", result.stderr.decode(errors="replace"))[-600:],
              file=sys.stderr)
        time.sleep(wait)
    return subprocess.run(command, check=True, stdout=subprocess.PIPE).stdout


def image(stage: Path, name: str, sha: str) -> dict:
    meta = json.loads((stage / (name + ".json")).read_bytes())
    oci_digest, config_id = meta["containerimage.digest"], meta["containerimage.config.digest"]
    checked(all(re.fullmatch("sha256:[0-9a-f]{64}", d) for d in (oci_digest, config_id)))
    repo = os.environ["IMAGE_PREFIX"] + "/" + REPOSITORIES[name]
    ref = repo + "@" + oci_digest
    raw = inspect(ref, "--raw")
    checked("sha256:" + hashlib.sha256(raw).hexdigest() == oci_digest)
    # 标签也须指向同一摘要，防止推送中途被别的运行覆盖。
    checked("sha256:" + hashlib.sha256(inspect(repo + ":generic-" + sha, "--raw")).hexdigest() == oci_digest)
    manifest = json.loads(raw)
    checked("manifests" not in manifest and manifest["config"]["digest"] == config_id)
    config = json.loads(inspect(ref, "--format", "{{json .Image}}"))
    checked(config["os"] + "/" + config["architecture"] == os.environ["PLATFORM"])
    checked(len(manifest["layers"]) == len(config["rootfs"]["diff_ids"]))
    labels = config["config"]["Labels"]
    checked(labels["org.opencontainers.image.revision"] == sha)
    checked(name == "erp" or labels["com.bizhub.layer"] == "generic-" + name)
    print(name, "registry OK", ref, config_id, len(manifest["layers"]), "layers")
    return dict(name=name, transport="registry", registry_ref=ref, oci_digest=oci_digest, config_id=config_id)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", type=Path, default=Path(os.environ.get("STAGE", "")))
    parser.add_argument("--runtime-lock", default="requirements-runtime.lock")
    args = parser.parse_args(argv)
    stage, sha = args.stage, os.environ["GITHUB_SHA"]
    runtime = stage / "runtime"
    registry = runtime / "backend/generated/generic_runtime_registry.v1.json"
    profile = runtime / "backend/profiles/generic.lock.json"
    reg = json.loads(registry.read_bytes())
    checked(reg["profile_id"] == json.loads(profile.read_bytes())["profile_id"] == "generic")
    workers = sorted(job["job_id"] for job in reg["assembly"]["jobs"] if job["surface"] == "worker")
    checked({"generic_reader", "cloud_duty_desk"}.issubset(workers))
    apps = json.loads((stage / "versions/apps.json").read_bytes())
    init = ast.parse(Path("erpnext_apps/bizhub_erp/bizhub_erp/__init__.py").read_bytes())
    apps["bizhub_erp"], = (ast.literal_eval(n.value) for n in init.body if isinstance(n, ast.Assign)
                           and any(getattr(t, "id", "") == "__version__" for t in n.targets))
    locks = [profile, runtime / args.runtime_lock, stage / "edge/frontend/package-lock.json"]
    result = dict(source_sha=sha, platform=os.environ["PLATFORM"], profile_id=reg["profile_id"],
                  github_run_id=int(os.environ["GITHUB_RUN_ID"]),
                  github_run_attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
                  workflow_ref=os.environ["GITHUB_WORKFLOW_REF"],
                  registry_digest="sha256:" + file_sha(registry), workers=workers, reader_roles=["generic-reader"],
                  base_digests={k: os.environ[k] for k in ("ERP_BASE", "PYTHON_IMAGE", "NODE_IMAGE", "EDGE_IMAGE")},
                  lock_digests={p.name: "sha256:" + file_sha(p) for p in locks}, app_versions=apps,
                  installer_min=os.environ["INSTALLER_MIN"],
                  images=[image(stage, n, sha) for n in ("erp", "runtime", "edge")])
    (stage / "out" / "manifest.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
