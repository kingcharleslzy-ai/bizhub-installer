"""This module's management view catalog entries (build-time source data only).

The pages this module owns, as the command palette / director may open them, in
customer-neutral wording. The generator collects every enabled module's entries; an
enterprise layer only adds its own views and overrides wording field by field
(``scripts/architecture/view_catalog.py:merge_view_catalog_entries``); see
``docs/current-contracts/display-names.md``.
"""

from __future__ import annotations

from typing import Any

from scripts.architecture.view_catalog import list_source, report_source, same_source, source_param, view_nav as _nav, view_param as _param, view_entry as _view


# 消息页（messages.review）的消息列表，页面怎么读就怎么登记（页面取数合同，#4271）。读的是微信群和邮件原文，
# 全部标 owner_only：总管只对老板和管理员本人会话照这份取数（所有者 12-12 晚，读消息原文的页面跟“只对老板和管理员放开”走）。
# 群消息认来源键、邮件认自带的媒介和类型（见 frontend/src/erpnext/messages.ts 开头）；筛选键的先后照页面原来那份，请求才一字不差。
_MESSAGE_ORDER = "communication_date desc, name desc"
_MESSAGE_LIST_FIELDS = ("name", "subject", "sender_full_name", "sender", "communication_date", "status", "_user_tags", "content",
                        "bizhub_source_key", "reference_doctype", "reference_name", "bizhub_read_state")
_MESSAGE_TAGS = ("销售", "采购", "收付款", "库存", "生长", "加工", "外协", "物流", "办公", "闲聊", "其他")
_MESSAGE_CHANNELS = (
    ("wechat", "群消息", {"bizhub_source_key": ["like", "opening:wechat_messages:%"], "sent_or_received": "Received", "subject": "$param.group"},
     source_param("group", "string", "群名"), (*_MESSAGE_LIST_FIELDS, "bizhub_read_result")),
    ("mail", "邮件", {"communication_medium": "Email", "communication_type": "Communication", "email_account": "$param.mailbox"},
     source_param("mailbox", "string", "收件邮箱账户名（多个邮箱时才分）"), (*_MESSAGE_LIST_FIELDS, "communication_medium", "email_account")),
)
_MESSAGE_SEARCH = {"content": ["like", "%$param.q%"], "_user_tags": ["like", "%$param.tag%"]}
_MESSAGE_SEARCH_PARAMS = (source_param("q", "string", "正文里带的字"), source_param("tag", "enum", "分类", values=_MESSAGE_TAGS))
_MESSAGE_STATE = source_param("state", "enum", "状态：Open 没读完、Linked 已入账、Closed 不用记；不填是全部", values=("Open", "Linked", "Closed"))
# 读单出错的两路候选（直接标了出错的、还在读的要再看出错评论），状态值和页面 DIRECT_FAILED_READ_STATES、COMMENT_FAILURE_CANDIDATE_STATES 一致。
_FAILED_READ_STATES = ["failed", "semantic_quarantined", "retry_pending"]
_CANDIDATE_READ_STATES = ["pending", "agent_pending", "applying"]
# 一页 100 条，多取一条判断有没有下一页（页面 PAGE_SIZE）；出错候选各取 500 条再多一条判断截断（页面 DIRECT_FAILURE_LIMIT、OPEN_CANDIDATE_LIMIT）。
_MESSAGE_PAGE_LIMIT = 101
_FAILURE_LIMIT = 501
MESSAGE_SOURCES = tuple(
    source
    for channel, label, base, scope_param, fields in _MESSAGE_CHANNELS
    for source in (
        list_source(channel, f"{label}一页 100 条（按状态筛，可排除有待办的）", "Communication", fields=fields,
                    filters={**base, **_MESSAGE_SEARCH, "status": "$param.state", "name": ["not in", "$param.exclude"]},
                    order_by=_MESSAGE_ORDER, limit=_MESSAGE_PAGE_LIMIT, owner_only=True,
                    params=(scope_param, *_MESSAGE_SEARCH_PARAMS, _MESSAGE_STATE,
                            source_param("exclude", "list", "不要的消息名（没读完时排除有待办的）"))),
        list_source(f"{channel}_named", f"{label}里点名的这几条（有待办、读单出错两栏按消息名单取）", "Communication", fields=fields,
                    filters={**base, **_MESSAGE_SEARCH, "status": "$param.state", "name": ["in", "$param.names"]},
                    order_by=_MESSAGE_ORDER, limit=_MESSAGE_PAGE_LIMIT, owner_only=True,
                    params=(scope_param, *_MESSAGE_SEARCH_PARAMS, _MESSAGE_STATE,
                            source_param("names", "list", "消息名单", required=True))),
        list_source(f"{channel}_read_failed", f"{label}里直接标了读单出错、还开着的", "Communication",
                    fields=("name", "bizhub_read_state"),
                    filters={**base, **_MESSAGE_SEARCH, "status": "Open", "bizhub_read_state": ["in", _FAILED_READ_STATES]},
                    order_by=_MESSAGE_ORDER, limit=_FAILURE_LIMIT, owner_only=True, params=(scope_param, *_MESSAGE_SEARCH_PARAMS)),
        list_source(f"{channel}_reading", f"{label}里还在读、开着的（要再看有没有读单出错评论）", "Communication",
                    fields=("name", "bizhub_read_state"),
                    filters={**base, **_MESSAGE_SEARCH, "status": "Open", "bizhub_read_state": ["in", _CANDIDATE_READ_STATES]},
                    order_by=_MESSAGE_ORDER, limit=_FAILURE_LIMIT, owner_only=True, params=(scope_param, *_MESSAGE_SEARCH_PARAMS)),
    )
)


