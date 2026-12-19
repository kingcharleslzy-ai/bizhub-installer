"""Office electricity totals, balances and detail over native meter records."""

import json
from calendar import monthrange
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from math import isfinite

import frappe
from frappe.utils import getdate, nowdate

from bizhub_erp.office_records import ELECTRICITY, ELECTRICITY_FIELDS

from .. import attachments

GROUP_FIELDS = {
    **{group: tuple(fields.values()) for group, fields in ELECTRICITY_FIELDS.items()},
    "bill": (*ELECTRICITY_FIELDS["bill"].values(), "bill_analysis_json"),
}
FIELDS = [
    "name", "company_key", "account_name", "account_label_masked", "user_id_tail", "record_date", "record_kind",
    *(field for group, fields in GROUP_FIELDS.items()
      for field in (f"{group}_source_key", f"{group}_fields", f"{group}_collected_at", *fields)),
]
COLUMNS = [
    {"fieldname": "month", "label": "账期", "fieldtype": "Data", "width": 110},
    {"fieldname": "usage", "label": "用电（度）", "fieldtype": "Float", "width": 130},
    {"fieldname": "charge", "label": "电费（元）", "fieldtype": "Currency", "width": 130},
]


def _rows(filters):
    return frappe.get_list(ELECTRICITY, filters=filters, fields=FIELDS, page_length=0,
                           order_by="record_date desc, company_key asc, name asc")


def _values(row, group):
    if not row.get(f"{group}_source_key"):
        return {}
    fields = set((row.get(f"{group}_fields") or "").split(","))
    return {field: row[field] for field in GROUP_FIELDS[group] if field in fields}


def _number(value):
    if value in ("", None):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if isfinite(parsed) else None


def _round(value, digits):
    # Match Number.toFixed: round the actual binary value, with ties away from zero.
    return float(Decimal.from_float(value).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))


def _balance(row):
    values = _values(row, "balance")
    balance = _number(values.get("account_balance_yuan"))
    return balance if balance is not None else _number(values.get("balance_amount_due_yuan"))


def _monthly(records):
    months = {}
    for record in records:
        month = record.record_date.isoformat()[:7]
        total = months.setdefault(month, {"row_kind": "month", "month": month, "charge": 0, "usage": 0, "rows": []})
        bill, summary = _values(record, "bill"), _values(record, "summary")
        charge = _number(bill.get("total_charge_yuan"))
        usage = _number(summary.get("summary_total_usage_kwh"))
        if charge is None:
            charge = _number(summary.get("summary_charge_yuan"))
        if usage is None:
            usage = _number(bill.get("bill_total_usage_kwh"))
        total["charge"] += charge or 0
        total["usage"] += usage or 0
        total["rows"].append({
            "name": record.name, "company_key": record.company_key, "charge": charge, "usage": usage,
            "unitPrice": _round(charge / usage, 2) if charge is not None and usage else None,
        })
    result = list(months.values())
    for current, previous in zip(result, result[1:]):
        difference = current["charge"] - previous["charge"]
        current["comparison"] = {"month": previous["month"], "less": difference < 0, "amount": abs(difference)}
    return result


def _balance_history(rows):
    history = [{"name": row.name, "date": row.record_date, "amount": _balance(row), "change": None, "gap": 0}
               for row in rows]
    gaps = []
    for point, before in zip(history, history[1:]):
        point["gap"] = (point["date"] - before["date"]).days
        if point["amount"] is not None and before["amount"] is not None:
            point["change"] = _round(point["amount"] - before["amount"], 2)
        if point["gap"] >= 4:
            gaps.append({"from": before["date"] + timedelta(days=1), "to": point["date"] - timedelta(days=1),
                         "days": point["gap"] - 1})
    return history, gaps


def _average(recent, latest_month):
    values = [_values(row, "usage") for row in recent]
    charges = [amount for row in values if (amount := _number(row.get("charge_yuan"))) is not None][:7]
    charges = [amount for amount in charges if amount > 0]
    if charges:
        return sum(charges) / len(charges)
    usage = [amount for row in values[:7] if (amount := _number(row.get("total_usage_kwh"))) is not None and amount > 0]
    summary = _values(latest_month, "summary") if latest_month else {}
    monthly_charge = _number(summary.get("summary_charge_yuan"))
    monthly_usage = _number(summary.get("summary_total_usage_kwh"))
    if monthly_charge and monthly_charge > 0 and monthly_usage and monthly_usage > 0 and usage:
        return monthly_charge / monthly_usage * sum(usage) / len(usage)
    return None


