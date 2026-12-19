"""隔离只读精确计算器（#4164 回挂）：对查账结果或给定 JSON 做受控筛选、分组、求和、差额与占比计算，杜绝大模型心算。"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import selectors
import subprocess
import sys
import tempfile
import time
from typing import Any


MAX_COMPUTE_CODE_CHARS = 5000
MAX_COMPUTE_INPUT_BYTES = 8 * 1024 * 1024
MAX_COMPUTE_OUTPUT_BYTES = 64 * 1024
MAX_COMPUTE_STDERR_BYTES = 8 * 1024
COMPUTE_TIMEOUT_SECONDS = 3
_SAFE_BUILTIN_NAMES = {
    "Counter",
    "Decimal",
    "abs",
    "all",
    "any",
    "bool",
    "ceil",
    "date",
    "datetime",
    "defaultdict",
    "dict",
    "enumerate",
    "filter",
    "float",
    "floor",
    "int",
    "isfinite",
    "isinstance",
    "isnan",
    "len",
    "list",
    "map",
    "max",
    "mean",
    "median",
    "min",
    "print",
    "range",
    "reversed",
    "round",
    "set",
    "sorted",
    "sqrt",
    "str",
    "sum",
    "timedelta",
    "tuple",
    "type",
    "zip",
}
_SAFE_METHOD_NAMES = {
    "add",
    "append",
    "casefold",
    "copy",
    "count",
    "date",
    "day",
    "days",
    "endswith",
    "extend",
    "fromisoformat",
    "get",
    "hour",
    "index",
    "is_finite",
    "is_nan",
    "is_zero",
    "isdigit",
    "isoformat",
    "isoweekday",
    "items",
    "join",
    "keys",
    "lower",
    "lstrip",
    "minute",
    "month",
    "most_common",
    "partition",
    "pop",
    "quantize",
    "replace",
    "rpartition",
    "rsplit",
    "rstrip",
    "second",
    "setdefault",
    "sort",
    "split",
    "splitlines",
    "startswith",
    "strftime",
    "strip",
    "strptime",
    "to_integral_value",
    "total_seconds",
    "update",
    "upper",
    "values",
    "weekday",
    "year",
    "zfill",
}
_FORBIDDEN_NODES = tuple(
    node_type
    for node_type in (
        ast.AsyncFunctionDef,
        ast.Await,
        ast.ClassDef,
        ast.Delete,
        ast.Global,
        ast.Import,
        ast.ImportFrom,
        ast.Nonlocal,
        ast.Raise,
        ast.Try,
        getattr(ast, "TryStar", None),
        ast.With,
        ast.AsyncWith,
        ast.Yield,
        ast.YieldFrom,
        getattr(ast, "Match", None),
        getattr(ast, "MatchClass", None),
        getattr(ast, "TypeAlias", None),
    )
    if node_type is not None
)


class SupervisorReadonlyComputeError(ValueError):
    pass


def _validate_compute_code(code: str) -> ast.Module:
    clean_code = str(code or "").strip()
    if not clean_code:
        raise SupervisorReadonlyComputeError("临时计算代码为空。")
    if len(clean_code) > MAX_COMPUTE_CODE_CHARS:
        raise SupervisorReadonlyComputeError("临时计算代码过长。")
    try:
        tree = ast.parse(clean_code, mode="exec")
    except SyntaxError as exc:
        raise SupervisorReadonlyComputeError(f"临时计算代码语法错误：{exc.msg}") from exc
    assigned_result = False
    used_print = False
    defined_functions: set[str] = set()
    # 先收集本地 def 函数与单目标 lambda 赋值名，确保任意调用顺序下均能识别合法本地可调用对象。
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            if node.decorator_list:
                raise SupervisorReadonlyComputeError("临时计算函数不允许装饰器。")
            defined_functions.add(node.name)
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Lambda):
            if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                defined_functions.add(node.targets[0].id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.value, ast.Lambda):
            if isinstance(node.target, ast.Name):
                defined_functions.add(node.target.id)

    for node in ast.walk(tree):
        if isinstance(node, _FORBIDDEN_NODES):
            raise SupervisorReadonlyComputeError(f"临时计算不允许 {type(node).__name__}。")
        if isinstance(node, ast.Name):
            if node.id.startswith("_") or "__" in node.id:
                raise SupervisorReadonlyComputeError("临时计算不允许私有或双下划线名称。")
        if isinstance(node, ast.Attribute):
            if node.attr not in _SAFE_METHOD_NAMES:
                raise SupervisorReadonlyComputeError(f"临时计算不允许属性或方法 {node.attr}。")
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                if node.func.id not in _SAFE_BUILTIN_NAMES and node.func.id not in defined_functions:
                    raise SupervisorReadonlyComputeError(f"临时计算不允许调用 {node.func.id}。")
                if node.func.id == "type":
                    # 防逃逸硬锁：物理封死 3 参数 type(name, bases, dict) 动态建类与星号展开。
                    if (
                        len(node.args) != 1
                        or bool(node.keywords)
                        or any(isinstance(arg, ast.Starred) for arg in node.args)
                    ):
                        raise SupervisorReadonlyComputeError("临时计算中 type() 仅允许传入 1 个参数。")
                elif node.func.id == "print":
                    if any(kw.arg == "file" or kw.arg is None for kw in node.keywords):
                        raise SupervisorReadonlyComputeError("临时计算中 print() 不允许指定 file 参数。")
                    used_print = True
            elif not isinstance(node.func, ast.Attribute):
                raise SupervisorReadonlyComputeError("临时计算只允许安全内置函数和常用只读方法。")
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Name) and target.id == "result" for target in targets):
                assigned_result = True
    if not assigned_result and not used_print:
        raise SupervisorReadonlyComputeError("临时计算必须给 result 赋值。")
    return tree


_CHILD_WRAPPER = r'''
import collections
import datetime
import decimal
import json
import math
import resource
import statistics
import sys

resource.setrlimit(resource.RLIMIT_CPU, (2, 2))
try:
    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024, 256 * 1024 * 1024))
except (ValueError, OSError):
    pass
resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024, 64 * 1024))
resource.setrlimit(resource.RLIMIT_NOFILE, (16, 16))

decimal.getcontext().prec = 28
decimal.getcontext().Emax = 99999
decimal.getcontext().Emin = -99999

max_output_bytes = int(sys.argv[2])
data = json.load(sys.stdin)

_prints = []
_prints_bytes = 0
_MAX_PRINT_LINES = 32
_MAX_PRINT_BYTES = 4096


def _safe_print(*args, sep=" ", end=""):
    global _prints_bytes
    if len(_prints) >= _MAX_PRINT_LINES or _prints_bytes >= _MAX_PRINT_BYTES:
        return
    line = str(sep).join(str(a) for a in args) + (str(end) if end else "")
    encoded_line = line.encode("utf-8", errors="replace")
    remain = _MAX_PRINT_BYTES - _prints_bytes
    if len(encoded_line) > remain:
        line = encoded_line[:remain].decode("utf-8", errors="ignore")
        encoded_line = line.encode("utf-8")
    _prints.append(line)
    _prints_bytes += len(encoded_line)


_builtin_type = type


def _safe_type(obj):
    # 为什么：type(某个类) 拿到的是元类 type 本身，赋给变量或传给 map 就绕开了上面“type 只许 1 个参数”的检查，
    # 能凭空造新类（#4268 第 3 条，f = type(type(1)); f("X", (), {}) 实跑成功过）。看数据值的类型不受影响。
    if isinstance(obj, _builtin_type):
        raise TypeError("type() 只能看数据值的类型，不能用在类型本身上")
    return _builtin_type(obj)


safe_builtins = {
    "Counter": collections.Counter,
    "Decimal": decimal.Decimal,
    "abs": abs,
    "all": all,
    "any": any,
    "bool": bool,
    "ceil": math.ceil,
    "date": datetime.date,
    "datetime": datetime.datetime,
    "defaultdict": collections.defaultdict,
    "dict": dict,
    "enumerate": enumerate,
    "filter": filter,
    "float": float,
    "floor": math.floor,
    "int": int,
    "isfinite": math.isfinite,
    "isinstance": isinstance,
    "isnan": math.isnan,
    "len": len,
    "list": list,
    "map": map,
    "max": max,
    "mean": statistics.mean,
    "median": statistics.median,
    "min": min,
    "print": _safe_print,
    "range": range,
    "reversed": reversed,
    "round": round,
    "set": set,
    "sorted": sorted,
    "sqrt": math.sqrt,
    "str": str,
    "sum": sum,
    "timedelta": datetime.timedelta,
    "tuple": tuple,
    "type": _safe_type,
    "zip": zip,
}
scope = {
    "__builtins__": safe_builtins,
    "data": data,
    "ROUND_HALF_UP": decimal.ROUND_HALF_UP,
    "ROUND_HALF_EVEN": decimal.ROUND_HALF_EVEN,
}
exec(compile(sys.argv[1], "<supervisor-readonly-compute>", "exec"), scope, scope)
if "result" in scope:
    out_value = scope["result"]
elif _prints:
    out_value = _prints[-1] if len(_prints) == 1 else list(_prints)
else:
    raise RuntimeError("result was not assigned")


def _json_default(obj):
    if isinstance(obj, decimal.Decimal):
        if not obj.is_finite():
            raise ValueError("non-finite Decimal is not allowed")
        if obj == obj.to_integral_value():
            return int(obj)
        return float(obj)
    if isinstance(obj, (datetime.datetime, datetime.date)):
        return obj.isoformat()
    if isinstance(obj, (set, tuple)):
        return list(obj)
    if isinstance(obj, _builtin_type):
        return obj.__name__
    raise TypeError(f"Object of type {_builtin_type(obj).__name__} is not JSON serializable")


encoded = json.dumps(
    out_value,
    ensure_ascii=False,
    separators=(",", ":"),
    allow_nan=False,
    default=_json_default,
).encode("utf-8")
if len(encoded) > max_output_bytes:
    sys.stderr.write("OUTPUT_TOO_LARGE")
    sys.exit(2)
sys.stdout.buffer.write(encoded)
'''


def _run_compute_subprocess(*, code: str, input_json: str) -> tuple[int, bytes, bytes, bool]:
    """在子进程内运行受限计算，父进程按字节上限流式读取 stdout/stderr，避免超大输出先占满后端内存。"""
    with tempfile.TemporaryDirectory(prefix="bizhub-supervisor-compute-") as temp_dir:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", _CHILD_WRAPPER, code, str(MAX_COMPUTE_OUTPUT_BYTES)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=temp_dir,
            env={"PATH": "", "PYTHONIOENCODING": "utf-8", "LANG": "C.UTF-8"},
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        deadline = time.monotonic() + COMPUTE_TIMEOUT_SECONDS
        stdout_buf = bytearray()
        stderr_buf = bytearray()
        output_exceeded = False
        try:
            try:
                proc.stdin.write(input_json.encode("utf-8"))
                proc.stdin.flush()
            except BrokenPipeError:
                pass
            finally:
                proc.stdin.close()

            sel = selectors.DefaultSelector()
            sel.register(proc.stdout, selectors.EVENT_READ, data="stdout")
            sel.register(proc.stderr, selectors.EVENT_READ, data="stderr")
            try:
                while sel.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        proc.kill()
                        proc.wait()
                        raise subprocess.TimeoutExpired(proc.args, COMPUTE_TIMEOUT_SECONDS)
                    events = sel.select(timeout=min(remaining, 0.2))
                    for key, _mask in events:
                        chunk = key.fileobj.read1(4096) if hasattr(key.fileobj, "read1") else key.fileobj.read(4096)
                        if not chunk:
                            sel.unregister(key.fileobj)
                            key.fileobj.close()
                            continue
                        if key.data == "stdout":
                            stdout_buf.extend(chunk)
                            if len(stdout_buf) > MAX_COMPUTE_OUTPUT_BYTES:
                                output_exceeded = True
                                proc.kill()
                                proc.wait()
                                return -1, bytes(stdout_buf[: MAX_COMPUTE_OUTPUT_BYTES]), bytes(stderr_buf), True
                        else:
                            if len(stderr_buf) < MAX_COMPUTE_STDERR_BYTES:
                                take = MAX_COMPUTE_STDERR_BYTES - len(stderr_buf)
                                stderr_buf.extend(chunk[:take])
            finally:
                sel.close()

            remaining = max(0.0, deadline - time.monotonic())
            returncode = proc.wait(timeout=remaining)
            return returncode, bytes(stdout_buf), bytes(stderr_buf), output_exceeded
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


async def run_readonly_compute(
    *,
    code: str,
    inputs: list[dict[str, Any]],
    input_result_indexes: list[int],
    raw_data: Any = None,
) -> dict[str, Any]:
    clean_code = str(code or "").strip()
    code_hash = hashlib.sha256(clean_code.encode("utf-8")).hexdigest()
    try:
        _validate_compute_code(clean_code)
    except SupervisorReadonlyComputeError as exc:
        return {
            "status": "error",
            "tool": "readonly_compute",
            "message": str(exc),
            "audit": {"code_sha256": code_hash, "input_result_indexes": input_result_indexes},
            "sources": [],
        }
    payload_for_sandbox = inputs if raw_data is None else raw_data
    input_json = json.dumps(payload_for_sandbox, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(input_json.encode("utf-8")) > MAX_COMPUTE_INPUT_BYTES:
        return {
            "status": "error",
            "tool": "readonly_compute",
            "message": f"临时计算输入超过 {MAX_COMPUTE_INPUT_BYTES // (1024 * 1024)}MB，请先缩小正式读取范围。",
            "audit": {"code_sha256": code_hash, "input_result_indexes": input_result_indexes},
            "sources": [],
        }
    try:
        returncode, stdout_bytes, stderr_bytes, output_exceeded = await asyncio.to_thread(
            _run_compute_subprocess,
            code=clean_code,
            input_json=input_json,
        )
    except subprocess.TimeoutExpired:
        return {
            "status": "error",
            "tool": "readonly_compute",
            "message": "临时计算超过 3 秒，已终止。",
            "audit": {"code_sha256": code_hash, "input_result_indexes": input_result_indexes},
            "sources": [],
        }
    stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
    if output_exceeded or len(stdout_bytes) > MAX_COMPUTE_OUTPUT_BYTES or (returncode == 2 and "OUTPUT_TOO_LARGE" in stderr_text):
        return {
            "status": "error",
            "tool": "readonly_compute",
            "message": "临时计算输出超过 64KB，已拒绝。",
            "audit": {"code_sha256": code_hash, "input_result_indexes": input_result_indexes},
            "sources": [],
        }
    if returncode != 0:
        return {
            "status": "error",
            "tool": "readonly_compute",
            "message": f"临时计算失败：{stderr_text[:400]}",
            "audit": {"code_sha256": code_hash, "input_result_indexes": input_result_indexes},
            "sources": [],
        }
    output_text = stdout_bytes.decode("utf-8", errors="replace")
    try:
        result = json.loads(output_text)
    except json.JSONDecodeError:
        return {
            "status": "error",
            "tool": "readonly_compute",
            "message": "临时计算没有返回 JSON 结果。",
            "audit": {"code_sha256": code_hash, "input_result_indexes": input_result_indexes},
            "sources": [],
        }
    sources = sorted(
        {
            str(source)
            for item in inputs
            if isinstance(item, dict)
            for source in (item.get("sources") or [])
            if str(source or "").strip()
        }
    )
    return {
        "status": "ok",
        "tool": "readonly_compute",
        "result": result,
        "audit": {
            "code_sha256": code_hash,
            "input_result_indexes": input_result_indexes,
            "input_sources": sources,
            "isolated": True,
            "sandbox_mode": "ast_restricted_subprocess_rlimit",
            "filesystem": "temporary_workdir_without_open_builtin",
            "timeout_seconds": COMPUTE_TIMEOUT_SECONDS,
        },
        "sources": sources,
        "message": "已在隔离只读临时计算环境中整理正式读取结果。",
    }
