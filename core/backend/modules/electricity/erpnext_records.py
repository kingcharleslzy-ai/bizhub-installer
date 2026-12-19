"""Electricity Owner's ERPNext publication of a prepared SGCC snapshot."""

import base64
import json

from backend.modules.platform.operations.public import ErpClient


DOCTYPE = "Electricity Record"


async def sync_snapshot(plan, result, *, apply):
    actions = []
    stamp = plan.get("checked_at")
    stamp = stamp.replace(tzinfo=None).isoformat(sep=" ") if stamp else None
    source_key = plan["snapshot_sha256"]
    files = {}
    for company in plan["companies"]:
        account = {
            "company_key": company["company_key"], "account_name": company["display_name"],
            "account_label_masked": company["account_label_masked"], "user_id_tail": company["user_id_tail"],
        }
        for group, name, kind, day_field, result_key in (
            ("usage", "daily", "Daily", "usage_date", "daily_upserted"),
            ("balance", "balance", "Daily", "snapshot_date", "balance_upserted"),
            ("summary", "monthly", "Monthly", "period_month", "monthly_upserted"),
            ("bill", "bill", "Monthly", "period_month", "bill_upserted"),
        ):
            for row in company[name]:
                day = str(row[day_field]) + ("-01" if kind == "Monthly" else "")
                ref = f"{account['company_key']}:{group}:{day}"
                # The collector's existing redacted plan preserves each original source row.
                # The upstream snapshot itself can contain unmasked account text.
                # 原件只放这一行原值：哪次快照、几点采的已经记在单上的来源栏和采集时间栏；
                # 原值没变，原件内容就一样，不再每天重挂一份。
                original = json.dumps({"account": account, "source_row": json.loads(row.get("raw_json") or "{}")},
                                      ensure_ascii=False, sort_keys=True).encode()
                files[ref] = {"file_name": f"sgcc-{group}-{day}.json", "content": base64.b64encode(original).decode()}
                actions.append({
                    "op": "office_sync", "doctype": DOCTYPE, "ref": ref, "doc": {},
                    "account": account, "kind": kind, "date": day, "group": group, "row": row,
                    "source": source_key, "collected_at": stamp, "attachments": [ref],
                })
                result[result_key] += int(apply)
    counts = plan.get("counts") or {}
    batch_ref = f"electricity-batch:sgcc:{source_key}"
    batch = {
        "op": "office_sync", "doctype": "Note", "ref": batch_ref, "attachments": [batch_ref],
        "doc": {"bizhub_source_key": batch_ref, "public": 1, "title": f"国网同步 {(stamp or '')[:10]}".strip(),
                "content": "国网同步来源", "bizhub_electricity_checked_at": stamp,
                "bizhub_electricity_snapshot_sha256": source_key, "bizhub_electricity_batch_status": plan["status"],
                "bizhub_electricity_batch_ok": int(bool(plan["ok"])),
                "bizhub_electricity_company_count": counts.get("companies", 0),
                "bizhub_electricity_daily_count": counts.get("daily_rows", 0),
                "bizhub_electricity_month_count": counts.get("monthly_rows", 0)},
    }
    raw_summary = json.dumps(plan.get("summary") or {}, ensure_ascii=False, sort_keys=True).encode()
    files[batch_ref] = {"file_name": "sgcc-snapshot-summary.json", "content": base64.b64encode(raw_summary).decode()}
    actions.append(batch)
    response = await ErpClient.from_settings().office_sync(actions, apply=apply, files=files)
    result["payables"] = await sync_bill_payables(preview_plan=None if apply else plan)
    result.update(
        accounts_upserted=len(plan["companies"]) if apply else 0,
        duplicate_snapshot=response["status"] == "already_done",
        batch_id=response.get("created", {}).get(batch_ref) if apply else None,
        readback=response.get("created", {}) if apply else {},
    )
    return result


def _month_end(month: str) -> str:
    from calendar import monthrange

    year, number = int(month[:4]), int(month[5:7])
    return f"{month[:7]}-{monthrange(year, number)[1]:02d}"