def _meter(record, balances, recent, latest_month):
    history, gaps = _balance_history(balances)
    account_balance = _number(_values(balances[0], "balance").get("account_balance_yuan")) if balances else None
    arrears = None
    if account_balance is not None and account_balance < 0:
        for point in history:
            if point["amount"] is None or point["amount"] >= 0:
                break
            arrears = point["date"]
    average = _average(recent, latest_month)
    has_runway = account_balance is not None and account_balance >= 0 and average is not None
    return {
        "row_kind": "meter", "key": record.company_key, "account_name": record.account_name,
        "account_label_masked": record.account_label_masked, "user_id_tail": record.user_id_tail,
        "balance": history[0]["amount"] if history else None,
        "latest": history[0]["date"] if history else None, "history": history, "gaps": gaps,
        "topUp": next((point for point in history if (point["change"] or 0) > 0), None),
        "arrearsSince": arrears, "average": average,
        "remainingDays": _round(account_balance / average, 1) if has_runway else None,
        "low": has_runway and account_balance < 3 * average,
    }


def _month_range(value):
    try:
        first = date.fromisoformat(value + "-01")
    except (TypeError, ValueError):
        frappe.throw("请选择有效的用电月份")
    return first, first.replace(day=monthrange(first.year, first.month)[1])


def _json_value(value):
    try:
        return json.loads(value) if value else None
    except (ValueError, TypeError):
        return None


def _record_detail(record):
    sections = {group: {"stamp": record[f"{group}_collected_at"], "values": _values(record, group)}
                for group in GROUP_FIELDS if record[f"{group}_source_key"]}
    bill = sections.get("bill", {}).get("values", {})
    analysis = _json_value(bill.pop("bill_analysis_json", None))
    analysis = analysis if isinstance(analysis, dict) else {}
    lines = _json_value(bill.pop("line_items_json", None))
    return {"row_kind": "detail", "name": record.name, "company_key": record.company_key,
            "account_label_masked": record.account_label_masked, "user_id_tail": record.user_id_tail,
            "record_date": record.record_date, "sections": sections,
            "analysis": {"efficiency_score": _number(analysis.get("efficiency_score")),
                         "industry_ranking_percent": _number(analysis.get("industry_ranking_percent")),
                         "analysis_texts": analysis.get("analysis_texts") or []},
            "lineItems": lines if isinstance(lines, list) else [], "files": attachments(ELECTRICITY, record.name)}


def execute(filters=None):
    filters = filters or {}
    meter = filters.get("meter")
    if record := filters.get("record"):
        lookup = {"name": record}
        if meter:
            lookup["company_key"] = meter
        return COLUMNS, [_record_detail(row) for row in _rows(lookup)]
    if month := filters.get("month_detail"):
        lookup = {"record_kind": "Monthly", "record_date": ["between", _month_range(month)]}
        if meter:
            lookup["company_key"] = meter
        return COLUMNS, [_record_detail(row) for row in _rows(lookup) if row.summary_source_key or row.bill_source_key]

    records = _rows({})
    monthly = _monthly(row for row in records if row.record_kind == "Monthly"
                       and (row.summary_source_key or row.bill_source_key) and (not meter or row.company_key == meter))
    if not filters.get("page"):
        return COLUMNS, monthly

    today = getdate(nowdate())
    accounts, summaries = {}, {}
    readings, balances = defaultdict(list), defaultdict(list)
    all_readings = []
    for row in records:
        key = row.company_key
        accounts.setdefault(key, row)
        if row.record_kind == "Daily":
            if row.usage_source_key:
                all_readings.append(row)
                readings[key].append(row)
            if row.balance_source_key:
                balances[key].append(row)
        elif row.summary_source_key:
            summaries.setdefault(key, row)

    latest = all_readings[0].record_date if all_readings else None
    recent_start = (latest or today) - timedelta(days=29)
    first, last = _month_range(filters["month"]) if filters.get("month") else (recent_start, latest or today)
    daily = [{
        "row_kind": "day", "name": row.name, "company_key": row.company_key, "record_date": row.record_date,
        "usage": _values(row, "usage"), "balance": _balance(row),
    } for row in all_readings if first <= row.record_date <= last and (not meter or row.company_key == meter)]
    segments = {}
    for field in GROUP_FIELDS["usage"][:-1]:
        values = [value for row in daily if (value := _number(row["usage"].get(field))) is not None]
        segments[field] = sum(values) if values else None
    lag = (today - latest).days if latest else None
    summary = {"row_kind": "summary", "accounts": [
        {"key": key, "account_name": row.account_name, "user_id_tail": row.user_id_tail,
         "account_label_masked": row.account_label_masked} for key, row in accounts.items()],
        "latestDay": latest, "usageLag": lag, "usageDelayed": lag is None or lag > 2,
        "dailyRange": {"from": first, "to": last}, "segments": segments,
    }
    meters = [_meter(record, balances[key], [row for row in readings[key] if row.record_date >= recent_start],
                     summaries.get(key)) for key, record in accounts.items() if not meter or key == meter]
    return COLUMNS, [summary, *meters, *daily, *monthly]
