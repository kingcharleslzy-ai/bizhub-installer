"""通用时间口径：按信息来源决定单据上的日期以谁为准。

客户为每种来源登记一条规则（``SourceTimeRule``）。规则说“以消息时间为准”时，
该来源产生的所有发生日期字段（字段名为 ``date`` 或以 ``_date`` 结尾，声明的例外除外，
例如客户要求的交期）一律取消息日期；单据上识别出的日期只作参考记入审计，不写入、
也不因与消息日期不同而向人提问。没写日期的，按消息时间补（而不是处理时间）。
没有登记规则的来源保持原样（单据日期为准）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

_DATE_FIELD = re.compile(r"(?:^|_)date$")
_BUSINESS_TZ = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class SourceTimeRule:
    """一种来源的时间口径：``source_prefix`` 如 ``"wechat:"``。"""

    source_prefix: str
    message_time_wins: bool = True
    exempt_fields: frozenset[str] = field(default_factory=frozenset)

    def governs(self, name: str) -> bool:
        return bool(_DATE_FIELD.search(name)) and name not in self.exempt_fields


@dataclass(frozen=True)
class SourceTime:
    rule: SourceTimeRule
    message_at: datetime

    @property
    def day(self) -> str:
        return self.message_at.date().isoformat()


def source_time_for(
    rules: Iterable[SourceTimeRule] | None,
    source_refs: Iterable[str],
    source_catalog: Mapping[str, Mapping[str, Any]],
) -> SourceTime | None:
    """全部来源同属一条“消息时间为准”的规则时，返回最早一条消息的时间。"""

    refs = [str(ref) for ref in source_refs]
    for rule in rules or ():
        if not rule.message_time_wins or not refs or not all(ref.startswith(rule.source_prefix) for ref in refs):
            continue
        times = []
        for ref in refs:
            raw = (source_catalog.get(ref) or {}).get("occurred_at")
            try:
                moment = datetime.fromisoformat(str(raw))
            except (TypeError, ValueError):
                continue
            times.append(moment if moment.tzinfo else moment.replace(tzinfo=_BUSINESS_TZ))
        if times:
            return SourceTime(rule=rule, message_at=min(times))
    return None


def apply_message_time(facts: Any, source_time: SourceTime, path: str = "") -> list[dict[str, Any]]:
    """把事实里的发生日期改成消息日期；返回被替换的原值（只作参考）。"""

    changed: list[dict[str, Any]] = []
    if isinstance(facts, dict):
        for key, value in facts.items():
            here = f"{path}.{key}" if path else key
            if isinstance(value, (dict, list)):
                changed += apply_message_time(value, source_time, here)
            elif source_time.rule.governs(str(key)) and value not in (None, "") and str(value)[:10] != source_time.day:
                changed.append({"field": here, "document_value": value, "basis": "message_time_is_business_date"})
                facts[key] = source_time.day
    elif isinstance(facts, list):
        for index, item in enumerate(facts):
            changed += apply_message_time(item, source_time, f"{path}[{index}]")
    return changed


def is_message_time_field(field_path: Any, source_time: SourceTime | None) -> bool:
    if source_time is None:
        return False
    parts = re.split(r"[./\[\]]+", str(field_path or "").strip("/"))
    last = next((part for part in reversed(parts) if part and not part.isdigit()), "")
    return source_time.rule.governs(last)
