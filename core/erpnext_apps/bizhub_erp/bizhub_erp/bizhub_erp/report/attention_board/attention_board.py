"""异常和关注工作台：开着的带编号待办按编号一件一行，带分栏（要你处理／值班台在办／异常／关注）、模块、类别、
在问你的那句、值班台在办的状态，以及各份待办原样。

页面和总管读同一份（页面取数合同，所有者 12-12）：归并和分栏只在 bizhub_erp.attention_board 一处，不另写在网页里。
“要你处理”按当前登录人认，值班台领取租约按服务器当前时间认。只回当前用户有权看的待办和评论。
筛选 require_reference=1 只看挂了原单的待办（手机端）。读单故障在后台工作队列，不在这里。
"""

from frappe.utils import cint

from bizhub_erp.attention_board import TAB_LABELS, board

COLUMNS = [
	{"fieldname": field, "label": label, "fieldtype": kind, "width": width}
	for field, label, kind, width in (
		("tab_label", "分栏", "Data", 100), ("module", "模块", "Data", 110), ("rule_label", "规则", "Data", 140),
		("kind", "类别", "Data", 70), ("description", "说明", "Small Text", 320), ("since", "起始", "Datetime", 150),
		("reference_type", "单据类型", "Data", 120), ("reference_name", "单据", "Data", 160),
		("question", "在问你", "Small Text", 220), ("work_state", "值班台", "Data", 90), ("key", "编号", "Data", 220),
	)
]
_WORK_STATES = {"working": "在办", "dev": "交开发", "paused": "暂停", "technical": "读单故障"}


def execute(filters=None):
	items, complete = board(bool(cint((filters or {}).get("require_reference"))))
	for item in items:
		item["question"] = (item["asking"] or {}).get("question", "")
		item["work_state"] = _WORK_STATES.get((item["work"] or {}).get("state"), "")
	summary = [
		{"value": sum(1 for item in items if item["tab"] == tab), "label": label, "datatype": "Int"}
		for tab, label in TAB_LABELS.items()
	]
	message = None if complete else "开着的待办或评论超过一次能读的条数，只算了最新的那些。"
	return COLUMNS, items, message, None, summary
