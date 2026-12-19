"""全量历史站的主档写口：``ledger_apply.apply`` 里受限的几个“主档动作”（总管 11-25 定 A）。

只管四件事，判断（认哪一家、算不算同一个）留在后台负责方和模型：
- 取号 ``master_allocate``：主档编号只在这里发，用原生序号计数器（tabSeries，``getseries``）。后台按快照算好
  “应当拿到几号”一并送来，计数器此刻不是这个号的前一个就整批拒（别处刚建过），后台重读再来。
  已经有主档占着这个号就算办过（重放零写入）。
- 建档 ``master_insert``：只建主档类单据，必须带来源键；同一来源键已有就认它（重放、超时重交认回原档）。
- 子表行 ``master_rows``：别名、老编号、客供货品对照、联系人链接和电话，按指定栏位认“已有同一行”，删按行号。
- 改名、合并 ``master_rename``：原生改名（合并时原生把单据链接一并迁过去）。
字段改动用通用 ``set``，处理经过用通用 ``comment``，都在同一个请求、同一个事务里。

全量历史站上，客户、供应商、单位不许绕开取号直接 ``ensure`` 建（那样建出来的档没有编号，后台认不到会反复新建）。
"""

import frappe
from frappe.model.naming import getseries

NATIVE_HISTORY_FIELD = "bizhub_native_history_from"
SERIES = ("bizhub_party_id", "bizhub_unit_id", "bizhub_products", "bizhub_product_specs", "bizhub_material_items")
INSERT_DOCTYPES = ("Customer", "Supplier", "Contact", "Item", "Item Group", "UOM", "ToDo")
ROW_TABLES = {
	"Customer": ("bizhub_aliases", "bizhub_master_refs"),
	"Supplier": ("bizhub_aliases", "bizhub_master_refs"),
	"UOM": ("bizhub_aliases", "bizhub_master_refs"),
	"Item": ("bizhub_aliases", "bizhub_master_refs", "customer_items", "supplier_items"),
	"Item Group": ("bizhub_aliases",),
	"BizHub Vocabulary": ("bizhub_aliases",),
	"Contact": ("links", "phone_nos"),
}
# 单位也开放合并：用到它的货品、换算行、单据由原生合并改过去；编号、老编号、叫法由后台在同一请求里先挂到目标上。
RENAME_DOCTYPES = ("Customer", "Supplier", "Item Group", "UOM")
# 编号栏：客户、供应商、单位、产品类是单栏；规格、耗材在货品的老编号子表里。
ID_FIELDS = {"Customer": "bizhub_party_id", "Supplier": "bizhub_party_id", "UOM": "bizhub_unit_id",
	"Item Group": "bizhub_product_id"}
NUMBERED_ON_FULL_SITE = ("Customer", "Supplier", "UOM")
MASTER_OPS = ("master_allocate", "master_insert", "master_rows", "master_rename")


def native_history_from():
	"""库存设置“原生库存账起点”的原值（和后台 #2863 同一口径）：读库里原始值，空串、缺行、读成零日期或早于 1900 年
	都当没设。不用 get_single_value：这一栏空的时候框架会读成 0001-01-01，正式站会被误判成全量历史站。"""
	from frappe.utils import get_datetime

	value = frappe.db.get_singles_dict("Stock Settings").get(NATIVE_HISTORY_FIELD)
	if value in (None, ""):
		return None
	text = str(value)
	if text.startswith("0000-00-00"):
		return None
	try:
		return None if get_datetime(text).year < 1900 else value
	except Exception:
		frappe.throw("库存设置“原生库存账起点”读出的值不是日期")


def full_history_site() -> bool:
	"""库存设置“原生库存账起点”有值＝全量历史站（和后台同一个开关）。"""
	return native_history_from() is not None


@frappe.whitelist(methods=["GET", "POST"])
def counters() -> dict:
	"""各主档编号计数器的当前值（后台建快照时按它排新号）。"""
	from bizhub_erp.ledger_apply import WRITER_ROLE

	if WRITER_ROLE not in frappe.get_roles():
		frappe.throw("这个口子只给值班台／读单的接口账号用", frappe.PermissionError)
	return {name: int(frappe.db.get_value("Series", name, "current", order_by="name") or 0) for name in SERIES}


