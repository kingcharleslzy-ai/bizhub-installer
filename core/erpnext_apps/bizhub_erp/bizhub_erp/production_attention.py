"""In-transaction production hard guards and authoritative workstation status writer."""

import re
from datetime import timedelta

import frappe
from frappe.utils import nowdate

from bizhub_erp.ledger_apply import BusinessRuleRejected, _is_frozen_migration
from bizhub_erp.native_attention import attention_paused, day, settings_for
from bizhub_erp.production_config import (
    code_of, is_completed_status, is_discarded_status, msg, normalize_attention_config, production_profile, status_roles,
)
from bizhub_erp.production_rules import growth_actual_run_filters, is_growth_receipt
from bizhub_erp.stock_attention import batch_label, batches, stock_for_batch
from bizhub_erp.stock_batch_rules import batch_label as display_batch_label

RUN = "Production Run"
LATE_BASIS = re.compile(r"(?:^|；)延后日：(\d{4}-\d{2}-\d{2})(?:；|$)")


def run_crystal_id(run: dict) -> str:
    suffix = f'-{run.get("workstation")}'
    run_no = run.get("run_no")
    return run_no if run_no.endswith(suffix) else run_no + suffix


def _growth_config():
    return normalize_attention_config(settings_for("growth"))


def formal_lift(run, lift_stage):
    events = run.get("events") or run.get("stages") or []
    return max((row for row in events if row.get("stage") == lift_stage and row.get("stage_date") and not row.get("voided")
                and row.get("source_kind") not in ("migration", "migration_only")),
               key=lambda row: day(row.get("stage_date")), default=None)


def forecast_due_date(run, config):
    cfg = normalize_attention_config(config)
    system = run.get("crystal_system")
    expected = day(run.get("expected_lift_date"))
    if not expected or system not in (cfg.get("systems") or ()):
        return None
    if cfg.get("secondarySystem") and system == cfg["secondarySystem"]:
        basis = LATE_BASIS.search(run.get("forecast_basis") or "")
        start = day(run.get("start_date"))
        deadline = day(basis[1]) if basis else start + timedelta(days=cfg["secondaryForecastDays"]) if start else None
    else:
        deadline = expected + timedelta(days=cfg["primaryForecastWindowDays"] + cfg["primaryForecastGraceDays"])
    return deadline + timedelta(days=1) if deadline else None


def _station_system(station, event_date, config):
    assignment = config.get("historicalFurnaces", {}).get(str(station))
    if assignment and event_date < day(assignment["from"]):
        return assignment["previous"]
    station_type = frappe.db.get_value("Workstation", station, "workstation_type")
    return (config.get("workstationSystems") or {}).get(station_type)


def _secondary_identity(label, config):
    cfg = normalize_attention_config(config)
    prefix = cfg.get("secondaryPrefix")
    if not prefix:
        return None
    return re.fullmatch(rf"{re.escape(prefix)}(\d+)-(\d+)(?:@.*)?", label)


def _run_company(run):
    floor = frappe.db.get_value("Workstation", run.get("workstation"), "plant_floor")
    return frappe.db.get_value("Plant Floor", floor, "company") if floor else None


def _exact_receipts(item_code, company, config, *, exclude=None, for_update=False):
    # Native batch IDs can include the item prefix and the inbound source cycle (@…).
    migrated_prefixes = tuple(production_profile()["keys"].get("migrated_receipt_prefixes") or ())
    batch = frappe.qb.DocType("Batch")
    query = (frappe.qb.from_(batch).select(batch.name, batch.batch_id)
             .where(batch.batch_id.like(item_code + "%") | batch.batch_id.like("%:" + item_code + "%")))
    if for_update:
        query = query.for_update()
    for name, label in query.run():
        if display_batch_label(label or name).partition("@")[0] == item_code:
            for entry, row in stock_for_batch(name, company, config["receiptTypes"], exclude=exclude, for_update=for_update):
                if row.get("t_warehouse") and (
                    is_growth_receipt(entry)
                    or (migrated_prefixes and entry.get("purpose") == "Material Receipt"
                        and str(entry.get("bizhub_source_key") or "").startswith(migrated_prefixes))
                ):
                    yield entry, name


