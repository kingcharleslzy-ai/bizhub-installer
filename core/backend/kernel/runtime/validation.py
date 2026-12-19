"""成品入库前异常检测。

不再持有加工工序顺序表：同一晶体常被切成多片/多条后分头加工，进度不一属
正常（用户 2026-09-29 裁定不做写入时的顺序校验），旧表已删除。
"""

from datetime import date, timedelta


def check_finished_product(
    spec: str,
    quantity: int,
    product_date: date,
) -> list[str]:
    """检查成品记录入库前的异常。返回 warning 字符串列表。"""
    warnings = []
    today = date.today()

    # 1. 日期
    if product_date > today:
        warnings.append(f"[warning: future_date={product_date}]")

    # 2. 数量异常
    if quantity > 2000:
        warnings.append(f"[warning: quantity_too_large={quantity}]")
    elif quantity <= 0:
        warnings.append(f"[warning: quantity_invalid={quantity}]")

    return warnings