async def sync_bill_payables(*, preview_plan):
    """电费每月记一笔应付：国网月账单每家每月一张原生应付单，经采购记账入口开（同一来源重交不重开，金额变了改原单）。

    所有者 2026-11-17 原话：“全部按推荐”（A1 第 13 条：电费每月记一笔应付）。
    起算账期、电费货品、供电单位是企业参数（``electricity.policy``），企业没给就不开应付。
    付款主体按本公司主体登记认（采集里的户名简称 → 登记的全称）；供应方是主档里按企业参数的供电单位名称认到的唯一一家，
    不唯一就不开、写明原因。以后新记的国网进项票按先后自动挂上（应付单开出前已记的老票不自动挂）；预存电费的付款等银行流水导入后再挂。
    """
    import json

    from backend.modules.master_data.public import installed_master_data_policy

    from datetime import date

    from .policy import electricity_policy

    params = electricity_policy()
    if not (params.payable_from_month and params.payable_item and params.power_supplier):
        return {"status": "not_configured", "problems": []}
    # 一次快照只带每家最近一个月的账单；更早的月账单已经记在电费读数（Electricity Record）上。
    # 执行和重试只用办公写口已记的各户月账单。
    # 没有账单明细的月份（7 月才开始采账单）用国网月汇总的电费金额开，备注写明依据（总管 11-28 定：
    # “这个月没有账单明细，就用月汇总的金额开”；两样都有的月份金额一分不差，和国网每月两张进项票之和也对得上）。
    meters, points = await read_points(start_date=date.fromisoformat(params.payable_from_month + "-01"), groups=("bill", "summary"))
    tails = {meter.company_key: meter.user_id_tail for meter in meters}
    monthly = {group: {(row.company_key, row.period_month): vars(row) for row in rows}
               for group, rows in points.items()}
    if preview_plan is not None:
        # 办公预览回滚：分户、分月、分组，只预演办公写口能接受的版本。
        stamp = preview_plan.get("checked_at")
        stamp = stamp.replace(tzinfo=None) if stamp else None
        for company in preview_plan["companies"]:
            key = company["company_key"]
            for group, collection in (("summary", "monthly"), ("bill", "bill")):
                for row in company[collection]:
                    period = (key, row["period_month"])
                    previous = monthly[group].get(period, {}).get("collected_at")
                    if not previous or (stamp and stamp >= previous):
                        monthly[group][period] = row
                        tails[key] = company.get("user_id_tail") or tails.get(key)
    bills = {period: {**row, "total_charge_yuan": row["charge_yuan"],
                      "basis": f"依据：电费月汇总（{row.get('begin_date') or '?'} 至 {row.get('end_date') or '?'}，"
                               f"抄表 {row.get('meter_read_time') or '?'}），无账单明细"}
             for period, row in monthly["summary"].items() if row.get("charge_yuan")}
    bills.update(monthly["bill"])

    lines, problems = [], []
    policy = installed_master_data_policy()
    for (key, month), row in sorted(bills.items()):
        entity = policy.own_company_label(key)
        amount = row.get("total_charge_yuan")
        if len(month) != 7 or month < params.payable_from_month or amount is None or float(amount) <= 0:
            continue
        if not entity:
            problems.append(f"电费户“{key}”认不到本公司主体，{month} 账单没开应付")
            continue
        day = str(row.get("end_date") or "")[:10] or _month_end(month)
        line = {
            "item_code": params.payable_item, "item_name": params.payable_item, "qty": 1, "uom": "Nos",
            "amount": round(float(amount), 2), "entity": entity, "posting_date": day, "bill_date": day,
            "source_key": f"electricity-bill:{key}:{month}",
            "description": f"国网 {month} 电费（户号尾号 {tails.get(key) or '未知'}）" + (f"；{row['basis']}" if row.get("basis") else ""),
        }
        version = None if preview_plan is not None else {"name": row["id"], "modified": str(row["updated_at"])}
        lines.append((line, version))
    if not lines:
        return {"status": "nothing", "problems": problems}
    client = ErpClient.from_settings()
    suppliers = await client.list("Supplier", fields=["name"], filters=[["supplier_name", "=", params.power_supplier], ["disabled", "=", 0]])
    if len(suppliers) != 1:
        problems.append(f"主档里供电单位“{params.power_supplier}”有 {len(suppliers)} 家，不唯一，电费应付没开")
        return {"status": "blocked", "problems": problems}
    from backend.modules.platform.operations.public import LedgerError, LedgerUnavailable

    # 每家每月各交一次：采购记账入口一次交多行时，只要有一行是被后来的更正取代的旧话、另一行又变了，
    # 整批都拦下交人核对；电费每次都把起算月以来所有月份带上，合成一批的话一个月卡住，以后每个月都开不出来。
    from collections import Counter

    docs, statuses = {}, Counter()
    for line, version in lines:
        line["supplier"] = suppliers[0]["name"]
        # 电费是预存的：月初先付、月底出账单，开应付单时把还没挂的预存付款挂上（allocate_advances）。
        payload = {"lines": [line], "basis": "国网月账单（电费采集）", "preview": preview_plan is not None,
                   "allocate_advances": True}
        if version:
            payload["electricity_record"] = version
        try:
            response = await client.call("bizhub_erp.procurement_money.put_purchase_lines",
                                         payload=json.dumps(payload, ensure_ascii=False)) or {}
        except (LedgerError, LedgerUnavailable) as exc:
            # 电费读数已经记好，应付没开成不回滚读数：把原因原样带回同步结果，健康检查和值班看得到。
            problems.append(f"{line['source_key']} 电费应付没开成：{exc}")
            statuses["failed"] += 1
            continue
        statuses[str(response.get("status"))] += 1
        if response.get("name"):
            docs[line["source_key"]] = response["name"]
    status = "failed" if set(statuses) == {"failed"} else "partial" if statuses["failed"] else (
        next(iter(statuses)) if len(statuses) == 1 else "mixed")
    return {"status": status, "statuses": dict(statuses), "docs": docs, "problems": problems}