def validate_secondary_receipt(doc, method=None):
    """提交生产入库前核对：入库工位要与正式工位类型相符，同一产出批次不能重复入库。"""
    config = _growth_config()
    if (_is_frozen_migration(doc) or not config or doc.get("stock_entry_type") not in (config.get("receiptTypes") or ())
            or not is_growth_receipt(doc) or not config.get("secondarySystem")):
        return
    items = [batch_label(batch).partition("@")[0] for row in doc.get("items") if row.get("t_warehouse")
             for batch in batches(row)]
    seen = set()
    for item in sorted(items):
        if not (identity := _secondary_identity(item, config)):
            continue
        station = identity[2]
        frappe.db.get_value("Workstation", station, "name", for_update=True)
        if _station_system(station, day(doc.posting_date), config) != config["secondarySystem"]:
            frappe.throw(msg("receipt_station_mismatch", item=item), BusinessRuleRejected)
        if item in seen or next(_exact_receipts(item, doc.company, config, exclude=doc.name, for_update=True), None):
            frappe.throw(msg("receipt_duplicate", item=item), BusinessRuleRejected)
        seen.add(item)


def _claim_received_batch(doc, lifted, config):
    cfg = normalize_attention_config(config)
    sample_prefix = production_profile()["keys"].get("sample_source_key_prefix") or ""
    if (not doc.get("run_no") or not doc.get("workstation")
            or (sample_prefix and str(doc.get("bizhub_source_key") or "").startswith(sample_prefix))):
        return
    item = run_crystal_id(doc)
    if not _secondary_identity(item, cfg):
        return
    frappe.db.get_value("Workstation", doc.workstation, "name", for_update=True)
    matches = {batch for entry, batch in _exact_receipts(item, _run_company(doc), cfg)
               if abs((day(entry.posting_date) - lifted).days) <= cfg["secondaryMatchDays"]}
    available = []
    for batch in sorted(matches):
        frappe.db.get_value("Batch", batch, "name", for_update=True)
        if not frappe.db.get_value(RUN, {"crystal_batch": batch, "docstatus": ["<", 2],
                                        "name": ["!=", doc.name]}, "name", for_update=True):
            available.append(batch)
    if len(available) == 1:
        doc.crystal_batch = available[0]


def validate_run(doc, method=None):
    """保存轮次时算预计关注日，并核对：工作站类型要对，同一产出批次不能挂两次完工。"""
    config = _growth_config()
    if not config:
        if attention_paused() or doc.get("docstatus") == 2:
            return
        prof = production_profile()
        complete_stage = prof["stages"]["complete"]
        batch = doc.get("crystal_batch")
        if batch and (is_completed_status(doc.get("status"), profile=prof) or formal_lift(doc, complete_stage)):
            frappe.db.get_value("Batch", batch, "name", for_update=True)
            for name in frappe.get_all(RUN, filters={
                "name": ["!=", doc.name], "crystal_batch": batch, "docstatus": ["<", 2],
            }, pluck="name"):
                other = frappe.get_doc(RUN, name)
                if is_completed_status(other.get("status"), profile=prof) or formal_lift(other, complete_stage):
                    frappe.throw(msg("run_duplicate_completion", batch=batch, name=name), BusinessRuleRejected)
        return
    # Compute forecast attention date even when attention is paused during imports.
    doc.bizhub_forecast_attention_date = forecast_due_date(doc, config)
    if attention_paused():
        return
    c_inv_st = code_of("secondary_invalid_station")
    if (doc.get("docstatus") == 2 or doc.get("status") == config["planStatus"] or is_discarded_status(doc.get("status"))
            or not doc.get("start_date") or (c_inv_st in (config.get("rules") or {})
                                             and day(doc.start_date) < day(config["rules"][c_inv_st]["from"]))):
        return
    if config.get("secondarySystem") and doc.get("crystal_system") == config["secondarySystem"]:
        events = doc.get("stages") or []
        latest = max((day(row.get("stage_date")) for row in events if not row.get("voided") and row.get("stage_date")),
                     default=day(doc.start_date))
        if _station_system(doc.workstation, latest, config) != config["secondarySystem"]:
            frappe.throw(msg("run_station_mismatch", station=doc.workstation), BusinessRuleRejected)
        if not doc.get("crystal_batch") and (lift := formal_lift(doc, config["liftStage"])):
            _claim_received_batch(doc, day(lift.stage_date), config)
    batch = doc.get("crystal_batch")
    if (batch and config.get("primarySystem") and doc.get("crystal_system") == config["primarySystem"]
            and formal_lift(doc, config["liftStage"])):
        frappe.db.get_value("Batch", batch, "name", for_update=True)
        for name in frappe.get_all(RUN, filters={
            "name": ["!=", doc.name], "crystal_batch": batch, "docstatus": ["<", 2],
        }, pluck="name"):
            if formal_lift(frappe.get_doc(RUN, name), config["liftStage"]):
                frappe.throw(msg("run_duplicate_completion", batch=batch, name=name), BusinessRuleRejected)