def _holders(action) -> list:
	holders = action.get("holders")
	if not isinstance(holders, list) or not holders:
		frappe.throw("取号要写明哪类主档会占这个号")
	for holder in holders:
		doctype = holder.get("doctype") if isinstance(holder, dict) else None
		if doctype not in ID_FIELDS and not (doctype in ("Item", "UOM") and holder.get("ref_table")) and not (
				doctype == "BizHub Vocabulary" and holder.get("purpose")):
			frappe.throw("取号的占号主档不对 " + str(doctype))
	return holders


def _held(holder, number) -> bool:
	if holder.get("purpose"):
		# 产品类这类“编号即稳定键”的词表值（用途 product、稳定键＝编号）。
		return bool(frappe.db.exists("BizHub Vocabulary", {"purpose": holder["purpose"], "value_key": str(number)}))
	if holder.get("ref_table"):
		return bool(frappe.db.exists("BizHub Master Ref", {"parenttype": holder["doctype"],
			"ref_table": holder["ref_table"], "ref_id": number}))
	return bool(frappe.db.exists(holder["doctype"], {ID_FIELDS[holder["doctype"]]: number}))


def _allocate(action, *, execute=False) -> bool:
	series, expect = action.get("series"), action.get("expect")
	if series not in SERIES or type(expect) is not int or expect <= 0:
		frappe.throw("取号要写明计数器和应得的号")
	if any(_held(holder, expect) for holder in _holders(action)):
		return True
	if execute:
		current = int(frappe.db.get_value("Series", series, "current", order_by="name", for_update=True) or 0)
		if current + 1 != expect:
			frappe.throw(f"主档编号已变（{series} 现为 {current}，本次应得 {expect}），请重新预览")
		if int(getseries(series, 1)) != expect:
			frappe.throw(f"主档编号取号读回不对（{series}），请重新预览")
	return False


def _insert_key(action) -> str:
	if action.get("doctype") not in INSERT_DOCTYPES:
		frappe.throw("主档建档不收这类单 " + str(action.get("doctype")))
	key = (action.get("doc") or {}).get("bizhub_source_key")
	if not key:
		frappe.throw("主档建档必须带来源键")
	return key


def _existing(action):
	return frappe.db.get_value(action["doctype"], {"bizhub_source_key": _insert_key(action)}, "name")


def _leaf(doctype):
	return frappe.db.get_value(doctype, {"is_group": 0}, "name", order_by="name asc")


# 没写明组的新客户、新供应商、新货品放原生默认组（销售设置、采购设置、库存设置），没填才取第一个叶子组（和 #2846 同一做法）。
_DEFAULTS = {
	"Customer": (("customer_group", "Selling Settings", "Customer Group"), ("territory", "Selling Settings", "Territory")),
	"Supplier": (("supplier_group", "Buying Settings", "Supplier Group"),),
	"Item": (("item_group", "Stock Settings", "Item Group"),),
}


def _insert(action, created, created_docs, resolve):
	doc = frappe.get_doc(resolve(dict(action["doc"], doctype=action["doctype"]), created, created_docs))
	for field, settings, tree in _DEFAULTS.get(doc.doctype, ()):
		if not doc.get(field):
			doc.set(field, (settings and frappe.db.get_single_value(settings, field)) or _leaf(tree))
	doc.insert()
	return doc


def _same_row(row, wanted, match) -> bool:
	return all(str(row.get(field) or "") == str(wanted.get(field) or "") for field in match)


