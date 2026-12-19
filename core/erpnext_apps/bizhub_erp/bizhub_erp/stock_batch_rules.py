"""Trace a batch through submitted repacks without conflating similar labels."""

from collections import defaultdict

import frappe


def batch_label(number, item_code=None):
    number = str(number or "")
    prefix, separator, label = number.partition(":")
    return label if separator and (prefix == item_code or (item_code is None and prefix.startswith("BOS-INV-"))) else number


def repack_edges(rows, sources):
    sides = defaultdict(lambda: defaultdict(set))
    for row in rows:
        if batch := row["batch_no"]:
            label = batch_label(batch, row["item_code"]).upper()
            sides[row["voucher_no"], label.partition("@")[0]][row["type_of_transaction"]].add((batch, label))
    edges = defaultdict(set)
    for (voucher, _), side in sides.items():
        for source, label in side["Outward"]:
            if source not in sources:
                continue
            targets = {batch for batch, other in side["Inward"] if other == label or "@" not in label or "@" not in other}
            if targets - {source}:
                if len(side["Outward"]) > 1 and any("@" not in other for _, other in side["Inward"]):
                    edges[source].add((None, voucher))
                edges[source].update((target, voucher) for target in targets)
    return edges


def repack_paths(starts, edges):
    paths = {}
    for start in starts:
        batch, seen, path = start, {start}, []
        while successors := edges.get(batch):
            if len(successors) != 1:
                path = None
                break
            target, voucher = next(iter(successors))
            if not target or target in seen:
                path = None
                break
            path.append([batch, target, voucher])
            seen.add(target)
            batch = target
        paths[start] = path
    return paths


def guard_batch_rename(doc, method=None, old=None, new=None, merge=False):
	"""批次改名前的两道防线（Batch before_rename 钩子，页面原生改名和值班台写账入口共用；#4590）。

	批次按扩展包属性设置打开了改名，用来把已出库开单的写错批号一次改对（#4589，所有者 12-17 批）：
	1. 不许合并：两个批次的进出和估值会混在一起。
	2. 库存流水上还有老式纯文字批号（``Stock Ledger Entry.batch_no`` 是文字栏，改名不会跟着改）写着原名的不许改：
	   不然那几条流水就和批次断开了。16.61 新单据都挂批次包，这一栏空着。
	"""
	if merge:
		frappe.throw("批次不能合并：两个批次的进出和估值会混在一起")
	if old and frappe.db.exists("Stock Ledger Entry", {"batch_no": old}):
		frappe.throw(f"批次 {old} 还有老式库存流水直接写着批号（改名不会跟着改），不能改名")