def refresh_workstations(stations, config, today):
    """工作站状态（炉台在长、换炉中、闲置……）只在这里写：生产轮次、计划、毛坯入库变了以后按库里现状重算。

    为什么只留这一处（所有者 12-09 批修 #4002）：以前读单写日报、写计划、写毛坯入库时自己先在保存前算一遍工作站状态
    一起写，扩展包在轮次保存后又按挂上的批次算一遍再写，一个事实两个写入点。曾发生毛坯先入库、提炉保存轮次才挂上批次时，
    扩展包算成闲置而读单用保存前旧轮次算成换炉中，两边冲突报“工作站已变化”导致提炉单滞留。工作站状态是从最近一轮和入库
    事实推出来的，跟着单据变就在这里重算。
    """
    from bizhub_erp.production_runs import _refresh_workstation_status

    production = (frappe.conf.get("bizhub_profile_pack") or {}).get("production")
    if not production:
        return
    receipts_by_company = {}
    for station in sorted({station for station in stations if station}):
        _refresh_workstation_status(station, production, today, config["receiptTypes"], receipts_by_company)


def on_run_changed(doc, method=None):
    """轮次或计划更新/作废后同事务重算工作站状态（#4002 唯一写口）。"""
    config = _growth_config()
    if not config or attention_paused():
        return
    before = doc.get_doc_before_save()
    stations = {doc.get("workstation"), before.get("workstation") if before else None}
    refresh_workstations(stations, config, day(nowdate()))


def _link_secondary_receipt_to_run(doc, batch, label, config):
    if doc.docstatus != 1 or not config.get("secondarySystem"):
        return
    match = _secondary_identity(label, config)
    inbound = day(doc.posting_date)
    if not match or not inbound:
        return
    station = match[2]
    item = label.partition("@")[0]
    match_days = timedelta(days=config.get("secondaryMatchDays", 0))
    # 先对全部同工位同编号匹配窗口内的有效轮次判唯一（含已挂批次的轮次），
    # 只有全部匹配轮次恰好唯一且未挂批次时才关联，避免双提炉时错挂到另一轮。
    runs = frappe.get_all(RUN, filters={
        "workstation": station, "crystal_system": config["secondarySystem"],
        "docstatus": ["<", 2], "status": ["not in", sorted(status_roles()["not_actual"])],
        **growth_actual_run_filters(),
    }, fields=["name", "run_no", "workstation", "crystal_batch", "docstatus"])
    matched_runs = []
    for row in runs:
        if not row.get("run_no") or run_crystal_id(row) != item:
            continue
        run_doc = frappe.get_doc(RUN, row.name)
        lift = formal_lift(run_doc, config["liftStage"])
        if lift and inbound - match_days <= day(lift.stage_date) <= inbound + match_days:
            matched_runs.append(run_doc)
    if len(matched_runs) == 1 and not matched_runs[0].get("crystal_batch") and matched_runs[0].docstatus == 0:
        run = frappe.get_doc(RUN, matched_runs[0].name, for_update=True)
        lift = formal_lift(run, config["liftStage"])
        if lift and not run.get("crystal_batch") and run.docstatus == 0:
            _claim_received_batch(run, day(lift.stage_date), config)
            if run.get("crystal_batch"):
                run.save(ignore_permissions=True)


def on_receipt_changed(doc, method=None):
    """入库单提交/作废/修改后关联次级批次并同事务重算工作站状态（#4002）。"""
    config = _growth_config()
    if not config or attention_paused() or doc.get("stock_entry_type") not in (config.get("receiptTypes") or ()):
        return
    if not is_growth_receipt(doc):
        return
    item_batches = {batch for row in (doc.get("items") or []) if row.get("t_warehouse") for batch in batches(row)}
    if not item_batches:
        return
    for batch in sorted(item_batches):
        _link_secondary_receipt_to_run(doc, batch, batch_label(batch), config)
    stations = set(frappe.get_all(RUN, filters={
        "crystal_batch": ["in", sorted(item_batches)], "docstatus": ["<", 2], **growth_actual_run_filters(),
    }, pluck="workstation"))
    refresh_workstations(stations, config, day(nowdate()))


def find_crystal_size(batch, identity):
    size = frappe.db.get_value("Production Run", {
        "crystal_batch": batch, "docstatus": ["<", 2],
    }, ["name", "run_size"], as_dict=True, order_by="start_date desc, creation desc, name desc")
    if not size and identity and identity.reference_doctype == "Production Run":
        size = frappe.db.get_value("Production Run", {
            "name": identity.reference_name, "docstatus": ["<", 2],
        }, ["name", "run_size"], as_dict=True)
    return size
