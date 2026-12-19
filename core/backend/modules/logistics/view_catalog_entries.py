"""运单台账与异常工作台在导航和总监目录的登记。"""
from scripts.architecture.view_catalog import (
    report_source as _report,
    source_param as _sparam,
    view_entry as _view,
    view_nav as _nav,
    view_param as _param,
)

VIEW_CATALOG_ENTRIES = (
    _view("logistics.overview", "物流运单", ("物流", "快递物流", "logistics", "顺丰运单", "物流总览", "运单"),
          "顺丰运单一行一单（寄出日 · 对方 · 货物 · 哪天到），按寄出月份折叠、当月展开；页头一句全量寄出 / 收到数，"
          "可切寄出 / 收到、按销售 / 退货 / 私人筛选、搜索；点一行直接打开物流卡（进度、关联业务、确认收到）。", "logistics",
          params=(_param("history", "enum", values=("logistics",), aliases={"历史异常": "logistics"}),
                  _param("dir", "enum", values=("sending", "receiving"), aliases={"寄出": "sending", "发货": "sending", "收到": "receiving", "收货": "receiving"}),
                  _param("kind", "enum", values=("sales", "return", "private"),
                         aliases={"销售": "sales", "退货": "return", "私人": "private"}),
                  _param("q", "string")),
          nav=_nav("logistics", "运单", landing_rank=0, landing_badge_key="/logistics"),
          undeclared_query_ok={"sel": "旧链接/书签的 sel=shipment:<id> 由页面转成打开对应物流卡后去掉"},
          datasets=("logistics.shipments",),
          # 页面取数合同（所有者 12-12，#4271）：运单认到哪笔业务的配对算法只在报表里，页面和总管读同一份。
          sources=(
              _report("shipments", "全部运单各一行：方向、业务种类、对方、货品、下单和签收时间", "Shipment Business",
                      filters={"company": "$company"}, dataset="logistics.shipments"),
              _report("documents", "某一张运单认到的业务单据", "Shipment Business",
                      filters={"company": "$company", "shipment": "$param.shipment"},
                      params=(_sparam("shipment", "string", "运单（账本里的运单编号）", required=True),)),
          )),
    _view("logistics.anomalies", "物流异常", ("物流待核", "快递异常", "logistics anomalies"), "物流异常一行一件（寄出没对上销售、收到不知是哪笔业务、销售群说发了顺丰没这单、发了货没填单号）与关注项，可确认私人件。", "logistics-anomalies",
          # 11-23 起物流异常进“异常和关注”工作台，直读 ERPNext 原生待办；老清单数据集的总监表格筛选去掉，待在工作台上按待办栏位重接。
          nav=_nav("logistics", "异常", badge_key="/logistics/anomalies"),
          # 页面取数合同（所有者 12-12，#4271）：模块异常页就是异常和关注工作台按模块筛，读同一张报表 Attention Board；
          # 页面只留这个模块的行（模块栏，或企业登记里标了“也在这个模块显示”的子模块），总管照同一条取数后按模块栏筛。
          # 待办说明里会引消息原文，总管只对老板和管理员本人会话照它取数（同工作台）。
          sources=(_report("board", "开着的异常和关注，一件一行，带分栏、模块、规则和值班台在办的状态（页面只看物流模块的行，以及企业登记里标了也在物流显示的子模块）",
                           "Attention Board", filters={"company": "$company"}, owner_only=True),)),
)