async def read_points(*, company_key=None, start_date=None, end_date=None, groups=None):
    from datetime import date, datetime
    from types import SimpleNamespace

    groups = groups or ("usage", "balance", "summary", "bill")
    filters = []
    if company_key:
        filters.append(["company_key", "=", company_key])
    if start_date:
        filters.append(["record_date", ">=", start_date.isoformat()])
    if end_date:
        filters.append(["record_date", "<=", end_date.isoformat()])
    if len(groups) == 1:
        filters.append([f"{groups[0]}_source_key", "is", "set"])
    meters, points = {}, {group: [] for group in groups}
    fields = {
        "usage": ("total_usage_kwh", "tip_usage_kwh", "peak_usage_kwh", "flat_usage_kwh", "valley_usage_kwh", "charge_yuan"),
        "balance": ("account_balance_yuan", "balance_amount_due_yuan", "as_of_text"),
        "summary": ("summary_total_usage_kwh", "summary_charge_yuan", "summary_begin_date", "summary_end_date", "meter_read_time"),
        "bill": ("bill_total_usage_kwh", "bill_begin_date", "bill_end_date", "bill_tip_usage_kwh", "bill_peak_usage_kwh",
                 "bill_flat_usage_kwh", "bill_valley_usage_kwh", "total_charge_yuan", "year_usage_kwh",
                 "year_charge_yuan", "amount_due_yuan", "power_factor_adjustment_yuan",
                 "transformer_loss_usage_kwh", "transformer_loss_charge_yuan", "bill_analysis_json"),
    }
    selected = ["name", "company_key", "account_name", "account_label_masked", "user_id_tail", "record_date", "modified"]
    for group in groups:
        selected.extend((f"{group}_source_key", f"{group}_fields", f"{group}_collected_at", *fields[group]))
    rows = await ErpClient.from_settings().list(DOCTYPE, fields=selected, filters=filters, order_by="record_date desc, company_key asc")
    for row in rows:
        key = row["company_key"]
        modified = datetime.fromisoformat(row["modified"])
        meters.setdefault(key, SimpleNamespace(id=key, company_key=key, display_name=row.get("account_name"),
                          account_label_masked=row.get("account_label_masked"),
                          user_id_tail=row.get("user_id_tail"), last_seen_at=modified))
        for group in groups:
            if not row.get(f"{group}_source_key"):
                continue
            present = (row.get(f"{group}_fields") or "").split(",")
            values = {column.removeprefix("summary_").removeprefix("bill_").removeprefix("balance_"):
                      row.get(column) if column in present else None for column in fields[group]}
            for name in ("begin_date", "end_date"):
                if values.get(name):
                    values[name] = date.fromisoformat(values[name])
            stamp = row.get(f"{group}_collected_at")
            points[group].append(SimpleNamespace(
                id=row["name"], company_key=key, usage_date=date.fromisoformat(row["record_date"]),
                snapshot_date=date.fromisoformat(row["record_date"]), period_month=row["record_date"][:7],
                collected_at=datetime.fromisoformat(stamp) if stamp else None, updated_at=modified,
                raw_json=values.pop("analysis_json", None) or "{}", **values,
            ))
    return sorted(meters.values(), key=lambda meter: meter.company_key), points



async def read_batches():
    from datetime import datetime
    from types import SimpleNamespace

    keys = {
        "name": "id", "creation": "imported_at", "bizhub_electricity_checked_at": "checked_at",
        "bizhub_electricity_batch_status": "status", "bizhub_electricity_batch_ok": "ok",
        "bizhub_electricity_company_count": "company_count", "bizhub_electricity_daily_count": "daily_points",
        "bizhub_electricity_month_count": "month_points",
    }
    rows = await ErpClient.from_settings().list("Note", fields=list(keys),
        filters=[["bizhub_electricity_checked_at", "is", "set"]],
        order_by="bizhub_electricity_checked_at desc, creation desc")
    return [SimpleNamespace(**{
        target: datetime.fromisoformat(row[key]) if target in ("checked_at", "imported_at") else row.get(key)
        for key, target in keys.items()
    }, source_system="sgcc_95598", notes="") for row in rows]