def _rows(action, created=None, created_docs=None, resolve=None, *, execute=False) -> bool:
	doctype, table = action.get("doctype"), action.get("table")
	if table not in ROW_TABLES.get(doctype, ()):
		frappe.throw(f"主档子表不收 {doctype}.{table}")
	adds, removes, match = action.get("add") or [], action.get("remove") or [], action.get("match") or []
	if not isinstance(adds, list) or not isinstance(removes, list) or (adds and not match):
		frappe.throw("子表行要写明增加的行、按哪些栏认同一行和要删的行号")
	name = resolve(action["name"], created, created_docs) if resolve else action["name"]
	if str(name).startswith("$"):
		return False
	if not frappe.db.exists(doctype, name):
		if execute:
			frappe.throw(f"要改子表的主档不存在 {doctype} {name}")
		return False
	doc = frappe.get_doc(doctype, name, for_update=execute)
	rows = doc.get(table) or []
	missing = [row for row in adds if not any(_same_row(child, row, match) for child in rows)]
	present = [child for child in rows if child.name in removes]
	if not missing and not present:
		return True
	if execute:
		for child in present:
			doc.remove(child)
		for row in missing:
			doc.append(table, resolve(row, created, created_docs) if resolve else row)
		doc.save()
	return False


def _unassigned_as_null(doctype, names) -> None:
	"""原生合并要把两张档的“指派给”（_assign）并起来，按 JSON 读这一栏；搬迁带来的档这一栏是空字符串，
	框架读空字符串报错（读空值才当没人指派）。合并前只把这两张档里空字符串的这一栏按“没人指派”读成空值：
	被并掉的那张随合并删掉，留下那张的这一栏由原生合并当场重写成两边指派的并集，结果和这一栏本来就是空值一样；
	别的档一张不碰，不是补数据。"""
	for name in names:
		if frappe.db.get_value(doctype, name, "_assign") == "":
			frappe.db.set_value(doctype, name, "_assign", None, update_modified=False)


def _rename(action, *, execute=False) -> bool:
	doctype, old, new = action.get("doctype"), action.get("name"), action.get("new_name")
	if doctype not in RENAME_DOCTYPES or not old or not new or old == new:
		frappe.throw("主档改名要写明单据类型、原名和新名")
	merge = bool(action.get("merge"))
	if not frappe.db.exists(doctype, old):
		if frappe.db.exists(doctype, new):
			return True
		frappe.throw(f"要改名的主档不存在 {doctype} {old}")
	if execute:
		if merge and not frappe.db.exists(doctype, new):
			frappe.throw(f"合并的目标主档不存在 {doctype} {new}")
		field = ID_FIELDS.get(doctype)
		keep = frappe.db.get_value(doctype, new, field) if merge and field else None
		if merge:
			_unassigned_as_null(doctype, (old, new))
		frappe.rename_doc(doctype, old, new, merge=merge, force=True)
		if keep is not None:
			# 合并保留目标的编号；原编号由后台另记（别名或老编号）。
			frappe.db.set_value(doctype, new, field, keep, update_modified=False)
	return False


def pending(action, refs) -> tuple[bool, str | None]:
	"""这一步是否已办过；建档已有时返回原档名供后面的步骤引用。"""
	op = action["op"]
	if op == "master_allocate":
		return _allocate(action), None
	if op == "master_insert":
		name = _existing(action)
		return bool(name), name
	if op == "master_rows":
		from bizhub_erp.ledger_apply import _resolve
		return _rows(action, refs, None, _resolve), None
	return _rename(action), None


def run(action, created, created_docs) -> None:
	from bizhub_erp.ledger_apply import _resolve

	op = action["op"]
	if op == "master_allocate":
		_allocate(action, execute=True)
	elif op == "master_insert":
		doc = _insert(action, created, created_docs, _resolve)
		ref = action.get("ref") or doc.bizhub_source_key
		created[ref] = doc.name
		created_docs[ref] = doc
	elif op == "master_rows":
		_rows(action, created, created_docs, _resolve, execute=True)
	else:
		_rename(action, execute=True)


def guard_unnumbered_ensure(action) -> None:
	"""全量历史站上不许绕开取号建客户、供应商、单位。"""
	doctype = action.get("doctype")
	if doctype not in NUMBERED_ON_FULL_SITE or not full_history_site():
		return
	if not (action.get("doc") or {}).get(ID_FIELDS[doctype]):
		frappe.throw(f"全量历史站上{doctype} {action.get('name')} 要经主档入口建（带编号），不能顺手建")
