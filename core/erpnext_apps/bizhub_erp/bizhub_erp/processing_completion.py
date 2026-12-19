"""Formal output and completion semantics for one processing pickup cycle.

Both finished slice repack vouchers and confirmed internal byproduct outputs
(Processing Task ``seed_quantity``) complete a pickup cycle across queue,
monthly statistics, and attention checks. Yield samples only include regular
specified finished outputs.
"""

from datetime import date

import frappe

from bizhub_erp.native_attention import day
from bizhub_erp.production_config import term

TASK = "Processing Task"
PICKUP = "Stock Entry"


def records(doctype, filters, fields, order_by="name asc"):
    return frappe.get_list(doctype, filters=filters, fields=fields, order_by=order_by, page_length=0)


def seed_completions(company=None, through=None):
    """Confirmed internal byproduct tasks: quantity > 0, not voided, linked to a submitted pickup."""
    rows = frappe.get_all(TASK, filters={
        "docstatus": ["<", 2], "voided": 0, "seed_quantity": [">", 0],
        "batch": ["is", "set"], "pickup_stock_entry": ["is", "set"],
    }, fields=["name", "business_date", "batch", "pickup_stock_entry", "seed_quantity",
               "seed_quantity_confirmed_date", "operation", "spec"],
        order_by="business_date asc, creation asc")
    if rows:
        pickups = frappe.get_all(PICKUP, filters={
            "name": ["in", list({row["pickup_stock_entry"] for row in rows})],
            "docstatus": 1, **({"company": company} if company else {}),
        }, pluck="name", page_length=0)
        linked = set(pickups)
        rows = [row for row in rows if row["pickup_stock_entry"] in linked]
    completions = []
    for row in rows:
        finished = day(row.seed_quantity_confirmed_date) or day(row.business_date)
        if finished and (through is None or finished <= through):
            completions.append({**row, "day": finished, "quantity": int(row["seed_quantity"]),
                                "reference_doctype": TASK, "reference_name": row.name})
    return completions


def cycle_seeds(completions, pickup, batch):
    """Confirmed byproduct completions linked to the same pickup voucher and batch."""
    return [row for row in completions if row["pickup_stock_entry"] == pickup and row["batch"] == batch]


def cycle_window(pickups, pickup):
    """Cycle date window [pickup_day, next_pickup_day_for_same_item)."""
    later = [row["day"] for row in pickups if row["crystal"] == pickup["crystal"] and row["day"] > pickup["day"]]
    return pickup["day"], min(later) if later else None


def cycle_cutting(cutting, pickup, start, end):
    """Cutting output vouchers for this cycle: explicit link first, date-window fallback for legacy rows."""
    return [row for row in cutting if row["crystal"] == pickup["crystal"] and (
        row.get("pickup") == pickup["reference_name"]
        or (not row.get("pickup") and start <= row["day"] and (end is None or row["day"] < end)))]


def cycle_output(cutting, seeds):
    """Formal output for one pickup cycle: finished slices first, otherwise internal byproduct quantity."""
    quantity = sum(sum(row["amounts"].values()) for row in cutting)
    seed_quantity = sum(row["quantity"] for row in seeds)
    if quantity > 0:
        return {"completed": True, "quantity": quantity, "unit": term("slice_unit"), "seed_quantity": seed_quantity,
                "finished_date": max(row["day"] for row in cutting)}
    if seed_quantity > 0:
        return {"completed": True, "quantity": seed_quantity, "unit": term("byproduct_unit"), "seed_quantity": seed_quantity,
                "finished_date": max(row["day"] for row in seeds)}
    return {"completed": False, "quantity": None, "unit": None, "seed_quantity": 0, "finished_date": None}


def processing_cycles(pickups, cutting, seeds, through, year=None):
    """Shared pickup cycle, latest operation, and formal output projection."""
    tasks = records(TASK, {"docstatus": ["<", 2], "voided": 0, "batch": ["is", "set"],
                           "business_date": ["<=", through or date.max]},
                    ["name", "batch", "business_date", "operation", "pickup_stock_entry"],
                    order_by="business_date asc, creation asc")
    tasks_by_batch = {}
    for task in tasks:
        tasks_by_batch.setdefault(task.batch, []).append(task)
    pickups_by_batch = {}
    for row in pickups:
        pickups_by_batch.setdefault(row["batch"], []).append(row)

    def in_cycle(task, pickup, start, end):
        if task.pickup_stock_entry:
            return task.pickup_stock_entry == pickup["reference_name"]
        if not (start <= task.business_date and (end is None or task.business_date < end)):
            return False
        return sum(1 for row in pickups_by_batch.get(pickup["batch"], ())
                   if start <= row["day"] and (end is None or row["day"] < end)) == 1

    for pickup in pickups:
        if year is not None and pickup["day"].year != year:
            continue
        start, end = cycle_window(pickups, pickup)
        own = cycle_cutting(cutting, pickup, start, end)
        own_seeds = cycle_seeds(seeds, pickup["reference_name"], pickup["batch"])
        steps = [task for task in tasks_by_batch.get(pickup["batch"], ())
                 if task.business_date and in_cycle(task, pickup, start, end)]
        last = steps[-1] if steps else None
        yield pickup, last, own, cycle_output(own, own_seeds)
