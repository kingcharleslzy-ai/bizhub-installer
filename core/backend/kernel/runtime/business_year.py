"""Shared business-year helpers for current live views."""

from datetime import date
from typing import Any

from sqlalchemy import and_

from backend.config import settings

BUSINESS_YEAR_SCOPE = settings.effective_business_year_scope


def get_business_year_scope() -> int:
    return int(settings.effective_business_year_scope)


def year_bounds(year: int | None = None) -> tuple[date, date]:
    scoped_year = int(year or get_business_year_scope())
    return date(scoped_year, 1, 1), date(scoped_year + 1, 1, 1)


def date_column_year_filter(column: Any, year: int | None = None):
    start, end = year_bounds(year)
    return and_(column >= start, column < end)


# 全站时间口径：北京时间（UTC+8，``settings.business_timezone``）。所有者 12-08 定：“客户端页面、后端的时间都要按照
# UTC+8 这个时区来设置”；协调员同日定只改进出口、历史数据不迁（迁存储风险大，还会碰 ERPNext 原生字段）。
# - 页面：一律按北京时间读和显示；不带时区的时刻当北京时间（和 ERPNext 站点一致）。两端只用共用的 parseServerTime。
# - 接口：交给页面的时刻一律带 +08:00，只经 ``business_iso()`` 出；不再交出不带时区的时刻。
# - 后端内部：业务时刻（群消息时间、ERPNext 站点时刻 creation/modified 等）不带时区＝北京时间；程序自己记的
#   老口径时刻（``utc_now()``，采集、决定、待办、心跳等，已存的历史就是这样）不带时区＝世界时，不迁，出接口时换。
#   拿“现在”比哪种就取哪种的现在（``business_now()`` / ``utc_now()``）；两种之间只经 ``business_time()``、``utc_time()`` 换。
# 为什么：12-08 值班台拿世界时的现在截北京时间的群消息时间，终点早于起点，一条也查不到（#3880 评论 7507443664）；
# #3888 上线回读，大屏把接口给的北京时间 14:59 当世界时显示成 22:59，考勤“最近成功”把站点 08:20 报成 16:20
# （#3880 评论 7509091251）。根子是同一个“不带时区”在后端、接口、页面各有各的意思。


def business_zone():
    from zoneinfo import ZoneInfo

    return ZoneInfo(settings.business_timezone)


def business_now():
    """业务时间（北京时间）的现在，不带时区：和群消息时间这类业务时刻比用它。"""
    from datetime import datetime

    return datetime.now(business_zone()).replace(tzinfo=None)


def business_time(value):
    """世界时（不带时区当世界时；带时区按它自己的）换成业务时间，不带时区。"""
    from datetime import UTC

    if value is None:
        return None
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)
    return aware.astimezone(business_zone()).replace(tzinfo=None)


def utc_time(value):
    """业务时间（不带时区当业务时间；带时区按它自己的）换成世界时，不带时区。"""
    from datetime import UTC

    if value is None:
        return None
    aware = value if value.tzinfo else value.replace(tzinfo=business_zone())
    return aware.astimezone(UTC).replace(tzinfo=None)


def business_aware(value, *, naive="business"):
    """任一时刻换成带业务时区（+08:00）的时刻；也收 ISO/站点字符串，认不出给 None。

    ``naive`` 说清不带时区的那一种是什么：``"business"``（业务时刻、ERPNext 站点时刻，默认）或 ``"utc"``
    （程序用 ``utc_now()`` 记的老口径时刻）。带时区的按它自己的。
    """
    from datetime import UTC, datetime

    if naive not in {"business", "utc"}:
        raise ValueError("naive_must_be_business_or_utc")
    if value is None or value == "":
        return None
    if not isinstance(value, datetime):
        try:
            value = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=business_zone() if naive == "business" else UTC)
    return value.astimezone(business_zone())


def business_iso(value, *, naive="business"):
    """交给页面的时刻只经这里出：带 +08:00 的 ISO 字符串，到秒。``naive`` 同 ``business_aware``。"""
    aware = business_aware(value, naive=naive)
    return aware.isoformat(timespec="seconds") if aware is not None else None