# 公司动态“记录”栏：值班台交过的结果，就是待办下带结果标记的评论（标记同 frontend/src/erpnext/companyActivity.ts 的 RESULT_MARK）。
# 读的是评论原文，标 owner_only：总管只对老板和管理员本人会话照它取（所有者 12-13「好的 放开」）。
# 条数是第一页 60 条（页面 RECORD_PAGE）；页面“再看更早的”只是把条数加大，筛选、栏位、排序照这份。
_DUTY_RECORDS = list_source(
    "records", "值班台处理记录：待办下的值班台结果评论，最新的在前", "Comment",
    fields=("name", "comment_email", "comment_by", "creation", "content", "reference_name"),
    filters={"reference_doctype": "ToDo", "comment_type": "Comment", "content": ["like", '%data-bizhub-duty-tag="result"%']},
    order_by="creation desc, name desc", limit=60, owner_only=True)

# 老链接 view=todo、attention、business_anomaly、retained_attention 由页面转到异常和关注工作台，数就是工作台那张报表（#4271 第 6 步）。
_WORKBENCH_BOARD = (same_source("attention.workbench", "board"),)

VIEW_CATALOG_ENTRIES: tuple[dict[str, Any], ...] = (
    # 系统
    _view("messages.patrol", "公司动态", ("巡查", "AI巡查", "AI巡查案件", "ai patrol"),
          "今天和记录两段：今天是某一天各业务单据办了什么事（谁记的、谁改的、为什么改、原件），记录是值班台交过的结果；直读 ERPNext。"
          "要你处理的、异常和关注在“工作台”页，微信群和邮件在“消息”页；老链接的 view=todo、attention 等由页面转到工作台。", "ai-patrol",
          params=(_param("view", "enum", values=("activity", "records", "todo", "attention",
                                                  "business_anomaly", "processing_blocked", "retained_attention", "progress"), default="activity"),
                  _param("business_date", "date")),
          # 页面取数合同（所有者 12-12，#4271）：“今天”读报表 Company Activity（通用扩展包，企业分类经钩子挂进），
          # 电脑公司动态、手机今天和生产两页、总管读同一份；单据评论、修改记录、原件照旧直读各自单据。
          sources=(
              report_source("activity", "某一天各业务单据办了什么事：当天一组、补记一组，一件业务一行，带原单、关联单、明细和来源消息",
                            "Company Activity",
                            filters={"company": "$company", "from_date": "$param.day", "to_date": "$param.day"},
                            params=(source_param("day", "date", "业务日", required=True),)),
              _DUTY_RECORDS,
          ),
          nav=_nav("workbench", "公司动态")),
    _view("messages.business_anomaly", "业务异常", ("公司业务异常", "业务异常事项", "business anomalies"), "统一正式业务异常。", "ai-patrol",
          kind="subview", route_query={"view":"business_anomaly"}, parent_view_id="messages.patrol", sources=_WORKBENCH_BOARD),
    _view("messages.processing_blocked", "待我处理", ("公司事项", "公司处理受阻", "blocked work", "需我判断", "公司需我判断", "需要我判断", "judgment required"), "当前需处理的受阻事项与需我判断。", "ai-patrol",
          kind="subview", route_query={"view":"processing_blocked"}, parent_view_id="messages.patrol", sources=_WORKBENCH_BOARD),
    _view("messages.retained_attention", "持续关注", ("公司持续关注", "保留关注", "retained attention"), "保留关注及逐主体正式进展。", "ai-patrol",
          kind="subview", route_query={"view":"retained_attention"}, parent_view_id="messages.patrol", sources=_WORKBENCH_BOARD),
    _view("messages.progress", "处理记录", ("公司执行进展", "执行进度", "处理进展", "execution progress"), "当前与历史执行进度，结束不等于业务解决。", "ai-patrol",
          kind="subview", route_query={"view":"records"}, parent_view_id="messages.patrol",
          sources=(same_source("messages.patrol", "records"),)),
    _view("messages.review", "消息", ("消息审核", "审核台", "消息审核台", "message review", "邮件待办", "待回复邮件", "微信群消息", "邮件"),
          "按群或邮箱查看收件和读单结果。有待办按关联未结事项的消息去重，包含已关消息；旧待办可在原消息内查看。", "messages-inbox",
          params=(_param("status", "enum",
                         values=("active", "all", "pending", "attention", "needs_review", "reply_required", "failed", "notice", "done", "ignored",
                                 "agent_processed", "approved", "applied", "skipped", "rejected"),
                         default="active",
                         aliases={"全部": "active", "有待办": "attention", "等你确认": "attention", "处理失败": "failed", "读单出错": "failed",
                                  "待处理": "pending", "需处理": "pending", "已处理": "done", "无新业务": "ignored"}),
                  _param("channel", "enum", values=("all", "wechat", "mail"), default="all",
                         aliases={"微信": "wechat", "微信群": "wechat", "邮件": "mail"}),
                  _param("group_name", "string"),
                  _param("mailbox", "string"),
                  _param("mail_id", "int"), _param("message_id", "int"), _param("review_id", "int"), _param("page", "int"),
                  _param("q", "string"),
                  _param("msg", "string"),
                  _param("tag", "enum", values=("销售", "采购", "收付款", "库存", "生长", "加工", "外协", "物流", "办公", "闲聊", "其他"))),
          undeclared_query_ok={"group": "旧链接的群名参数，页面按 group_name 读", "queue": "旧链接的渠道参数，页面按 channel 读"},
          sources=(
              list_source("open_tasks", "挂在消息上的未结待办，按原消息去重后核群或邮箱", "ToDo",
                          fields=("name", "reference_name", "bizhub_todo_key", "_user_tags", "allocated_to"),
                          filters={"reference_type": "Communication", "status": "Open"}, order_by="creation desc"),
              list_source("message", "按待办原消息核对信息源、标签和读单状态，不按原消息是否关闭排除", "Communication",
                          fields=("name", "subject", "email_account", "communication_medium", "sent_or_received",
                                  "bizhub_source_key", "status", "bizhub_read_state", "_user_tags"),
                          filters={"name": "$param.message"}, limit=1, owner_only=True,
                          params=(source_param("message", "string", "未结待办的原消息名", required=True),)),
              *MESSAGE_SOURCES,
          ), nav=_nav("workbench", "消息")),
)

