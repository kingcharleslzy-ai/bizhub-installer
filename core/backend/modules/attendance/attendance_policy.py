"""考勤规则口：员工排除名单、部门规则、迟到宽限，全由企业配置给出。

通用代码不写任何企业的员工名或部门。企业在自己的模块里经运行登记表的
``attendance.policy.<模块号>`` 能力交一份规则数据（``attendance_policy_payload``，
形状同下方 JSON）；也可由部署变量 ``BIZHUB_ATTENDANCE_POLICY_PATH`` 指向同形状的
JSON 文件覆盖。两处都没有时用空规则：不排除任何人、部门按考勤机导出的原名、没有夜班。

JSON 形状::

    {
      "morning_late_grace_minutes": 10,
      "excluded_employee_names": ["..."],
      "departments": [
        {"name": "办公室", "employee_names": ["..."]},
        {"name": "某车间", "source_department_contains": "某", "night_shift": true,
         "night_shift_label": "某夜班"}
      ],
      "contract_notes": {"任意说明键": "说明文字"}
    }

每天应到人数不在这里配：按当天得力导出名单（去掉排除名单）算，记在导入批次的行数上。
所有者 2026-11-27 原话：“按得力名单算”。

部门规则按顺序取第一条命中的：先按员工名，再按原始部门含某字样；都不中就用原始部门名。
``night_shift`` 的部门才按夜班规则算（前一天没下班卡 + 当天没上班卡 = 两天出勤一个夜班）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from typing import Any, Mapping

ATTENDANCE_POLICY_PATH_ENV = "BIZHUB_ATTENDANCE_POLICY_PATH"
CAPABILITY_PREFIX = "attendance.policy."
CONTRIBUTION_SYMBOL = "attendance_policy_payload"

DEFAULT_MORNING_LATE_GRACE_MINUTES = 10


@dataclass(frozen=True)
class AttendanceDepartment:
    name: str
    employee_names: frozenset[str] = frozenset()
    source_department_contains: str = ""
    night_shift: bool = False
    night_shift_label: str = ""


@dataclass(frozen=True)
class AttendancePolicy:
    morning_late_grace_minutes: int
    excluded_employee_names: frozenset[str]
    departments: tuple[AttendanceDepartment, ...]
    source: str
    contract_notes: Mapping[str, str] = field(default_factory=dict)


def _string_set(value: Any) -> frozenset[str]:
    if not isinstance(value, list):
        return frozenset()
    return frozenset(text for item in value if (text := str(item).strip()))


def _department(value: Any) -> AttendanceDepartment:
    if not isinstance(value, dict) or not str(value.get("name") or "").strip():
        raise ValueError("attendance policy department needs a name")
    return AttendanceDepartment(
        name=str(value["name"]).strip(),
        employee_names=_string_set(value.get("employee_names")),
        source_department_contains=str(value.get("source_department_contains") or "").strip(),
        night_shift=value.get("night_shift") is True,
        night_shift_label=str(value.get("night_shift_label") or "").strip(),
    )


def policy_from_payload(payload: Any, *, source: str) -> AttendancePolicy:
    if not isinstance(payload, dict):
        raise ValueError("attendance policy config must be a JSON object")
    try:
        grace_minutes = int(payload.get("morning_late_grace_minutes", DEFAULT_MORNING_LATE_GRACE_MINUTES))
    except (TypeError, ValueError):
        grace_minutes = DEFAULT_MORNING_LATE_GRACE_MINUTES
    notes = payload.get("contract_notes")
    return AttendancePolicy(
        morning_late_grace_minutes=max(grace_minutes, 0),
        excluded_employee_names=_string_set(payload.get("excluded_employee_names")),
        departments=tuple(_department(item) for item in payload.get("departments") or []),
        source=source,
        contract_notes={str(k): str(v) for k, v in notes.items()} if isinstance(notes, dict) else {},
    )


def _registry_policy() -> AttendancePolicy | None:
    from backend.architecture.profile_registry import get_runtime_registry

    registry = get_runtime_registry()
    found: list[tuple[str, Any]] = []
    for module in registry.payload.get("modules", []):
        capability = f"{CAPABILITY_PREFIX}{module['module_id']}"
        if capability in (module.get("capabilities") or {}).get("provides", []):
            found.append((module["module_id"], registry.resolve_capability(capability, CONTRIBUTION_SYMBOL)()))
    if len(found) > 1:
        raise ValueError(f"attendance_policy_provider_count:{len(found)}")
    if not found:
        return None
    module_id, payload = found[0]
    return policy_from_payload(payload, source=module_id)


_POLICY_CACHE: tuple[Any, AttendancePolicy | None] | None = None


def clear_attendance_policy_cache() -> None:
    global _POLICY_CACHE
    _POLICY_CACHE = None


def configured_attendance_policy() -> AttendancePolicy | None:
    """部署文件优先，其次企业模块交的规则；都没有就是空规则。"""

    global _POLICY_CACHE
    config_path = os.getenv(ATTENDANCE_POLICY_PATH_ENV, "").strip()
    path = Path(config_path) if config_path else None
    if path is not None and path.exists():
        stat = path.stat()
        key: Any = (str(path), stat.st_mtime_ns, stat.st_size)
    else:
        from backend.architecture.profile_registry import get_runtime_registry

        path = None
        key = id(get_runtime_registry())
    if _POLICY_CACHE is not None and _POLICY_CACHE[0] == key:
        return _POLICY_CACHE[1]
    if path is not None:
        policy = policy_from_payload(json.loads(path.read_text(encoding="utf-8")), source=str(path))
    else:
        policy = _registry_policy() or policy_from_payload({}, source="default")
    _POLICY_CACHE = (key, policy)
    return policy


def get_attendance_policy() -> AttendancePolicy:
    policy = configured_attendance_policy()
    if policy is None:
        from .owner import AttendanceOwnerError

        raise AttendanceOwnerError("attendance_policy_not_configured", "考勤未启用：企业还没配置考勤规则")
    return policy


def get_excluded_attendance_employee_names() -> frozenset[str]:
    return get_attendance_policy().excluded_employee_names


def get_morning_late_grace_minutes() -> int:
    return get_attendance_policy().morning_late_grace_minutes


def is_excluded_attendance_employee(employee_name: str) -> bool:
    return employee_name.strip() in get_attendance_policy().excluded_employee_names


def attendance_department_rule(employee_name: str, department: str) -> AttendanceDepartment | None:
    name = employee_name.strip()
    raw_department = department.strip()
    for rule in get_attendance_policy().departments:
        if name in rule.employee_names:
            return rule
        if rule.source_department_contains and rule.source_department_contains in raw_department:
            return rule
    return None


def department_rule_by_name(display_department: str) -> AttendanceDepartment | None:
    return next((rule for rule in get_attendance_policy().departments if rule.name == display_department), None)


def display_attendance_department(employee_name: str, department: str) -> str:
    rule = attendance_department_rule(employee_name, department)
    return rule.name if rule else department.strip()


def is_night_shift_attendance_employee(employee_name: str, department: str) -> bool:
    rule = attendance_department_rule(employee_name, department)
    return bool(rule and rule.night_shift)
