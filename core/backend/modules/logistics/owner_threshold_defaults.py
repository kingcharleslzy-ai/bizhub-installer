"""This module's own threshold defaults for the platform ``owner_thresholds`` table.

Exported as ``OWNER_THRESHOLD_DEFAULTS`` through ``logistics.read``;
the platform reads it from the Runtime Registry (``owner_threshold("logistics", key)``
and the seed pack), so nothing imports this file directly.
"""

from __future__ import annotations

from typing import Any

from backend.modules.material_inventory.public import logistics_policy


def OWNER_THRESHOLD_DEFAULTS() -> dict[str, dict[str, Any]]:
    """Return this module's tolerance defaults, read at call time.

    Each entry carries its value as a literal right here -- callers read it
    through ``owner_threshold("logistics", key)``, so a key needs no module
    constant and no per-key accessor.  ``"source"`` is optional and only
    feeds the seeding pack's row note.
    """

    return {
        "sf_sending_attribution_grace_hours": {
            "value": 1.0,
            "unit": "hours",
            "note": "顺丰下单后等待销售群发货单证据的归属宽限",
            "source": "logistics/owner_threshold_defaults.py",
        },
        "customer_return_attribution_window_days": {
            "value": 7,
            "unit": "days",
            "note": "客户退货寄件人归属的签收前后窗口",
            "source": "logistics/owner_threshold_defaults.py",
        },
        "waybill_wechat_form_lookback_hours": {
            "value": 24,
            "unit": "hours",
            "note": "运单缺微信发货单核对时回看微信消息的时长",
            "source": "logistics/owner_threshold_defaults.py",
        },
        **logistics_policy().threshold_defaults,
    }


__all__ = ["OWNER_THRESHOLD_DEFAULTS"]