# 与 native_funds.five_figures 同源。资金先列全部已关联账户（含停用），逐科目查借贷合计。
_END = source_param("to", "date", "所选月末，本月取今天", default="$today")
_PERIOD = (source_param("from", "date", "所选月首日", required=True), _END)
_DATES = {"company": "$company", "from_date": "$param.from", "to_date": "$param.to"}
_AGING = {"company": "$company", "report_date": "$param.to", "ageing_based_on": "Due Date", "range": "30, 60, 90, 120"}
_BANKS = list_source("accounts", "资金账户与相应总账科目，按科目去重", "Bank Account",
                     fields=("name", "account", "bank", "disabled"), order_by="name asc", limit=500,
                     filters={"company": "$company", "is_company_account": 1, "account": ["is", "set"]})
_VAT = list_source("unallocated", "当前未分配销项税票，与应收分开", "VAT Invoice",
                   fields=({"SUM": "unallocated_amount", "as": "unallocated"},),
                   filters={"company": "$company", "docstatus": 1, "direction": "销项", "invoice_status": ["!=", "已作废"]})
STANDALONE_ENTRIES = (
    _view(
        "home.overview", "经营概况", ("老板五数", "经营首页", "账上资金", "客户还欠", "还欠供方", "库存占款", "本月净销售"),
        "按公司本位币、月份查看。先查资金账户，再逐科目汇总借减贷。往来只加对应类型的未结额，库存加结存金额。"
        "没有过账凭证或取数不全时不得报零。税票按当前分配状态另列。", "boss-home",
        params=(_param("month", "month"),), nav=_nav("home", "经营概况", landing_rank=0),
        sources=(
            _BANKS,
            list_source("funds", "账上资金，已关联科目借方减贷方", "GL Entry",
                        fields=({"SUM": "debit", "as": "debit"}, {"SUM": "credit", "as": "credit"}),
                        filters={"company": "$company", "is_cancelled": 0, "posting_date": ["<=", "$param.to"],
                                 "account": "$param.account"},
                        params=(_END, source_param("account", "string", "资金账户的总账科目", required=True))),
            list_source("posted", "期末前有效凭证行数", "GL Entry", fields=({"COUNT": "name", "as": "count"},),
                        filters={"company": "$company", "is_cancelled": 0, "posting_date": ["<=", "$param.to"]}, params=(_END,)),
            report_source("receivable", "客户还欠", "Accounts Receivable", filters={**_AGING, "party_type": "Customer"}, params=(_END,)),
            report_source("payable", "还欠供方", "Accounts Payable", filters={**_AGING, "party_type": "Supplier"}, params=(_END,)),
            report_source("stock", "库存占款", "Stock Balance", filters=_DATES, params=_PERIOD),
            list_source("net_sales", "本月未税净销售，含退货", "Sales Invoice",
                        fields=({"SUM": "base_net_total", "as": "net_sales"},),
                        filters={"company": "$company", "docstatus": 1, "is_opening": ["!=", "Yes"],
                                 "posting_date": ["between", ["$param.from", "$param.to"]]}, params=_PERIOD),
            report_source("gross_profit", "本月毛利", "Gross Profit", filters={**_DATES, "group_by": "Invoice"}, params=_PERIOD),
            _VAT,
        ),
    ),
    _view(
        "home.opening", "开箱与财务", ("五步开箱", "期初导入", "税票核对", "资金明细", "费用报销"),
        "开箱进度、期初资料、数电票原件、资金明细和报销。文件预览及本人确认只在工作台办理。",
        "opening", nav=_nav("opening", "开箱与财务", landing_rank=0),
        sources=(_BANKS, _VAT, *(
            list_source(key, title, doctype, fields=({"COUNT": "name", "as": "count"},),
                        filters={"company": "$company", "docstatus": 1, field: value})
            for key, title, doctype, field, value in (
                ("opening_stock", "期初库存", "Stock Reconciliation", "purpose", "Opening Stock"),
                ("opening_sales", "期初应收", "Sales Invoice", "is_opening", "Yes"),
                ("opening_purchase", "期初应付", "Purchase Invoice", "is_opening", "Yes"),
                ("opening_entries", "期初分录", "Journal Entry", "voucher_type", "Opening Entry"),
            )
        )),
    ),
)
