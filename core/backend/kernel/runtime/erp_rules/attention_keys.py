"""Numbered ToDo identities shared by the backend and ERPNext checks."""

from hashlib import sha256
from html import escape

from .stock_batch import batch_label


PROCESSING_WATCH = "processing-watch"
SALES_WATCH = "sales-watch"
PROCUREMENT_WATCH = "procurement-watch"

DELIVERY_OVERDUE = "delivery_overdue"
VAT_ALLOCATION_REMAINDER = "vat_allocation_remainder"
PAYMENT_ALLOCATION_REMAINDER = "payment_allocation_remainder"
# 同一张增值税发票后到的说法和已记的对不上：原票没动，问所有者（待审，进“要你处理”）
VAT_SOURCE_CONFLICT = "vat_invoice_source_conflict"
SALES_DELIVERY_NOTIFICATION = "BizHub 交期过 7 天没发完"

NOTIFICATION_TODO_RULES = {
    SALES_DELIVERY_NOTIFICATION: ("Sales Order", DELIVERY_OVERDUE),
    "BizHub 增值税发票按先后也分不下": ("VAT Invoice", VAT_ALLOCATION_REMAINDER),
    "BizHub 收付款按先后也挂不下": ("Payment Entry", PAYMENT_ALLOCATION_REMAINDER),
}
ALLOCATION_WATCH_SCOPES = {"Customer": SALES_WATCH, "Supplier": PROCUREMENT_WATCH}


def todo_key(scope, code, subject):
    return f"{scope}:{code}:{subject}"


def fingerprint(*parts):
    return sha256("\0".join(map(str, parts)).encode()).hexdigest()[:20]


def alias_candidate_fingerprint(row):
    return fingerprint(row["domain"], row["normalized_text"],
                       row.get("suggested_entity_id") or row.get("suggested_entity_key") or "")


def alias_candidate_source_key(candidate_fingerprint):
    return f"bos:master:candidate:{candidate_fingerprint}"


_ALIAS_OBJECT = {"party": "家往来方", "product": "个货品", "spec": "个规格", "unit": "个单位", "material": "种物料"}


def _alias_source(source_key):
    kind, _, rest = str(source_key or "").partition(":")
    number = rest.split(":", 1)[0]
    label = {"wechat": "群消息", "mail": "邮件"}.get(kind)
    return f"{label} {number}" if label and number else str(source_key or "")


def alias_candidate_description(row):
    """待确认名称待办的说明（搬迁和日常共用这一处）。

    所有者 2026-10-04 原话：“关键是我如果真的不依靠你 我单独去看这个需要我处理 我根本看不懂，也不知道咋处理。。
    也看不到前因后果 也看不到到底需要我判断什么  也不知道哪里识别错了或者跟规则冲突。”
    每条都写清在哪看到的、为什么没自动认、要他定什么；内部编号只放在最后一行“来源”。
    所有者 11-25：关这条就是永久驳回。"""
    what = _ALIAS_OBJECT.get(row.get("domain"), "个主档")
    raw = row["raw_text"]
    day = str(row.get("created_at") or "")[:10]
    where = _alias_source(row.get("source_key"))
    channel = where.split(" ")[0] if where and " " in where else "原文"
    seen = f"读单在{(day + ' 的') if day else ''}{channel}里看到“{raw}”"
    suggested = row.get("suggested_canonical_name")
    lines = [f"这是什么：{seen}，认不准它是哪{what}。",
             "为什么没自动记：主档里还没有这个写法" + (f"，读单猜是“{suggested}”。" if suggested else "，也猜不出是哪一个。")]
    if suggested:
        lines.append(f"要你定的：这个写法是不是“{suggested}”。是＝以后都这样认；不是＝关掉这条，以后不再问（关错了把这条待办重新打开即可）。")
    else:
        lines.append(f"要你定的：它是哪{what}；都不是就关掉这条，以后不再问（关错了把这条待办重新打开即可）。")
    if where:
        lines.append(f"来源：{where}")
    return "<br>".join(escape(line).replace("\n", "<br>") for line in lines)


def processing_watch_subject(batch):
    return batch_label(batch).partition("@")[0]
