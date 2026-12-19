"""Stable activation gate for logistics operations."""


from backend.architecture.enterprise_operations_public import PrivateOperationsModuleDisabledError
from backend.kernel.runtime.public import repository_root
from backend.modules.platform.agent_runtime.public import (
    runtime_module_is_enabled as _module_is_enabled,
    require_runtime_module_enabled as require_module_enabled,
)

MODULE_ID = "logistics"


def module_is_enabled(*, registry=None) -> bool:
    return _module_is_enabled(MODULE_ID, registry=registry)


def require_logistics_module_enabled(*, registry=None) -> None:
    require_module_enabled(MODULE_ID, "logistics_module_disabled", registry=registry)


def __getattr__(name: str):
    if name == "edit_datasets":
        from .edit_datasets import edit_datasets as _edit_datasets

        return _edit_datasets
    if name in {"build_logistics_anomalies", "logistics_todo_key"}:
        from . import logistics_service

        return getattr(logistics_service, name)
    if name == "extract_waybill_numbers":
        from .logistics_service import extract_waybill_numbers

        return extract_waybill_numbers
    if name == "OWNER_THRESHOLD_DEFAULTS":
        from . import owner_threshold_defaults as _owner_threshold_defaults

        return _owner_threshold_defaults.OWNER_THRESHOLD_DEFAULTS
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def logistics_todo_config():
    from backend.modules.material_inventory.public import logistics_policy

    return logistics_policy().attention


def attention_policy_contribution():
    from backend.modules.platform.agent_attention.public import AttentionPolicyContribution, rule_catalog
    from .logistics_service import BUSINESS_SHIPMENT_MISSING_WAYBILL, NATIVE_LOGISTICS_ATTENTION, shipment_waybill_resolved

    config = logistics_todo_config()
    start = config.get("from")
    # 所有者 2026-10-04 原话：“找不到，标成已确认没有单号吧”；2026-11-27 答“算，不催不报”（业务单缺快递单号也算）。
    # 资料缺失本身不是异常：只挂关注、不推送、不催补；查到了自动挂上，确认没有就标“已确认没有单号”。
    missing_material = {
        "business_shipment_missing_waybill", "receiving_shipment_business_attribution_missing",
        "sending_shipment_business_attribution_missing", "sf_waybill_missing_wechat_form",
    }
    return AttentionPolicyContribution(
        module_id="logistics",
        rules=rule_catalog("logistics", (
            (code, label, "", "", "运单", notification_class, hint)
            for code, (label, hint, notification_class) in NATIVE_LOGISTICS_ATTENTION.items()
        ), {code: {**({"native_from": start} if start else {}), **({"native_kind": "关注"} if code in missing_material else {}),
                   # 12-09 删掉“查不到再问所有者”：所有者 11-27 定缺快递单号算资料没齐、不催不报（owner-decisions 第三节），
                   # 原句“所有者最新指定……查不到再问”是 11-30 #3280 自拟的，查不到所有者原话。所有者自己知道无需单号的，在工作台点“确认无需快递单号”。
                   **({"duty_case_hint": "缺快递单号算资料没齐，不问所有者、不催（所有者 11-27）。"
                      "先核对正式原单、附近群消息和运单台账。销售单号明确时走统一更正 sales_money.delivery_note；委外、采购和库存按关联原单核实。"
                      "原单明确记了自提、客户自取、专车、同车带走或无需单号，就直接带回读交结果。"
                      "仍找不到就 finish outcome=shelved 先挂着（不用所有者回话，按他 11-27 的原话挂），summary 写查过哪些、还缺什么；"
                      "次日九点再核。不要无依据写成已确认没有单号。",
                       "duty_standing_hold": "所有者 11-27：缺快递单号算资料没齐，不催、不报异常。",
                       "duty_suggestions": ("确认无需快递单号（客户自提或专车，结案）", "暂等业务员补单号（转关注）"),
                       "duty_resolved": shipment_waybill_resolved} if code == BUSINESS_SHIPMENT_MISSING_WAYBILL else {})}
            for code in NATIVE_LOGISTICS_ATTENTION}),
    )


__all__ = [
    "PrivateOperationsModuleDisabledError",
    "attention_policy_contribution",
    "module_is_enabled",
    "require_logistics_module_enabled",
]
__all__.append("edit_datasets")
__all__.append("build_logistics_anomalies")
__all__.append("logistics_todo_key")
__all__.append("extract_waybill_numbers")


def external_sync_contribution():
    """Contribute this module's external-sync source to the operations shell."""
    from .external_sync import external_sync_contribution as provide

    return provide()


__all__.append("external_sync_contribution")


# Read-only symbols resolvable through "logistics.read"; append on demand, writer functions never enter.
__read_api__: tuple[str, ...] = (
    "OWNER_THRESHOLD_DEFAULTS",
)
__all__.append("OWNER_THRESHOLD_DEFAULTS")


def preview_module_action(**kwargs):
    from .action_preview import preview_module_action as preview

    return preview(**kwargs)


__all__.append("preview_module_action")


async def read_waybill_owner_matches(db, *, waybill_no, limit):
    from .logistics_service import read_waybill_owner_matches as read

    return await read(db, waybill_no=waybill_no, limit=limit)


__all__.append("read_waybill_owner_matches")
__read_api__ += ("read_waybill_owner_matches",)


async def shipment_references(db, *, waybills=None, recipient=None):
    from .logistics_service import shipment_references as read

    return await read(db, waybills=waybills, recipient=recipient)


__all__.append("shipment_references")
__read_api__ += ("shipment_references",)


async def shipment_rows(db, *, waybills):
    from .logistics_service import shipment_rows as read

    return await read(db, waybills=waybills)


__all__.append("shipment_rows")
__read_api__ += ("shipment_rows",)


def agent_contracts(*, identifier_grammar):
    from hashlib import sha256
    from pathlib import Path
    from backend.modules.platform.agent_runtime.public import AgentContribution

    sources = [Path(__file__).with_name(name) for name in ("public.py", "logistics_service.py")]
    root = repository_root() / "backend/modules"
    sources.extend([root / "material_inventory/logistics/policy.py", root / "material_inventory/logistics/receiving_attribution.py"])
    return AgentContribution(
        module_id=MODULE_ID,
        deterministic_source_hashes=tuple(
            (path.name, sha256(path.read_bytes()).hexdigest()) for path in sources
        ),
    )


__all__.append("agent_contracts")


def business_date_time(value):
    from .logistics_service import _business_date_time

    return _business_date_time(value)


__all__.append("business_date_time")
