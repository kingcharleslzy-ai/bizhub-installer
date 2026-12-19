"""值班台跑一轮 Codex；包月账号卡住时用按量钥匙重跑一次。

为什么（所有者 12-08）：“我就用一个账号……如果卡随时可以切备用 key 啊，所有用 gpt 模型的地方 都可以用备用 key 作为后备”。
值班台是 Mac 上的 Codex 命令行，用 ChatGPT 登录直连 OpenAI，和美国网关是同一个包月账号（#3933 本机只读核过），
包月卡住时两边一起卡。Codex 自己不会换钥匙（官方没有多通道后备），所以由这里包一层：

1. 照原样跑一轮（加 ``--json`` 只为看清哪里卡、用了多少字；日志仍按行打人话）。
2. 失败且是“卡住”（限流、用量到顶、401/403、上游 5xx、连接断开）才重跑一次，改走美国网关的按量别名
   ``gpt-6.2-sol-api``（和正式机兜底同一把按量钥匙）。网关客户端钥匙运行时从钥匙串现取，网关只听本机口，
   临时开 SSH 转发、用完即关。超时不转（所有者 12-08：超时多半是这笔太大，
   转过去最费钱）。
3. 花费守在每天 5 美元里划给值班台的那份（``agent_per_use_duty_desk_share_usd``）：本机按天记字数、按官方单价折美元，
   缓存命中不打折，宁可多算；到份额当天不再转，第二天自动恢复。正式机那边只用剩下的。

用法（launchd 的 duty() 里）：``.venv/bin/python -m backend.modules.platform.agent_runtime.duty_desk_codex -- <原 codex exec 命令…> "<提示>"``
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterator

from backend.config import settings
from . import agent_model_routing as routing

PROVIDER_ID = "bizhub_gateway_per_use"
KEY_ENV = "BIZHUB_DUTY_DESK_GATEWAY_KEY"
# 本机钥匙串里网关客户端钥匙的服务名（所有者或本机运维线存，代码只现取）。
KEYCHAIN_SERVICE = "bizhub-duty-desk-gateway-key"
# 美国网关在 zgo-la 上只听本机 8317（servers.md）。
GATEWAY_REMOTE_PORT = 8317
# 卡住的样子：Codex 把上游错误原文放进 error / turn.failed 事件。
STUCK = re.compile(
    r"usage limit|rate.?limit|too many requests|\b429\b|\b401\b|\b403\b|unauthori[sz]ed|forbidden|"
    r"\b50[0234]\b|overloaded|server_error|internal server error|bad gateway|service unavailable|"
    r"stream disconnected|connection (?:reset|refused|closed)|auth_unavailable|token (?:is )?expired",
    re.I,
)
TIMEOUT = re.compile(r"timed? ?out|timeout|deadline", re.I)


def gateway_key() -> str:
    """网关客户端钥匙：先看本机设置，没有就运行时从钥匙串现取（和 erpnext 只读钥匙同一做法，不落文件、不打印）。"""

    key = str(settings.supervisor_cliproxy_api_key or "").strip()
    if key:
        return key
    try:
        found = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                               capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return found.stdout.strip() if found.returncode == 0 else ""


@contextlib.contextmanager
def gateway_base_url() -> Iterator[str]:
    """网关地址：值班台自己的设置（BIZHUB_DUTY_DESK_GATEWAY_BASE_URL）有就用；没有就临时开一条 SSH 转发到美国网关
    本机口（网关只听 127.0.0.1，不对外开口），用完即关。

    不用共用的 supervisor_cliproxy_base_url：Mac 上它从企业配置读到的是正式机自己的 127.0.0.1:8317，本机没人听（12-08 本机回读）。
    """

    base = os.environ.get("BIZHUB_DUTY_DESK_GATEWAY_BASE_URL", "").strip().rstrip("/")
    if base:
        yield base
        return
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    target = os.environ.get("BIZHUB_US_CLIPROXY_SSH_TARGET", "").strip() or "zgo-la"
    try:
        tunnel = subprocess.Popen(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ExitOnForwardFailure=yes", "-N",
             "-L", f"127.0.0.1:{port}:127.0.0.1:{GATEWAY_REMOTE_PORT}", target],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        yield ""
        return
    try:
        ready = False
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline and tunnel.poll() is None:
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), timeout=1):
                ready = True
                break
            time.sleep(0.5)
        yield f"http://127.0.0.1:{port}/v1" if ready else ""
    finally:
        tunnel.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            tunnel.wait(timeout=5)


def ledger_dir() -> Path:
    raw = os.environ.get("BIZHUB_DUTY_DESK_PER_USE_DIR", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / "Library/Application Support/bizhub/duty-desk-per-use"


@contextlib.contextmanager
def _locked_ledger(day: str):
    folder = ledger_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{day}.json"
    with open(folder / ".lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except (OSError, ValueError):
            data = {}
        yield data
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        tmp.replace(path)


def spend_usd(data: dict[str, Any]) -> float:
    return (int(data.get("input_tokens") or 0) * float(settings.agent_per_use_input_usd_per_million)
            + int(data.get("output_tokens") or 0) * float(settings.agent_per_use_output_usd_per_million)) / 1_000_000


def share_left(day: str) -> tuple[bool, float]:
    with _locked_ledger(day) as data:
        spent = spend_usd(data)
    return spent < float(settings.agent_per_use_duty_desk_share_usd), spent


def record_spend(day: str, usage: dict[str, int], *, ok: bool) -> float:
    with _locked_ledger(day) as data:
        data["input_tokens"] = int(data.get("input_tokens") or 0) + usage["input_tokens"]
        data["output_tokens"] = int(data.get("output_tokens") or 0) + usage["output_tokens"]
        data["runs"] = int(data.get("runs") or 0) + 1
        data["failed_runs"] = int(data.get("failed_runs") or 0) + (0 if ok else 1)
        return spend_usd(data)


def run_codex(command: list[str], env: dict[str, str]) -> tuple[int, list[str], dict[str, int]]:
    """跑一轮，逐行打人话日志；返回（退出码，错误原文，用量）。"""

    usage = {"input_tokens": 0, "output_tokens": 0}
    errors: list[str] = []
    proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
    assert proc.stdout is not None
    for raw in proc.stdout:
        line = raw.rstrip("\n")
        try:
            event = json.loads(line)
        except ValueError:
            print(line, flush=True)
            continue
        if not isinstance(event, dict):
            continue
        kind = str(event.get("type") or "")
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        if kind == "turn.completed":
            used = event.get("usage") or {}
            # 输出算上思考字数（就算和 output_tokens 有重叠也宁可多算）。
            usage["input_tokens"] += int(used.get("input_tokens") or 0)
            usage["output_tokens"] += int(used.get("output_tokens") or 0) + int(used.get("reasoning_output_tokens") or 0)
        elif kind in {"error", "turn.failed"}:
            detail = event.get("message") or (event.get("error") or {}).get("message") or json.dumps(event, ensure_ascii=False)
            errors.append(str(detail))
            print(f"出错：{detail}", flush=True)
        elif kind == "item.completed" and item.get("type") == "agent_message":
            print(str(item.get("text") or ""), flush=True)
        elif kind == "item.started" and item.get("type") == "command_execution":
            print(f"执行：{str(item.get('command') or '')[:200]}", flush=True)
        elif kind == "item.started" and item.get("type") == "mcp_tool_call":
            print(f"调工具：{item.get('server', '')}.{item.get('tool', '')}", flush=True)
    return proc.wait(), errors, usage


def with_json(command: list[str]) -> list[str]:
    # 提示是最后一个参数；--json 和 -c 选项插在它前面。
    return [*command[:-1], "--json", command[-1]] if "--json" not in command else list(command)


def per_use_command(command: list[str], *, model: str, base_url: str) -> list[str]:
    out = list(command)
    for flag in ("-m", "--model"):
        if flag in out:
            out[out.index(flag) + 1] = model
            break
    else:
        out[-1:-1] = ["-m", model]
    provider = (f'{{name="BizHub 网关按量", base_url="{base_url}", env_key="{KEY_ENV}", '
                f'wire_api="responses"}}')
    out[-1:-1] = ["-c", f'model_provider="{PROVIDER_ID}"', "-c", f"model_providers.{PROVIDER_ID}={provider}"]
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- 之后是原 codex exec 命令")
    args = parser.parse_args(argv)
    command = [part for part in args.command if part != "--"] if args.command[:1] == ["--"] else list(args.command)
    if len(command) < 2:
        parser.error("要给 codex exec 命令")
    command = with_json(command)
    env = {key: value for key, value in os.environ.items() if key != KEY_ENV}

    code, errors, _ = run_codex(command, env)
    if code == 0 and not errors:
        return 0
    detail = " | ".join(errors)[-600:]
    if not errors or not STUCK.search(detail):
        return code or 1
    if TIMEOUT.search(detail) and not re.search(r"usage limit|rate.?limit|\b429\b|\b401\b|\b403\b", detail, re.I):
        print("包月这轮超时，照所有者 12-08 定的不转按量", flush=True)
        return code or 1
    day = routing.business_day()
    allowed, spent = share_left(day)
    if not allowed:
        print(f"包月卡住；值班台今天按量已花约 {spent:.2f} 美元，到了它那份 "
              f"{float(settings.agent_per_use_duty_desk_share_usd):g} 美元，今天不再转，明天恢复", flush=True)
        return code or 1
    key = gateway_key()
    if not key:
        print(f"包月卡住；本机钥匙串没有网关钥匙（服务名 {KEYCHAIN_SERVICE}），不能转按量", flush=True)
        return code or 1
    model = routing.DEFAULT_EMERGENCY_FALLBACK_MODEL
    with gateway_base_url() as base_url:
        if not base_url:
            print("包月卡住；连不上美国网关（本机没配地址，临时 SSH 转发也没起来），不能转按量", flush=True)
            return code or 1
        print(f"包月卡住，改用按量钥匙重跑一次（{model}，今天值班台按量已花约 {spent:.2f} 美元）", flush=True)
        code, errors, usage = run_codex(per_use_command(command, model=model, base_url=base_url), {**env, KEY_ENV: key})
    total = record_spend(day, usage, ok=code == 0 and not errors)
    print(f"按量这轮用了输入 {usage['input_tokens']} 字、输出 {usage['output_tokens']} 字；值班台今天按量共约 {total:.2f} 美元",
          flush=True)
    return code if code else (1 if errors else 0)


if __name__ == "__main__":
    sys.exit(main())
