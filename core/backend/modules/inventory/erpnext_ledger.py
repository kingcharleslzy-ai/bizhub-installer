"""库存正式账本：与照抄共用来源身份、数量精度和单据翻译；每个来源一次原子请求。"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import batched

from backend.kernel.runtime.public import batch_label, repack_edges, repack_paths

from backend.modules.platform.operations.public import ErpClient, LedgerError, LedgerUnavailable, erpnext_token, LedgerStockShortage, clock_text, fingerprint, source_key, item_group_for, item_group_tree_actions, free_line_fields, native_history_from

NAMESPACE = 'bos:inventory'
# 切换冻结时一次取好“哪些来源在原生账本有移动”；没有的单据直接走旧账，不逐张跨网问。由切换入口设置。
# 旧长文本栏：已停读停写，扩展包补丁清空并删栏以后连同这里一起删。
# 原生明细上的来源行号（扩展包自定义栏）：一条来源行拆成几条原生明细时，按它认回是来源单据哪一行。
LINE_FIELD = 'bizhub_line_key'
DELIVERY_LOGISTICS_PREFIX = '物流要求：'


def delivery_instructions(instructions, *requirements):
    """物流要求独立写在发货单说明末尾，和单价、备注分行。"""
    return '\n'.join(filter(None, (str(instructions or ''),
                                   *(DELIVERY_LOGISTICS_PREFIX + value for value in requirements))))


def native_document_notes(document):
    """原生凭证的备注就是给人看的说明（来源和原有备注），读的时候原样给页面。"""
    return document.get('remarks') or ''


def posting_instant(row):
    return datetime.fromisoformat(str(row['posting_date'])[:10] + ' ' + clock_text(row.get('posting_time') or '00:00:00'))


def movement_reference(source, line_key, item_key, *, batch_no=None, detail_name=None):
    """业务移动的稳定原生引用，技术撤重建不改变来源与行身份。"""
    if source and line_key:
        return 'source:' + source + ':' + line_key + ':' + item_key
    return 'Batch:' + batch_no if batch_no else 'Stock Entry Detail:' + str(detail_name)

_PENDING_PLANS = ContextVar('inventory_stock_entry_plans', default=None)


class _Plans(list):
    """一次复合库存请求里排好的计划；``settled`` 记下内容和现有原生单一样、判成零写入没排进来的来源。"""

    def __init__(self):
        super().__init__()
        self.settled = set()


def pending_plans():
    """同一次复合库存请求里已排好的计划（不在复合请求里是 None）；改单位这类一次性动作往里加自己的单。"""
    return _PENDING_PLANS.get()


_FOLLOW = ContextVar('inventory_delivery_follow', default=None)


@contextmanager
def follow_deliveries(follow):
    """出到客户的发货单后面接同一请求的动作（T9 读单出货：发货单、它开的销售单、现结收款一起成一起不成）。

    ``follow(submitted, cancelled)`` 是 async 函数：``submitted`` 是本次要提交的发货单 [{"ref", "doc"}]（只有本来源自己的），
    ``cancelled`` 是本次要作废的发货单名字；返回 {"before": [...], "after": [...]}——
    "before" 排在作废前（先撤挂在旧发货单上的销售单），"after" 排在发货单提交后（``"$<ref>.items.<下标>"`` 指刚交的发货单行）。
    发货单内容没变、整个来源零写入时不调。库存写口不认销售规则，只把动作原样接进同一请求。"""
    token = _FOLLOW.set(follow)
    try:
        yield
    finally:
        _FOLLOW.reset(token)


def delivery_ref(source_key):
    """发货单动作的引用名：``dn:<来源>:<日>:Delivery Note:<客户编号>``（来源键去掉命名空间和内容摘要）。"""
    from backend.modules.platform.operations.public import identity_of

    return 'dn:' + identity_of(source_key).removeprefix(NAMESPACE + ':move:')


@asynccontextmanager
async def atomic_stock_entry_plan(db, *, preview=False, transaction=None, defer=True, counts=False):
    """复合动作只收集既有库存翻译结果，本地校验落定后一次交原生口子。

    不另存余额；各单仍用原来源键。保存点回滚或本地校验失败时，整组计划丢弃。
    """
    if _PENDING_PLANS.get() is not None:
        raise LedgerError('库存计划不能嵌套提交')
    from copy import deepcopy
    from backend.kernel.runtime.public import preview_only
    plans = _Plans()
    token = _PENDING_PLANS.set(plans)
    try:
        with preview_only():
            yield
        if transaction is not None and not transaction.is_active:
            return
        await db.flush()
    finally:
        _PENDING_PLANS.reset(token)
    if not plans:
        return
    first = plans[0]
    if any(plan['settings'] != first['settings'] or plan['config'] != first['config'] for plan in plans):
        raise LedgerError('一次库存动作不能跨站点或使用不同仓库配置')
    # 复合登记只组合库存移动。盘点的绝对数必须独立按现场结存编译，不能拿旧底数猜；
    # 只有原样重记已有盘点（盘后数取自原单、不依赖前面的单，counts=True）可以放进同一次请求。
    if not counts and any(spec['doctype'] == 'Stock Reconciliation' for plan in plans for spec in plan['wanted'].values()):
        raise LedgerError('盘点须按自身来源单独提交')
    final = {plan['prefix']: plan for plan in plans}
    wanted = {key: deepcopy(spec) for plan in final.values() for key, spec in plan['wanted'].items()}
    rows = [deepcopy(row) for plan in final.values() for row in plan['rows']]
    closures = [deepcopy(closure) for plan in final.values() for closure in plan.get('closures', ())]
    follows = [plan['follow'] for plan in final.values() if plan.get('follow')]

    async def follow(submitted, cancelled):
        merged = {'before': [], 'after': []}
        for one in follows:
            extra = await one(submitted, cancelled) or {}
            for side in merged:
                merged[side].extend(extra.get(side) or ())
        return merged

    async def apply_plan():
        ledger = InventoryLedger(config=first['config'], settings=first['settings'])
        try:
            review_actions = {action.get("key") or action["keys"][0]: action
                              for plan in final.values() for action in plan.get("reviews", ())}
            await ledger.replace_plan(tuple(final), wanted, rows, preview=preview, follow=follow if follows else None,
                                      reviews=review_actions.values(), closures=closures)
        finally:
            await ledger.close()
    if preview or not defer:
        await apply_plan()
    else:
        # 答复留痕等本地步骤还可能失败：复用内核既有的最外层提交前外部写机制。
        from backend.kernel.runtime.public import defer_external_write
        defer_external_write(db, apply_plan)


def source_content(rows):
    """冻结单据比较业务内容，不把提交时刻和原生行名算作更正。"""
    def business_refs(row):
        refs = (row.get('_move') or {}).get('refs')
        if not refs:
            return refs
        # These values are for the write request and do not describe the movement.
        return {key: value for key, value in refs.items()
                if key not in {'production_run_modified', 'production_run_batch', 'posting_attention',
                               'no_vat_invoice_basis'}}

    return fingerprint({'rows': sorted(({
        **{key: row.get(key) for key in ('kind', 'item', 'batch_no', 'date', 'from', 'to', 'quantity', 'count', 'weight_g')},
        'references': business_refs(row),
        'line_key': (row.get('_move') or {}).get('line_key'),
        'party_id': (row.get('_move') or {}).get('party_id')
    } for row in rows), key=lambda row: json.dumps(row, sort_keys=True, default=str))})


def warehouse(settings, kind, location):
    if location in {'erpnext_opening', 'erpnext_external'}:
        return None
    mapping = settings['warehouses'].get(kind, {})
    if location in mapping:
        name = mapping[location]
        return name + settings.get('warehouse_suffix', '') if name else None
    for prefix, name in settings.get('warehouse_prefixes', {}).get(kind, {}).items():
        if location.startswith(prefix):
            if isinstance(name, dict):
                label = settings.get('location_names', {}).get(location)
                if not label:
                    raise LedgerError('库位缺少正式名称：' + location)
                return name['name'].format(location=location, location_name=label) + settings.get('warehouse_suffix', '')
            return name + settings.get('warehouse_suffix', '') if name else None
    raise LedgerError(f'库位没有配置：{kind} / {location}')


def stock_identity(row):
    return json.dumps([row['item_code'], row.get('batch_no') or '', row['warehouse']], ensure_ascii=False)


def stock_slots(doc):
    """一张库存单占用的“货品＋批＋仓库”；共用层据此找出要一起倒序撤的下游单。"""
    return {(r['item_code'], r.get('batch_no') or '', w) for r in doc['items']
            for w in (r.get('warehouse'), r.get('s_warehouse'), r.get('t_warehouse')) if w}


def quantity(value):
    result = Decimal(str(value))
    if not result.is_finite():
        raise LedgerError('库存数量必须是有限数')
    if Decimal(str(float(result))) != result:
        raise LedgerError('库存数量超出原生可表达精度：' + str(result))
    return result


def document_group(key):
    return ':'.join(key.split(':')[:4 if key.startswith(NAMESPACE + ':move:') else 5])


def opening_quantities(documents):
    totals = defaultdict(Decimal)
    for doc in documents:
        for row in doc['items']:
            totals[stock_identity(row)] += Decimal(str(row['qty']))
    return {key: quantity(value) for key, value in totals.items()}


def reconciliation_parts(doc):
    # ERPNext 超过 100 行会把提交、作废转后台；每一批都留在同一次原子请求里。
    rows = sorted(doc['items'], key=lambda r: (r['item_code'], r.get('batch_no') or '', r['warehouse']))
    for number, items in enumerate(batched(rows, 100), 1):
        yield f'p{number}', {**doc, 'items': list(items)}


def map_row(row, settings, side=None):
    item = dict(row.get(str(side) + '_item', row['item']))
    # 负责方查到的现成货品带着它的编号（``code``）：直接用，不按身份重算。只有还没有货品的新身份才按下面算一次，
    # 建货品时把身份登记进备注，以后按编号查。为什么：编号按“现在的名字”重算，改过名的货品会算出不存在的号
    # （663.1 订单写不进，#4063、#4076 第 1 条）。``code`` 不进货品身份和单据指纹。
    chosen = item.pop('code', None)
    item['uom'] = settings.get('piece_kinds', {}).get(row['kind'], item['uom'])
    identity = {'identity': item['identity'], 'uom': item['uom']}
    if row['kind'] in settings.get('batch_kinds', {}):
        # 已有库存交易的货品不能改批号管理；原货品保留，原生重新包装单转到批号货品。
        identity['batch_managed'] = True
    code = chosen or 'BOS-INV-' + fingerprint(identity)
    return {'item_code': code, 'batch_no': row.get('batch_no') or '', 'uom': item['uom'],
            'item_name': item['name'], 'kind': row['kind'], 'item': item,
            # 新建批次的原生“生产日期”（毛坯是提炉日）：只在批次缺了要建时带上，已有的批次不改。
            **({'batch_date': str(row['batch_date'])} if row.get('batch_date') else {})}


def counted(settings, kind, key):
    """企业参数里同一品类中按件数记的那几类（``counted_keys``：品类 → 类别前缀）：库存单位是件、数量是件数，克数只作单据附带。"""
    heads = settings.get('counted_keys', {}).get(kind)
    return bool(heads) and str(key or '').split('|', 1)[0].split(':', 1)[0] in heads


def batch_number(row, settings, side=None):
    """批号的原生身份由品类配置决定；同一仓库的不同批仍是两份库存。"""
    rule = settings.get('batch_kinds', {}).get(row['kind'])
    if not rule:
        label = row.get('batch_no') or ''
        return map_row(row, settings)['item_code'] + ':' + label if label and settings.get('item_scoped_batches') else label
    loc = row.get(side or 'location', '')
    label = next((loc[len(prefix):] for prefix in rule.get('location_prefixes', ()) if loc.startswith(prefix)), None)
    label = label or row.get('batch_no') or rule.get('default', '')
    if not label:
        raise LedgerError('批号未闭合：' + str(row.get('item')))
    return map_row(row, settings)['item_code'] + ':' + label if settings.get('item_scoped_batches') else label


def inventory_wait_keys(row, settings, side='to'):
    """等货和新入库用同一身份；逐件货品同时保留明确批次和物品编号的唤醒键。"""
    code = map_row(row, settings)['item_code']
    batches = {batch_number(row, settings, side)}
    if row['kind'] in settings.get('cycle_origins', {}):
        base = str(row.get('batch_no') or '').partition('@')[0]
        batches.add(batch_number({**row, 'batch_no': base}, settings, side))
    return {json.dumps([code, batch]) for batch in batches}


def warehouse_masters(settings, kind, location, company):
    wh = warehouse(settings, kind, location)
    if not wh:
        return []
    descriptor = next((value for prefix, value in settings.get('warehouse_prefixes', {}).get(kind, {}).items()
                       if location.startswith(prefix) and isinstance(value, dict)), {})
    suffix = settings.get('warehouse_suffix', '')
    parent = descriptor.get('parent')
    actions = []
    if parent:
        actions.append({'op': 'ensure', 'doctype': 'Warehouse', 'name': parent + suffix,
            'doc': {'warehouse_name': parent, 'company': company, 'is_group': 1}})
    doc = {'warehouse_name': wh.removesuffix(suffix), 'company': company, 'is_group': 0}
    if parent:
        doc['parent_warehouse'] = parent + suffix
    actions.append({'op': 'ensure', 'doctype': 'Warehouse', 'name': wh, 'doc': doc})
    return actions


def masters(row, config, settings):
    item = row['item']
    # 新货品建时就挂企业参数给的原生分组（缺了这一支就先建上）；企业没给分组参数照旧挂默认组。
    rules = settings.get('item_groups')
    group = item_group_for(rules, kind=row['kind'], key=str(item.get('identity') or '').partition(':')[2], name=item['name'])
    needed = {group} | {node['name'] for node in (rules or {}).get('tree') or () if group in (node.get('children') or ())}
    groups = [action for action in item_group_tree_actions(rules) if action['name'] in needed]
    actions = [
        *groups,
        {'op': 'ensure', 'doctype': 'UOM', 'name': row['uom'], 'doc': {'uom_name': row['uom']}},
        {'op': 'ensure', 'doctype': 'Item', 'name': row['item_code'], 'doc': {
            'item_code': row['item_code'], 'item_name': item['name'][:140],
            'stock_uom': row['uom'], 'item_group': group or settings.get('item_group', 'Products'),
            'description': ITEM_MARKER + json.dumps({'kind': row['kind'], 'item': item}, ensure_ascii=False),
            'is_stock_item': 1, 'has_batch_no': int(bool(row['batch_no']) or row['kind'] in settings.get('batch_kinds', {})),
            'create_new_batch': 0, 'valuation_rate': 0,
            # 企业按品类给的原生货品设置（如毛坯的超额发货比例），新建货品时带上。
            **settings.get('item_defaults', {}).get(row['kind'], {})}},
    ]
    if row['batch_no']:
        actions.append({'op': 'ensure', 'doctype': 'Batch', 'name': row['batch_no'],
                        'doc': {'batch_id': row['batch_no'], 'item': row['item_code'],
                                'description': batch_label(row['batch_no'], row['item_code']),
                                **({'manufacturing_date': row['batch_date']} if row.get('batch_date') else {})}})
    return actions


def entry_type(settings, kind, purpose, origin, target):
    """原生移动类型（stock_entry_type）按“虚拟的那一端去哪、从哪来”定（企业参数）：入库看来源，出库、移库看去向；
    读的时候反过来按类型认回虚拟的那一端，原生单不靠单据类型、备注也看得懂。"""
    mapping = settings.get('stock_entry_types', {}).get(kind, {}).get(purpose, {})
    location = origin if purpose == 'Material Receipt' else target
    return mapping.get(location) or mapping.get('*') or purpose


def entry_type_location(settings, kind, posting_type, side):
    """移动类型反查虚拟的那一端（入库的来源、出库的去向）；配的是“任意”或没配的返回 None。"""
    purposes = ('Material Receipt',) if side == 'from' else ('Material Issue', 'Material Transfer')
    for purpose in purposes:
        for location, value in settings.get('stock_entry_types', {}).get(kind, {}).get(purpose, {}).items():
            if value == posting_type and location != '*':
                return location
    return None


def line_ref(raw):
    line = (raw.get('_move') or {}).get('line_key')
    return {LINE_FIELD: str(line)} if line else {}


def unreadable(*reads):
    """页面结存读不出的范围：适配认得出货品就只是那个货品，认不出就是那一种库存。"""
    return {row.get('identity') or row['kind'] for read in reads for row in read.get('skipped') or [] if 'balance' in row}


def zero_weight_closure_source(source, line_key):
    """明确 0 克生产报废闭环的稳定幂等来源键（不含随机串，写进 Production Run.historical_inbound_source）。"""
    ref = str(line_key or '').strip()
    prefix = f'{NAMESPACE}:zero-scrap:{source}:'
    if not ref or len(prefix) + len(ref) > 140:
        ref = fingerprint({'zero_scrap': ref})
    return prefix + ref


def _closure_summary(closure):
    return {
        'production_run': closure['production_run'],
        'batch_no': closure['batch_no'],
        'item_code': closure['item_code'],
        'inbound_date': closure['inbound_date'],
        'historical_inbound_source': closure['historical_inbound_source'],
        'weight_g': 0,
        'disabled': 1,
        'batch_qty': 0,
    }


def build_plan(ours, opening, config, settings):
    valued_kinds = settings.get('valued_kinds', ())
    native_opening_kinds = settings.get('native_opening_kinds', ())
    documents, skipped, closures = {}, list(ours.get('skipped') or []), []
    skipped += [row for row in opening.get('skipped') or [] if row not in skipped]
    stopped = unreadable(ours, opening)
    # 读不出的那部分：期初和流水原单都保留不动，其余照常。期初按库存种类分组。
    preserve = [f'{NAMESPACE}:opening:{kind}:' for kind in stopped]
    initial, initial_masters = defaultdict(list), defaultdict(list)
    for raw in opening['balances']:
        if raw['kind'] in stopped or raw['item']['identity'] in stopped:
            continue
        row = map_row(raw, settings)
        wh = warehouse(settings, raw['kind'], raw['location'])
        if raw['quantity'] is None:
            raise LedgerError('期初页面结存为空，不能当零开账')
        qty = quantity(raw['quantity'])
        if not wh or qty == 0:
            continue
        if qty < 0:
            raise LedgerError('期初页面结存为负，不能开账')
        initial[raw['kind']].append({'item_code': row['item_code'], 'warehouse': wh, 'qty': float(qty),
                        **({} if raw['kind'] in valued_kinds else {'valuation_rate': 0}),
                        'use_serial_batch_fields': 1, 'batch_no': batch_number(raw, settings)})
        initial_masters[raw['kind']].extend(masters({**row, 'batch_no': batch_number(raw, settings)}, config, settings))
        initial_masters[raw['kind']].extend(warehouse_masters(settings, raw['kind'], raw['location'], config.company))
    for kind, rows in initial.items():
        combined = {}
        for row in rows:
            key = (row['item_code'], row['batch_no'], row['warehouse'])
            if key not in combined:
                combined[key] = {**row, 'qty': Decimal('0')}
            combined[key]['qty'] += Decimal(str(row['qty']))
        initial = [{**row, 'qty': float(quantity(row['qty']))} for row in combined.values()]
        doc = {'company': config.company, 'purpose': 'Opening Stock', 'posting_date': config.start_date.isoformat(),
               'posting_time': '23:59:59', 'set_posting_time': 1, 'items': initial}
        if settings.get('opening_account'):
            doc['expense_account'] = settings['opening_account']
        for part, chunk in reconciliation_parts(doc):
            key = source_key(NAMESPACE, 'opening', f'{kind}:{config.start_date.isoformat()}:{part}', chunk)
            documents[key.rsplit(':', 1)[0]] = {'doctype': 'Stock Reconciliation',
                'doc': {**chunk, 'bizhub_source_key': key, 'bizhub_source': f'opening:{kind}:{config.start_date.isoformat()}'},
                'masters': initial_masters[kind]}
    grouped = defaultdict(list)
    for raw in ours['moves']:
        if str(raw['date']) > config.start_date.isoformat():
            grouped[raw['source']].append(raw)
    preserve += [NAMESPACE + ':move:' + source + ':' for source in ours.get('protected_sources', [])]
    for source, moves in grouped.items():
        if any(raw['kind'] in stopped or raw['item']['identity'] in stopped for raw in moves):
            preserve.append(NAMESPACE + ':move:' + source + ':')
            continue
        # 同一来源按业务日期和移动类型拆成几张库存单，仍在同一次请求里办完。
        parts, times, purposes, customers, waybills, price_notes, returns = defaultdict(list), {}, {}, {}, {}, {}, {}
        prerequisites, po_numbers, return_invoices = [], {}, {}
        links = {}
        stock_metadata = {}
        posting_attention = defaultdict(list)
        delivery_reviews = defaultdict(list)
        delivery_requirements = defaultdict(dict)
        delivery_actions = defaultdict(list)
        delivery_preparations = defaultdict(list)   # 发货单提交前要先做的原生订单改行（按块下单、按克发货）
        native_times = {}
        repack_weights = defaultdict(Decimal)
        repack_output_grams = defaultdict(list)
        for raw in moves:
            missing = [label for side, label in (('from', '来处'), ('to', '去向')) if raw.get(side) is None]
            if missing:
                # 计划行缺库位时直接说清是哪一行，不让库位换仓库时报空值。
                move = raw.get('_move') or {}
                raise LedgerError('库存移动缺' + '、'.join(missing) + '：'
                                  + f"{raw.get('kind')} {move.get('item_key') or raw.get('item')} 行 {move.get('line_key') or '?'}"
                                  + f"（{raw.get('from')} → {raw.get('to')}）")
            row = map_row(raw, settings)
            origin = warehouse(settings, raw['kind'], raw['from'])
            target = warehouse(settings, raw['kind'], raw['to'])
            origin_row, target_row = map_row(raw, settings, 'from'), map_row(raw, settings, 'to')
            origin_batch, target_batch = batch_number(raw, settings, 'from'), batch_number(raw, settings, 'to')
            if native_batch := raw.get('native_batch_no'):
                origin_batch = target_batch = native_batch
            day = str(raw['date'])
            if raw.get('_zero_weight_closure'):
                # 明确 0 克生产报废闭环（所有者 12-10 批复）：绝不建有重量的库存流水，
                # 只原子确保并停用空批次（disabled=1, batch_qty=0）并回挂 Production Run 四栏。
                move = raw.get('_move') or {}
                refs = move.get('refs') or {}
                run = refs.get('production_run')
                if not run or not target_batch:
                    raise LedgerError(f'0 克报废闭环缺少生产轮次或批次：{source}')
                if quantity(raw['quantity']) != 0:
                    raise LedgerError(f'0 克报废闭环数量必须为 0：{source}')
                closure_source = zero_weight_closure_source(source, move.get('line_key') or target_batch)
                batch_masters = masters({**target_row, 'batch_no': target_batch, 'batch_date': raw.get('batch_date') or day}, config, settings)
                for action in batch_masters:
                    if action['op'] == 'ensure' and action['doctype'] == 'Batch' and action['name'] == target_batch:
                        action['doc']['disabled'] = 1
                closure_actions = [
                    *batch_masters,
                    {'op': 'set', 'doctype': 'Batch', 'name': target_batch, 'values': {'disabled': 1}},
                    {'op': 'set', 'doctype': 'Production Run', 'name': run,
                     'expected_modified': refs.get('production_run_modified'),
                     'values': {
                         'crystal_batch': target_batch,
                         'historical_inbound_date': day,
                         'historical_inbound_source': closure_source,
                         'crystal_weight_g': 0,
                     }},
                ]
                closures.append({
                    'source': source,
                    'production_run': run,
                    'batch_no': target_batch,
                    'item_code': target_row['item_code'],
                    'inbound_date': day,
                    'historical_inbound_source': closure_source,
                    'weight_g': 0,
                    'actions': closure_actions,
                })
                continue
            if 'count' in raw:
                if not target:
                    raise LedgerError(f'盘点缺目标仓库：{source}')
                detail = {'item_code': target_row['item_code'], 'warehouse': target, 'qty': float(quantity(raw['count'])),
                          **({} if raw['kind'] in valued_kinds else {'valuation_rate': 0}),
                          'use_serial_batch_fields': 1, 'batch_no': target_batch, **line_ref(raw)}
                parts[day, 'Stock Reconciliation'].append(detail)
                prerequisites.extend(masters({**row, 'batch_no': target_batch}, config, settings))
                continue
            if origin == target and origin_batch == target_batch and origin_row['item_code'] == target_row['item_code']:
                continue
            move = raw.get('_move') or {}
            party = move.get('party_id')
            refs = move.get('refs') or {}
            if target and raw.get('return_against') and raw.get('customer') and party not in (None, '') \
                    and raw['from'] == settings.get('delivery_locations', {}).get(raw['kind']):
                # 出到客户之后的退回（总管 11-18）：记原生退货发货单，挂原发货单那一行（写入前的准备一步认出原单并带上
                # return_against、return_detail；认不出原单的在下面拦下）。数量为负、按库存单位。
                measured = quantity(raw['quantity'])
                if not measured.is_finite() or measured <= 0:
                    raise LedgerError(f'流水数量不完整：{source}')
                invoice = raw.get('return_doctype') == 'Sales Invoice'
                doctype = 'Sales Invoice' if invoice else 'Delivery Note'
                typ = f'{doctype} Return:{party}:{raw["return_against"]}'
                related = raw.get('return_invoices')
                original = related[0] if invoice else None
                factor = quantity(original['conversion_factor']) if original else Decimal(1)
                detail = {'item_code': target_row['item_code'], 'qty': -float(measured / factor),
                          'uom': original['uom'] if original else row['uom'],
                          'conversion_factor': float(factor), 'warehouse': target,
                          'use_serial_batch_fields': 1, 'batch_no': target_batch,
                          **({} if invoice else line_ref(raw))}
                detail['sales_invoice_item' if invoice else 'dn_detail'] = raw['return_detail']
                if raw.get('return_rate') is not None:
                    rate = quantity(raw['return_rate']) * factor
                    detail.update(rate=float(rate), **free_line_fields(rate))
                parts[day, typ].append(detail)
                if related is not None and not invoice:
                    return_invoices.setdefault((day, typ), []).append(related)
                customers[typ] = raw['customer']
                returns[typ] = raw['return_against']
                purposes[typ] = doctype
                times.setdefault(day, raw['time'])
                prerequisites.extend(masters({**target_row, 'batch_no': target_batch}, config, settings))
                prerequisites.extend(warehouse_masters(settings, raw['kind'], raw['to'], config.company))
                continue
            if origin and raw.get('customer') and party not in (None, '') and raw['to'] == settings.get('delivery_locations', {}).get(raw['kind']):
                # 出到客户（T2）：记原生发货单，不记出库凭证（客户由写入前的准备一步按现在的名字补上；认不出客户的在下面拦下）。
                # 每行按批次、按库存单位出库（毛坯按克记，数量就是克）。
                measured = quantity(raw['quantity'])
                if not measured.is_finite() or measured <= 0:
                    raise LedgerError(f'流水数量不完整：{source}')
                stock_key = origin_row['item']['identity'].partition(':')[2] if not origin_batch else None
                rate, note, link, review, after_delivery, hinted_po, before_delivery, requirement = delivery_price(raw, stock_key=stock_key)
                typ = f'Delivery Note:{party}'
                price_notes.setdefault((day, typ), {})[note] = None
                if requirement:
                    delivery_requirements[day, typ][requirement] = None
                parts[day, typ].append({'item_code': origin_row['item_code'], 'qty': float(measured),
                    # 单位就是货品自己的库存单位（如“克”），销售单、订单、发货单同一个叫法（总管 11-18 定统一用货品的单位）
                    'uom': row['uom'], 'conversion_factor': 1,
                    **({} if rate is None else {'rate': float(rate), **free_line_fields(rate)}), 'warehouse': origin, 'use_serial_batch_fields': 1, 'batch_no': origin_batch, **line_ref(raw), **link,
                    **({'bizhub_no_vat_invoice': 1} if refs.get('no_vat_invoice') else {}),
                    **({'bizhub_no_vat_invoice_basis': refs['no_vat_invoice_basis']} if refs.get('no_vat_invoice_basis') else {}),
                    **({'bizhub_customer_shipment_no': shipment_no} if (shipment_no :=
                       (raw.get('_move') or {}).get('refs', {}).get('bizhub_customer_shipment_no')) else {})})
                if review and (line := parts[day, typ][-1].get(LINE_FIELD)):
                    delivery_reviews[day, typ].append((review, line, origin_row['item_code']))
                if after_delivery:
                    delivery_actions[day, typ].append(after_delivery)
                if before_delivery:
                    delivery_preparations[day, typ].append(before_delivery)
                customers[typ] = raw['customer']
                if raw.get('waybill'):
                    waybills.setdefault((day, typ), raw['waybill'])
                if po_no := raw.get('po_no') or hinted_po:
                    # 客户订单号写发货单原生“客户采购单号”栏（po_no）：退货行带在流水上，销售出货由销售负责方随单价一起给。
                    po_numbers.setdefault((day, typ), str(po_no))
                purposes[typ] = 'Delivery Note'
                times.setdefault(day, raw['time'])
                prerequisites.extend(masters({**origin_row, 'batch_no': origin_batch}, config, settings))
                prerequisites.extend(warehouse_masters(settings, raw['kind'], raw['from'], config.company))
                continue
            spot = settings.get('delivery_locations', {}).get(raw['kind'])
            if spot and spot == raw['to']:
                # 出到客户只记发货单（随后开销售单）。认不出是哪家客户就记成出库凭证，钱就漏了：拦下交值班台认客户。
                raise LedgerError(f'出到客户但没认出是哪家客户，不能只记出库：{source}')
            if spot and spot == raw['from']:
                # 客户退回只记退货发货单、挂原发货单（随后开退货销售单冲原单）。找不到原发货单（切换前卖的、原出货还没重搬）
                # 就记成入库凭证，原单应收不减：拦下交值班台，先重搬那张原出货再办。
                raise LedgerError(f'客户退回的货找不到原发货单，不能只记入库；请核对晶体编号、重量和可退余量：{source}')
            qty = Decimal(str(raw['quantity']))
            if not qty.is_finite() or qty <= 0:
                raise LedgerError(f'流水数量不完整：{source}')
            repack = refs.get('repack_group')
            typ = ('Repack' if origin_batch != target_batch or origin_row['item_code'] != target_row['item_code'] else 'Material Transfer') if origin and target else 'Material Receipt' if target else 'Material Issue'
            if repack:
                if not (origin or target):
                    raise LedgerError('重新包装的明细缺少实体仓库')
                typ = 'Repack'
            posting_type = 'Repack' if repack else entry_type(settings, raw['kind'], typ, raw['from'], raw['to'])
            loss_account = (settings.get('issue_accounts', {}).get(raw['kind'], {}).get(raw['to'])
                            if typ == 'Material Issue' and raw['kind'] in valued_kinds else None)
            # 为什么写进正式栏：所有者 11-17 藏在备注里的业务信息改成正式栏位；物流页、贵金属委外事件按栏认，不再截说明。
            metadata = {field: refs[field] for field in ('bizhub_stock_operator', 'bizhub_pickup_target_spec',
                        'bizhub_pickup_context_message', 'bizhub_stock_waybill', 'bizhub_input_stock_entry',
                        'bizhub_supplier_delivery_weight_g', 'supplier') if refs.get(field)}
            # Keep the input positions for existing repack and waybill source keys.
            grouped = [repack, refs.get('stock_entry_group'), None, None]
            if metadata.get('bizhub_stock_waybill'):
                grouped.append(metadata['bizhub_stock_waybill'])
            header_id = fingerprint(grouped) if any(grouped) else None
            group = f'{posting_type}:{header_id}' if header_id else posting_type
            if attention := refs.get('posting_attention'):
                posting_attention[day, group].append(attention)
            if raw['kind'] in native_opening_kinds or raw.get('_keep_posting_time'):
                native_times.setdefault((day, group), raw['time'])
            purposes[group] = typ
            links[day, group] = posting_type
            stock_metadata.setdefault((day, group), {}).update(metadata)
            valued_repack = typ == 'Repack' and raw['kind'] in valued_kinds
            measures_loss = refs.get('repack_measures_loss')
            if valued_repack or measures_loss:
                item_key = (raw.get('_move') or {}).get('item_key') or raw['item']['identity'].partition(':')[2]
                weight = quantity(raw.get('weight_g') or 0) if counted(settings, raw['kind'], item_key) else qty
                if valued_repack and target:
                    # Counted stock carries an estimated weight separate from its ERPNext quantity.
                    repack_output_grams[day, group].append(str(weight))
                if measures_loss:
                    repack_weights[day, group] += weight * (bool(origin) - bool(target))
                    if 'bizhub_reported_loss_g' in refs:
                        stock_metadata[day, group]['bizhub_reported_loss_g'] = refs['bizhub_reported_loss_g']
            detail = {'item_code': (target_row if target else origin_row)['item_code'], 'qty': float(quantity(qty)), 'uom': row['uom'],
                'conversion_factor': 1, 'basic_rate': 0, 'set_basic_rate_manually': 1,
                'use_serial_batch_fields': 1, 'batch_no': row['batch_no'], **line_ref(raw)}
            if raw['kind'] in valued_kinds or (raw['kind'] == 'material' and origin):
                detail.pop('basic_rate')
                detail.pop('set_basic_rate_manually')
            if loss_account:
                detail['expense_account'] = loss_account + settings.get('account_suffix', settings.get('warehouse_suffix', ''))
            for name, wh in (('s_warehouse', origin), ('t_warehouse', target)):
                if wh:
                    detail[name] = wh
            if repack and not (origin and target):
                detail['batch_no'] = target_batch if target else origin_batch
                if target:
                    detail['is_finished_item'] = 1
                parts[day, group].append(detail)
            elif typ == 'Repack':
                parts[day, group].extend([{**{k:v for k,v in detail.items() if k != 't_warehouse'}, 'batch_no': origin_batch, 'item_code': origin_row['item_code']},
                    {**{k:v for k,v in detail.items() if k != 's_warehouse'}, 'batch_no': target_batch, 'item_code': target_row['item_code'], 'is_finished_item': 1}])
            else:
                detail['batch_no'] = target_batch if target else origin_batch
                parts[day, group].append(detail)
            times.setdefault(day, raw['time'])
            for mapped, batch in ((origin_row, origin_batch), (target_row, target_batch)):
                prerequisites.extend(masters({**mapped, 'batch_no': batch}, config, settings))
            if (run := refs.get('production_run')) and target_batch and refs.get('production_run_batch') != target_batch:
                prerequisites.append({'op': 'set', 'doctype': 'Production Run', 'name': run,
                                      'expected_modified': refs.get('production_run_modified'),
                                      'values': {'crystal_batch': target_batch}})
            for loc in (raw['from'], raw['to']):
                prerequisites.extend(warehouse_masters(settings, raw['kind'], loc, config.company))
        if any(len(stock_slots({'items': items})) != len(items)
               for (_day, typ), items in parts.items() if typ == 'Stock Reconciliation'):
            # 几个库位并到同一个仓库时，盘后数没法一对一照抄；保留原单并列出，不猜。
            skipped.append({'source': source, 'reason': '盘点的几个库位配到了同一个仓库，盘后数无法照抄'})
            preserve.append(NAMESPACE + ':move:' + source + ':')
            continue
        for (day, typ), items in parts.items():
            count = typ == 'Stock Reconciliation'
            delivery = purposes.get(typ) == 'Delivery Note'
            invoice = purposes.get(typ) == 'Sales Invoice'
            dt = 'Stock Reconciliation' if count else purposes[typ] if delivery or invoice else 'Stock Entry'
            # 盘点按截止日收盘记账，当天的普通流水都排在它前面。
            # 汇总单（没有自己的业务时刻）交给 ERPNext 按它当时的时间记账，这里的时刻只用来排先后。
            summaries = list(dict.fromkeys(m['summary'] for m in moves if m.get('summary')))
            business_days = list(dict.fromkeys(str(m['business_date']) for m in moves
                                 if m.get('business_date') and str(m['date']) == day and 'count' not in m))
            if count:
                posting_time = next((m['count_time'] for m in moves if m.get('count_time') and str(m['date']) == day), '23:59:59')
            elif (day, typ) in native_times:
                posting_time = native_times[day, typ]
            else:
                posting_time = times[day] if business_days else min(times[day], '23:59:58')
            doc = {'company': config.company, 'posting_date': day,
                   'set_posting_time': int(not summaries or bool(business_days) or (day, typ) in native_times),
                   'posting_time': posting_time, 'items': items}
            doc.update({'purpose': 'Stock Reconciliation'} if count else {'customer': customers[typ]} if delivery or invoice else {'stock_entry_type': typ})
            if purposes.get(typ) == 'Repack' and (
                not any(row.get('s_warehouse') for row in items) or not any(row.get('t_warehouse') for row in items)
            ):
                raise LedgerError('重新包装必须同时有投入和产出')
            if (day, typ) in links:
                doc['stock_entry_type'] = links[day, typ]
                doc.update(stock_metadata.get((day, typ), {}))
            if (day, typ) in repack_weights:
                loss = repack_weights[day, typ]
                if loss < 0:
                    raise LedgerError(f'重新包装的实际库存投入小于产出，请核对该批的克重：{source}')
                doc['process_loss_qty'] = float(loss)
            if typ in returns:
                doc.update({'is_return': 1, 'return_against': returns[typ]})
            if invoice:
                doc.update(update_stock=1, update_outstanding_for_self=0)
            if (day, typ) in po_numbers:
                doc['po_no'] = po_numbers[day, typ]
            if delivery and (day, typ) in waybills:
                # 运单栏（原生 lr_no、lr_date、transporter）：提交后还能补写，不进内容摘要，后到的运单原单补上、不作废重开。
                values, ensure = waybill_fields(settings, *waybills[day, typ], day)
                doc.update(values)
                prerequisites.extend(ensure)
            label = moves[0].get('source_label') or source
            if not count:
                # 备注不进指纹：只改说明文字不触发撤单重开。原有备注原样带到自带备注栏。
                notes = list(dict.fromkeys(m['note'] for m in moves if m.get('note')))
                if business_days:
                    notes.append('业务日期：' + '、'.join(business_days))
                if delivery:
                    # 发货单没有 remarks 栏，给人看的说明写它自带的 instructions（说明）栏，只放给人看的话（单价来源、备注、汇总）；
                    # 直写发货单保留给人看的来源说明；挂原图认动作上的 sources。
                    instructions = '；'.join([*(['BizHub 来源：' + label] if moves[0].get('_direct_stock') else []),
                                              *notes, *summaries, *price_notes.get((day, typ), {})])
                    doc['instructions'] = delivery_instructions(instructions, *delivery_requirements.get((day, typ), ()))
                else:
                    doc['remarks'] = '；'.join(['BizHub 来源：' + label, *notes, *summaries, *price_notes.get((day, typ), {})])
            note_field = 'note' if count else 'timeline_note'
            timeline_note = '；'.join(dict.fromkeys(m[note_field] for m in moves if m.get(note_field)))
            for part, chunk in reconciliation_parts(doc) if count else [('', doc)]:
                key = source_key(NAMESPACE, 'move', f'{source}:{day}:{typ}' + (':' + part if part else ''),
                                 {k: ([{field: value for field, value in item.items()
                                        if field not in ('description', 'bizhub_no_vat_invoice_basis')} for item in v]
                                      if k == 'items' else v) for k, v in chunk.items() if k not in ('remarks', 'instructions', *WAYBILL_FIELDS)})
                documents[key.rsplit(':', 1)[0]] = {'doctype': dt, 'doc': {
                    **chunk, 'bizhub_source_key': key, 'bizhub_source': label},
                    'sequence': {'Material Receipt': 0, 'Material Transfer': 1, 'Repack': 1, 'Material Issue': 2, 'Delivery Note': 2, 'Sales Invoice': 2, 'Stock Reconciliation': 3}[purposes.get(typ, typ)],
                    'masters': prerequisites, 'sources': list(dict.fromkeys([label, *(ref for move in moves
                        for ref in move.get('evidence_sources', ()))])),
                    **({'timeline_note': timeline_note} if timeline_note else {}),
                    **({'delivery_reviews': delivery_reviews[day, typ]} if (day, typ) in delivery_reviews else {}),
                    **({'after_delivery': delivery_actions[day, typ]} if (day, typ) in delivery_actions else {}),
                    **({'before_delivery': delivery_preparations[day, typ]} if (day, typ) in delivery_preparations else {}),
                    **({'posting_attention': posting_attention[day, typ]} if (day, typ) in posting_attention else {}),
                    **({'repack_output_grams': repack_output_grams[day, typ]}
                       if repack_output_grams[day, typ] else {}),
                    **({'return_invoices': return_invoices[day, typ]} if (day, typ) in return_invoices else {})}
    return {'documents': documents, 'skipped': skipped, 'preserve': preserve, 'closures': closures}




def ledger_config():
    from types import SimpleNamespace
    from backend.config import settings
    token = erpnext_token()
    if not (settings.erpnext_base_url and token and settings.erpnext_company):
        raise LedgerUnavailable('库存账本没配置')
    return SimpleNamespace(base_url=settings.erpnext_base_url, site=settings.erpnext_site,
                           token=token, company=settings.erpnext_company)


def source_identity(label):
    # 与照抄的“单据类型:来源种类:来源”以及旧流水来源算法完全相同。
    return fingerprint({'source': label})


WAYBILL_FIELDS = ('lr_no', 'lr_date', 'transporter')   # 发货单运单栏：提交后可补写，不算内容

# 发货单每行单价（T2）：出货那一刻最可能的价，由销售负责方在库存写入之前按单据来源放进来：
# {来源标签: [{'party_id', 'crystals': {块号}, 'spec', 'rate', 'note', 'sales_order', 'so_detail'}]}；note 写进发货单备注，
# 说明用的是哪种价、依据是什么；sales_order、so_detail 有就让发货单行挂客户订单那一行。
DELIVERY_PRICES = ContextVar('inventory_delivery_prices', default=None)


ITEM_MARKER = '\nBizHub 库存货品：'


def item_registration(description):
    """原生货品备注里登记的库存身份（{"kind", "item": {"identity", "name", "uom"}}）；没登记回 None。"""
    text = description or ''
    return json.loads(text.rsplit(ITEM_MARKER, 1)[1]) if ITEM_MARKER in text else None


def registration_code_problem(code, values):
    """补登记货品身份时的核对：登记的“身份＋单位”（批号管理的再加标记）算出的编号要正好是这个货品
    （编号本来就由身份算出，见 ``map_row``），不靠名字猜。对上回 None，否则回问题代码。"""
    text = (values or {}).get('description')
    if text is None:
        return None
    registration = item_registration(text) if str(text).startswith(ITEM_MARKER) else None
    item = (registration or {}).get('item') or {}
    if not registration or not item.get('identity') or not item.get('uom'):
        return 'registration_malformed'
    identity = {'identity': item['identity'], 'uom': item['uom']}
    codes = {'BOS-INV-' + fingerprint(identity), 'BOS-INV-' + fingerprint({**identity, 'batch_managed': True})}
    return None if code in codes else 'identity_code_mismatch'


STOCK_DOCTYPES = frozenset({'Stock Entry', 'Delivery Note', 'Stock Reconciliation'})


def allow_zero_valuation(doctype, doc, *, valued_items=()):
    """Assign ERPNext's zero valuation flag at the stock submission boundary."""
    if doctype in STOCK_DOCTYPES:
        for item in doc.get('items') or ():
            if item['item_code'] in valued_items:
                item['allow_zero_valuation_rate'] = 0
            elif doctype == 'Stock Reconciliation' and not float(item.get('valuation_rate') or 0):
                item['allow_zero_valuation_rate'] = 1
            else:
                item.setdefault('allow_zero_valuation_rate', 1)
    return doc


def source_prefix(label):
    """一张来源单据（``单据类型:来源种类:来源号``）在 ERPNext 里所有库存原生单（含发货单）的来源键前缀。"""
    return f'{NAMESPACE}:move:{source_identity(label)}:'


def delivery_hint(hints, *, party_id, line_key, item_key, spec_key=str, no_vat_invoice=False, sale_line=None):
    """销售负责方给的出货价目提示里，认出这一行出货对应的那一条（没认出回 None）。

    同客户里：先按块号（行号在提示的 crystals 里），再按规格（提示没列块号、规格就是这条出货的货品键），
    都没有时同客户只剩一条不分块号、也没写规格的提示才用它——写了规格却对不上这一行的，宁可不给价（交价目表或问价），
    不把别的规格的价套过来。历史发货行由销售负责方提供规格键；新发货按已经解析的库存货品键比。
    同一票同客户同规格几行合不成一条出货（单价不同如三档价、一行 30 元一行待定价，或出货仓不同）时，单据负责方每行各留
    一条并带上来源单据里的行号（``sale_line``，从 1 起），这里直接取那一行的提示（提示的 ``line``），不靠数量碰。
    没带行号、几条提示都对上而价或挂的订单行不一样的，报错交人核对，不能当“没给价”交价目表——那样会把来源写明的
    价吞掉记成 0 元（事项 #230：福州物美 1,802 片×30 元被吞成 0）。几条都没给价的照旧交价目表。
    出货写发货单（``delivery_price``）和切换后对销售单改价共用这一份认法。"""
    mine = [hint for hint in hints or () if str(hint.get('party_id')) == str(party_id)
            and bool(hint.get('no_vat_invoice')) == no_vat_invoice]
    if sale_line is not None:
        matched = [hint for hint in mine if hint.get('line') == sale_line]
        if len(matched) == 1:
            return matched[0]
    else:
        crystal = str(line_key or '')
        loose = [hint for hint in mine if not hint.get('crystals')]
        unspecified = [hint for hint in loose if not hint.get('spec')]
        key = spec_key(item_key or '')
        matched = [hint for hint in mine if crystal in hint.get('crystals', ())] or \
                  [hint for hint in loose if key and hint.get('spec') and spec_key(hint['spec']) == key] or \
                  (unspecified if len(loose) == 1 and len(unspecified) == 1 else [])
        if len(matched) <= 1:
            return matched[0] if matched else None
        terms = {(None if hint.get('rate') is None else Decimal(str(hint['rate'])), hint.get('sales_order'),
                  hint.get('so_detail')) for hint in matched}
        if len(terms) == 1:
            return None if next(iter(terms))[0] is None else matched[0]
    raise LedgerError(f'同一客户同规格有几行单价不同，认不出这一行出货（{item_key or line_key}）对应哪一行，交人核对后再记')


def delivery_price(raw, *, stock_key=None):
    """这一行出货的单价和依据：销售负责方给的最可能的价。没给价时单价回 None——发货单行不带单价，由 ERPNext 开单时
    按价目表（客户价→通用价）自己补；比内容时这一行不比单价（不带的栏不比），原生补了价、再交也不判“变了”（总管 11-18）。
    整张销售单补完仍没价的，开销售单那一步（销售负责方 ``delivery_follow``）当场拦下交值班台，不记成 0 元已收。"""
    move = raw.get('_move') or {}
    hint = delivery_hint((DELIVERY_PRICES.get() or {}).get(raw.get('source_label') or '', ()),
                         party_id=move.get('party_id'), line_key=move.get('line_key'),
                         item_key=stock_key or move.get('item_key'), sale_line=(move.get('refs') or {}).get('sale_line'),
                         no_vat_invoice=bool((move.get('refs') or {}).get('no_vat_invoice')))
    if hint:
        # 销售负责方认出这条出货对应客户订单的哪一行时，发货单行挂那一行（原生 against_sales_order、so_detail）。
        link = {field: hint[key] for key, field in (('sales_order', 'against_sales_order'), ('so_detail', 'so_detail'))
                if hint.get(key)}
        rate = hint.get('rate')
        return (Decimal(str(rate)) if rate is not None else None, hint['note'], link,
                hint.get('_order_review'), hint.get('after_delivery'), hint.get('po_no'), hint.get('before_delivery'),
                hint.get('logistics_requirement'))
    return None, '单价：没给价，按价目表取', {}, None, None, None, None, None


def waybill_fields(settings, carrier, number, day):
    """一张发货单的运单栏和要先建的承运方：（栏位值, 主数据动作）。入账当场和后到补写共用。"""
    values, ensure = {'lr_no': number, 'lr_date': str(day)}, []
    transporter = settings.get('transporters', {}).get(carrier)
    if transporter:
        values['transporter'] = transporter
        ensure.append({'op': 'ensure', 'doctype': 'Supplier', 'name': transporter, 'doc': {
            'supplier_name': transporter, 'is_transporter': 1,
            'supplier_group': settings.get('transporter_supplier_group', 'Services')}})
    return values, ensure


def waybill_numbers(text):
    """发货单运单栏里的号：一家客户这一票分几个包裹走时，几个号用逗号写在同一栏（原生只有一栏）。"""
    import re
    return [value for value in dict.fromkeys(part.strip().upper() for part in re.split(r'[,，;；、\s/]+', str(text or '')))
            if value]


def delivery_source(key):
    """发货单来源键 ``bos:inventory:move:<来源>:<日>:Delivery Note:<客户编号>:<摘要>`` → （来源, 客户编号）；不是发货单的回 None。"""
    head = NAMESPACE + ':move:'
    parts = str(key or '')[len(head):].split(':') if str(key or '').startswith(head) else []
    if len(parts) < 5 or parts[2] != 'Delivery Note':
        return None
    return parts[0], parts[3]


def waybill_updates(have, wanted):
    """内容没变的发货单上运单栏要补的：原单直接改（扩展包已放开这几栏提交后可改）。"""
    actions = []
    for key, spec in wanted.items():
        if spec['doctype'] != 'Delivery Note' or key not in have:
            continue
        values = {field: spec['doc'][field] for field in WAYBILL_FIELDS
                  if spec['doc'].get(field) and str(have[key][1].get(field) or '') != str(spec['doc'][field])}
        if values:
            actions.append({'op': 'set', 'doctype': 'Delivery Note', 'name': have[key][1]['name'], 'values': values})
    return actions


def _shape(doc, template):
    """只比原生业务内容；ERPNext 自动补的编号、金额、说明和技术字段不参与。"""
    numeric = {'qty', 'valuation_rate', 'basic_rate', 'conversion_factor', 'allow_zero_valuation_rate',
               'process_loss_qty', 'bizhub_reported_loss_g',
               'set_basic_rate_manually', 'use_serial_batch_fields', 'set_posting_time', 'bizhub_no_vat_invoice'}
    result = {}
    for key, expected in template.items():
        if key in {'bizhub_source_key', 'bizhub_source', 'remarks', 'bizhub_correction_remarks', 'instructions',
                   'amended_from', 'description', 'bizhub_no_vat_invoice_basis', *WAYBILL_FIELDS}:
            continue
        value = doc.get(key)
        if key == 'items':
            if not isinstance(value, list) or len(value) != len(expected):
                result[key] = value
            else:
                result[key] = sorted((_shape(row, sample) for row, sample in zip(value, expected)), key=str)
        elif key in numeric:
            result[key] = quantity(value or 0)
        elif key == 'posting_time' and value:
            result[key] = clock_text(value)
        else:
            result[key] = str(value or '')
    return result


_QTY_PLACES: dict[tuple, int] = {}


class InventoryLedger:
    """现有六种库存端口共用的正式写入；不吞掉拒收或连接错误。"""

    def __init__(self, config=None, erp=None, settings=None):
        self.config = config or ledger_config()
        self.erp = erp or ErpClient(self.config)
        self.settings = settings or {}
        self._uom_factors = {}

    async def close(self):
        await self.erp.close()

    async def read_warehouse_settings(self):
        """Resolve configured warehouse base names to this company's native names."""
        from backend.kernel.runtime.public import once_per_read

        if not self.settings.get('warehouse_suffix'):
            async def company_suffix():
                company = await self.erp.get('Company', self.config.company)
                abbreviation = company.get('abbr')
                return f" - {abbreviation}" if abbreviation else ''

            suffix = await once_per_read('inventory_warehouse_suffix', (self.config.company,), company_suffix)
            self.settings = {**self.settings, 'warehouse_suffix': suffix}
        return self.settings

    async def item_uom_factors(self, code):
        """货品自带的单位换算表（ERPNext 为准，单位换算只认这一个来源）：单位叫法 → 1 个该单位 = 多少库存单位，
        库存单位本身是 1。同一账本连接里每个货品只读一次。"""
        if code not in self._uom_factors:
            doc = await self.erp.get('Item', code)
            factors = {entry['uom']: Decimal(str(entry['conversion_factor'])) for entry in doc.get('uoms') or ()
                       if entry.get('uom') and entry.get('conversion_factor')}
            factors.setdefault(doc.get('stock_uom'), Decimal(1))
            self._uom_factors[code] = factors
        return self._uom_factors[code]

    @staticmethod
    def pending_rows():
        """同次编译中已核过的待办移动，只给写前绑定，不冒充已生效结存。"""
        return [row for plan in _PENDING_PLANS.get() or () for row in plan['rows']]

    @staticmethod
    def pending_positions(kind):
        """同次复合写入的目的库位证据；只给 Owner 选写入点，不当当前余额。"""
        totals = defaultdict(Decimal)
        for plan in {plan['prefix']: plan for plan in _PENDING_PLANS.get() or ()}.values():
            for row in plan['rows']:
                if row['kind'] != kind:
                    continue
                key = row['_move']['item_key']
                for side, sign in (('from', -1), ('to', 1)):
                    if warehouse(plan['settings'], kind, row[side]):
                        totals[key, row[side]] += sign * quantity(row['quantity'])
        return {key: {loc for (item, loc), qty in totals.items() if item == key and qty > 0}
                for key, _loc in totals}

    async def whole_batch_quantity(self, prefix, slots, *, originals=()):
        """一个批次一件的货品（逐块毛坯）整件出库时出多少：这个批次在出货仓此刻的结存，不算本来源自己现有的单，
        算上同次请求里别的来源已排好的单（改单位那一次全在同一请求里）。slots：{(批号, 仓库)}；返回 {(批号, 仓库): 数量}。"""
        result = defaultdict(Decimal)
        batches = sorted({batch for batch, _wh in slots})
        if not batches:
            return result
        for row in await self.balances(batches=batches):
            result[row.get('batch_no') or '', row['warehouse']] += Decimal(str(row['quantity']))

        shipped = defaultdict(Decimal)

        def apply(doctype, doc, direction, *, own_delivery=False):
            for row in doc['items']:
                batch = row.get('batch_no') or ''
                if batch not in batches:
                    continue
                qty = quantity(row.get('stock_qty') or row['qty']) if doctype in ('Delivery Note', 'Sales Invoice') else quantity(row['qty'])
                if doctype == 'Stock Reconciliation':
                    if direction > 0:
                        result[batch, row['warehouse']] = qty   # 盘点是盘后数：排在后面就以它为准
                    continue
                if doctype in ('Delivery Note', 'Sales Invoice'):
                    if own_delivery and qty > 0:
                        # 同源整件发货按原发货行复核。后来退回的结存不能再加到原件克重上。
                        shipped[batch, row['warehouse']] += qty
                    else:
                        result[batch, row['warehouse']] += -direction * qty
                    continue
                for field, sign in (('s_warehouse', -1), ('t_warehouse', 1)):
                    if row.get(field):
                        result[batch, row[field]] += direction * sign * qty

        plans = {plan['prefix']: plan for plan in _PENDING_PLANS.get() or ()}
        own = prefix if isinstance(prefix, tuple) else (prefix,)
        for original in originals:
            apply(original['doctype'], original, -1)
        for value in (*own, *(key for key in plans if key not in own)):
            for dt, row in await self.current(value):
                if row['docstatus'] == 1 and dt != 'Stock Reconciliation':
                    apply(dt, await self.erp.get(dt, row['name']), -1,
                          own_delivery=value in own and dt == 'Delivery Note')
        result.update(shipped)
        for key, plan in plans.items():
            if key in own:
                continue
            for spec in sorted(plan['wanted'].values(), key=lambda spec: (spec['doc']['posting_date'], spec['doc'].get('posting_time', ''))):
                apply(spec['doctype'], spec['doc'], 1)
        return {slot: result[slot] for slot in slots}

    async def with_pending_effects(self, balances):
        """复合写前核对纳入同次请求的替换计划；不向页面读口发布待办结存。"""
        result = dict(balances)
        plans = {plan['prefix']: plan for plan in _PENDING_PLANS.get() or ()}
        def apply_effects(doc, direction):
            for row in doc['items']:
                for field, sign in (('s_warehouse', -1), ('t_warehouse', 1)):
                    if row.get(field):
                        key = row['item_code'], row.get('batch_no') or '', row[field]
                        result[key] = result.get(key, Decimal(0)) + direction * sign * quantity(row['qty'])
        for prefix, plan in plans.items():
            if plan['settings'] != self.settings or plan['config'] != self.config:
                raise LedgerError('复合库存核对不能跨站点或仓库配置')
            for dt, row in await self.current(prefix):
                if row['docstatus'] == 1:
                    if dt != 'Stock Entry':
                        raise LedgerError('盘点绝对数不能混入复合移动')
                    apply_effects(await self.erp.get(dt, row['name']), -1)
            for spec in plan['wanted'].values():
                if spec['doctype'] != 'Stock Entry':
                    raise LedgerError('盘点绝对数不能混入复合移动')
                apply_effects(spec['doc'], 1)
        return result

    async def current(self, prefix):
        if isinstance(prefix, tuple):
            found = {}
            for value in prefix:
                for dt, row in await self.current(value):
                    found[dt, row['name']] = (dt, row)
            return list(found.values())
        found = []
        for doctype in ('Stock Entry', 'Stock Reconciliation', 'Delivery Note', 'Sales Invoice'):
            stock_invoice = [['is_return', '=', 1], ['update_stock', '=', 1]] if doctype == 'Sales Invoice' else []
            for row in await self.erp.list(doctype, fields=['name', 'bizhub_source_key', 'docstatus', 'creation', 'amended_from'],
                    filters=[['company', '=', self.config.company], ['bizhub_source_key', 'like', prefix + '%'], *stock_invoice]):
                found.append((doctype, row))
        return found

    async def source_documents(self, label):
        return [(doctype, await self.erp.get(doctype, row['name']))
                for doctype, row in await self.current(source_prefix(label))
                if row['docstatus'] == 1]

    async def migrated_vouchers(self, refs, *, stocktake_key=None):
        """切换前一张老单在新站对应的那组库存单：按整库搬迁留下的来源编号认，不按单据类型另写登记。

        ``refs`` 是这张老单的老表行（含它自己的老库存流水）。每一行都要在新站认到：已提交的库存单，或者只留了
        档案（挂在公司、批次、往来邮件这类不提交的记录上，本身不是凭证，库存由同一张老单的别的行记）。认到的每张
        库存单必须是本公司、已提交、没作废的，来源键唯一，单据来源和每一行明细都追得回这张老单的老表行
        （``opening:<老表>:<行号>``、``<老表>:<行号>[:派生]``）。新站认不到、认到草稿或已作废的库存单、认到别的
        老单的明细、或认到不是库存单的正式单（发票、收款这类钱的单），一律拦下转人工，账不动。
        表头明确引用的独立盘点仅用作在途依据，仍核对其状态及来源唯一性，但不属于待改凭证。
        """
        error = LedgerError('切换前的老单在新站没认到唯一有效的正式单，请转值班台人工核对，账未改动。')
        owned = {f'{table}:{row_id}' for table, row_id in refs}

        def legacy_ref(key):
            parts = str(key or '').split(':')
            return ':'.join(parts[:2]) if len(parts) >= 2 and parts[1].isdecimal() else None

        found = {}
        for table, row_id in sorted(refs):
            result = await self.erp.read_method('bizhub_erp.legacy_refs.lookup', table=table, legacy_id=row_id)
            targets = result.get('targets') if isinstance(result, dict) and result.get('status') == 'found' else None
            if not targets or not isinstance(targets, list) or any(
                    not isinstance(target, dict) or type(target.get('docstatus')) is not int for target in targets):
                raise error
            for target in targets:
                doctype, name = target.get('doctype'), target.get('name')
                if not isinstance(name, str) or not name.strip():
                    raise error
                closed = str(target.get('status') or '').casefold() in {'cancelled', 'canceled', 'voided'}
                if target['docstatus'] == 0 and doctype not in STOCK_DOCTYPES:
                    continue   # 档案：不提交的记录，不是凭证
                if target['docstatus'] != 1 or closed or doctype not in STOCK_DOCTYPES:
                    if doctype in STOCK_DOCTYPES:
                        raise error
                    if target['docstatus'] == 2:
                        continue
                    raise LedgerError(f'切换前的老单在新站还连着不是库存单的正式单（{doctype} {name}），'
                                      '库存这边不能单独改，请转值班台人工核对，账未改动。')
                found[(doctype, name)] = None
        documents = []
        for doctype, name in found:
            doc = await self.erp.get(doctype, name, live=True)
            if (doc.get('doctype') != doctype or doc.get('name') != name or doc.get('docstatus') != 1
                    or doc.get('company') != self.config.company or doc.get('voided') not in (None, 0, '', '0')
                    or str(doc.get('status') or '').casefold() in {'cancelled', 'canceled', 'voided'}):
                raise error
            source_key = doc.get('bizhub_source_key')
            if not isinstance(source_key, str) or not source_key.startswith('opening:'):
                raise error
            source_ref = legacy_ref(source_key.removeprefix('opening:'))
            line_refs = {legacy_ref(row.get(LINE_FIELD)) for row in doc.get('items') or ()}
            reference_only = (doctype == 'Stock Reconciliation' and source_key == stocktake_key
                              and source_ref not in owned and line_refs.isdisjoint(owned))
            if not reference_only and source_ref not in owned:
                raise error
            if not reference_only and not line_refs <= owned:
                raise LedgerError(f'新站的 {name} 里有不属于这张老单的明细，请转值班台人工核对，账未改动。')
            # lookup's source-key branch can return only the first record. Check the exact
            # key directly, including other submitted records hidden by that lookup.
            rows = await self.erp.list(doctype, fields=['name'], live=True, filters=[
                ['bizhub_source_key', '=', source_key], ['docstatus', '=', 1],
            ])
            if len(rows) != 1 or rows[0].get('name') != name:
                raise error
            if not reference_only:
                documents.append(doc)
        if not documents:
            raise error
        return documents

    async def delivery_waybills(self, waybills=None, *, start=None, end=None, include_untracked=False):
        """出到客户、已提交、带运单号的发货单（T2）：[{发货单, 运单号, 寄件日, 承运方, 客户, 出货日, 来源, 客户编号}]。
        ``waybills`` 给了只回这些号（大写比）。读失败照常抛出，不当成“没有发货单”。"""
        wanted = None if waybills is None else {str(value).strip().upper() for value in waybills if str(value or '').strip()}
        if wanted is not None and not wanted:
            return []
        filters = [['company', '=', self.config.company], ['docstatus', '=', 1], ['is_return', '=', 0]]
        if not include_untracked:
            filters.append(['lr_no', 'is', 'set'])
        if start is not None:
            filters.append(['posting_date', '>=', str(start)])
        if end is not None:
            filters.append(['posting_date', '<=', str(end)])
        found = []
        for row in await self.erp.list('Delivery Note', fields=[
            'name', 'lr_no', 'lr_date', 'transporter', 'customer', 'customer_name',
            'posting_date', 'posting_time', 'bizhub_source_key', 'bizhub_source', 'instructions',
        ], filters=filters):
            source, party_id = delivery_source(row.get('bizhub_source_key')) or (None, None)
            numbers = waybill_numbers(row.get('lr_no'))
            for number in numbers or ([None] if include_untracked else []):
                if wanted is None or number in wanted:
                    found.append({**row, 'lr_no': number, 'source': source, 'party_id': party_id})
        return found

    async def delivery_waybill_actions(self, label, party_id, carrier, number, day):
        """后到的运单要补到哪几张发货单上（这张单据出给这个客户的）：返回（发货单名, 要交的动作）。
        原单直接改运单栏，不作废重开；已是这个号的零动作；别的运单已占着就拦住不覆盖；
        还没有发货单回两个空表（销售还没办完，物流那边先挂着等）。
        ``number`` 可以是同一客户这一票的几个包裹号（逗号隔开），一次写进同一栏，和入账当场的多包裹同一写法。"""
        prefix = f'{NAMESPACE}:move:{source_identity(label)}:'
        wanted = waybill_numbers(number)
        values, ensure = waybill_fields(self.settings, carrier, ', '.join(wanted), day)
        names, actions = [], []
        for doctype, row in await self.current(prefix):
            source = delivery_source(row.get('bizhub_source_key'))
            if doctype != 'Delivery Note' or row.get('docstatus') != 1 or not source or str(source[1]) != str(party_id):
                continue
            doc = await self.erp.get('Delivery Note', row['name'])
            have = waybill_numbers(doc.get('lr_no'))
            if have and not set(wanted) <= set(have):
                raise LedgerError(f"发货单 {row['name']} 已记运单 {doc.get('lr_no')}，和后到的 {number} 不同，交人核对")
            names.append(row['name'])
            if not have:
                actions.append({'op': 'set', 'doctype': 'Delivery Note', 'name': row['name'], 'values': values})
        return names, ([*ensure, *actions] if actions else [])

    async def replace_source(self, label, moves, *, preview=None, before_apply=None,
                             prepare=None, claimed_sources=(), follow=None, master_updates=(), review_actions=None,
                             stock_correction=None, match_only=False, validate_plan=None):
        from copy import deepcopy

        source = source_identity(label)
        prefix = source_prefix(label)
        rows = [{**row, 'source': source, 'source_label': label} for row in moves]
        aliases = tuple(f'{NAMESPACE}:move:{identity}:' for identity in claimed_sources if identity != source)
        prefix = (prefix, *aliases) if aliases else prefix
        # 期初后的过账下限只管要新写的凭证。现有凭证还要和未挪日期的计划比一次。
        posting_rows = await self.after_cutover(rows)
        existing = [(dt, await self.erp.get(dt, row['name'])) for dt, row in await self.current(prefix)
                    if row['docstatus'] == 1]
        originals = [doc for dt, doc in existing if dt == 'Stock Entry']
        if (stock_correction or match_only) and originals:
            # A source may change its voucher grouping (issue + receipt becomes repack).
            # Keep the original posting instant even when the resulting group key changes.
            instants = {posting_instant(doc) for doc in originals}
            if len(instants) != 1 and stock_correction:
                raise LedgerError('原库存凭证的过账时间不同，请按原单分别更正')
            if len(instants) == 1:
                instant, = instants
                day = instant.date().isoformat()
                if match_only and any(str(row['date']) != day for row in rows):
                    return False
                posting_rows = [{**row, 'date': day, 'time': clock_text(instant.time()), '_keep_posting_time': True,
                                 **({'business_date': str(row['date'])} if str(row['date']) != day else {})}
                                for row in rows]

        async def source_plan(source_rows):
            planned_rows, wanted, closures = await self._build_source_plan(source_rows, existing, prepare)
            if wanted and master_updates:
                first = next(iter(wanted.values()))
                first['masters'] = [*first['masters'], *master_updates]
            return planned_rows, wanted, closures

        before_floor = None
        source_dates = {str(row['date']) for row in rows}
        if posting_rows != rows and source_dates.intersection(str(doc['posting_date']) for _, doc in existing):
            source_rows = deepcopy(rows)

            async def before_floor():
                return await source_plan(source_rows)

        rows, wanted, closures = await source_plan(posting_rows)
        if stock_correction and originals:
            for spec in wanted.values():
                if spec['doctype'] == 'Stock Entry':
                    spec['stock_correction'] = stock_correction
        if aliases and existing and not match_only and not closures:
            # 历史强认领只改正式归属；物理内容不变时保留原来源凭证。
            def shape(dt, doc):
                fields = ('company', 'posting_date', 'posting_time', 'purpose')
                detail_fields = ('item_code', 'batch_no', 'qty', 's_warehouse', 't_warehouse', 'warehouse', 'uom')
                template = {key: doc.get(key) for key in fields}
                template['items'] = [{key: detail.get(key) for key in detail_fields} for detail in doc['items']]
                return json.dumps([dt, _shape(doc, template)], sort_keys=True, default=str, ensure_ascii=False)
            if sorted(shape(dt, doc) for dt, doc in existing) == sorted(
                    shape(spec['doctype'], spec['doc']) for spec in wanted.values()):
                return {'created': 0, 'cancelled': 0, 'unchanged': len(existing), 'requests': 0}
        return await self.replace_plan(prefix, wanted, rows, preview=preview, before_apply=before_apply, follow=follow,
                                       before_floor=before_floor, review_actions=review_actions, validate_plan=validate_plan,
                                       match_only=match_only, closures=closures)

    async def review_stocktake(self, label, rows, review, *, frozen=None, content=None, preview=None):
        """登记切换前的实盘待办，不改库存。"""
        from backend.kernel.runtime.public import is_preview_only

        if review is None:
            raise LedgerError('切前来源已更正，请经原单据入口登记实盘待办；库存保持不动')
        frozen = frozen or {}
        points = await self.stocktake_points(rows, frozen)
        identity = source_identity(label) + ':' + (content or source_content(rows))
        await review(identity, points, frozen, preview=is_preview_only() if preview is None else preview)
        return {'created': 0, 'cancelled': 0, 'unchanged': 0, 'requests': 0, 'stocktake_required': True}

    async def _build_source_plan(self, rows, existing, prepare):
        if prepare is not None:
            rows = await prepare(rows)
        if any('count' in row for row in rows):
            # 原生盘点会删掉零差额行；先按实际会过账的行拆百行批次，再比较。
            posted = {stock_identity(detail) for dt, doc in existing if dt == 'Stock Reconciliation'
                      for detail in doc['items']}
            effective, snapshots = [], {}
            for row in rows:
                if 'count' not in row:
                    effective.append(row)
                    continue
                code = map_row(row, self.settings)['item_code']
                batch = batch_number(row, self.settings, 'to')
                wh = warehouse(self.settings, row['kind'], row['to'])
                slot = json.dumps([code, batch, wh], ensure_ascii=False)
                if slot not in posted:
                    cutoff = datetime.fromisoformat(str(row['date']) + ' ' + clock_text(row.get('count_time', '23:59:59')))
                    if cutoff not in snapshots:
                        snapshots[cutoff] = {(r['item_code'], r.get('batch_no') or '', r['warehouse']): quantity(r['quantity'])
                            for r in await self.balances(codes={map_row(r, self.settings)['item_code'] for r in rows}, as_of=cutoff)}
                    if snapshots[cutoff].get((code, batch, wh), Decimal(0)) == quantity(row['count']):
                        continue
                effective.append(row)
            rows = effective
        # 正式补记不限照抄的起算日；同一份翻译，不把日期早的单悄悄丢掉。
        config = type('PlanConfig', (), {'company': self.config.company, 'start_date': date.min})()
        plan = build_plan({'moves': rows}, {'balances': []}, config, self.settings)
        if plan['skipped'] or plan['preserve']:
            raise LedgerError(str(plan['skipped'] or plan['preserve']))
        return rows, plan['documents'], plan['closures']

    async def _source_plan(self, rows, existing, prepare):
        planned_rows, documents, _closures = await self._build_source_plan(rows, existing, prepare)
        return planned_rows, documents

    async def after_cutover(self, rows):
        """盘点、0 克报废闭环及 ERPNext 自行检查开账的品类保持业务时刻，其余沿用切换期初下限。"""
        native_opening_kinds = self.settings.get('native_opening_kinds', ())
        if all('count' in row or row.get('_zero_weight_closure') or row['kind'] in native_opening_kinds for row in rows):
            return rows
        opening = await self.latest_opening_at()
        if opening is None:
            return rows
        floor = opening + timedelta(seconds=1)
        moved = []
        for row in rows:
            if 'count' in row or row.get('_zero_weight_closure') or row['kind'] in native_opening_kinds:
                moved.append(row)
                continue
            when = datetime.fromisoformat(str(row['date']) + ' ' + clock_text(row.get('time') or '00:00:00'))
            if when < floor:
                row = {**row, 'business_date': row.get('business_date') or str(row['date']),
                       'date': floor.date().isoformat(), 'time': floor.strftime('%H:%M:%S')}
            moved.append(row)
        return moved

    async def latest_opening_at(self, *, snapshot=None):
        """最近一张有效期初单的时点；历史库存拼接仍用切换分配单。"""
        cutoff = (await self.history_snapshot() if snapshot is None else snapshot)['cutover_at']
        instants = [cutoff] if cutoff is not None else []
        for prefix in (':opening:', ':production-opening:'):
            rows = await self.erp.list('Stock Reconciliation', fields=['posting_date', 'posting_time'], filters=[
                ['company', '=', self.config.company], ['docstatus', '=', 1],
                ['bizhub_source_key', 'like', NAMESPACE + prefix + '%']])
            instants.extend(posting_instant(row) for row in rows)
        return max(instants, default=None)

    async def production_opening_at(self):
        instants = []
        for doctype, section in (('Stock Entry', 'wip'), ('Stock Reconciliation', 'platinum')):
            rows = await self.erp.list(doctype, fields=['posting_date', 'posting_time'], filters=[
                ['company', '=', self.config.company], ['docstatus', '=', 1],
                ['bizhub_source_key', 'like', f'{NAMESPACE}:production-opening:{section}:%'],
            ])
            instants.extend(posting_instant(row) for row in rows)
        return min(instants, default=None)

    async def native_history_from(self):
        """库存设置里的“原生库存账起点”；读不到上抛，不当没设（见 native_history_from）。"""
        return await native_history_from(self.erp)

    async def history_snapshot(self):
        """库存历史只读原生流水：切点是库存设置里的“原生库存账起点”（整库搬迁建站时写的，老库全部流水已是原生单），
        早于它的查询日不读原生；没设起点的站（空白新站）全部历史都是原生的，没有切点。

        为什么只剩这一路（#4076 第 4 条）：老 SQLite 库存流水已封存，正式站起点是 2018-01-31（12-10 本机只读核），
        “切换分配单前冻结旧账＋之后原生”的拼接早就一行老账都拼不进来，删掉不改任何读数。"""
        native_from = await self.native_history_from()
        cutover = datetime.fromisoformat(str(native_from)) if native_from else None
        return {'cutover_at': cutover, 'documents': set(), 'native_history': True}

    async def reads_native(self, as_of):
        """读原生流水的函数自己判断：查询日早于切换日不读原生（拼接只收切换点以后的原生行，这段一条也进不来）。
        切换日和历史拼接同取 ``history_snapshot`` 这一处。"""
        if as_of is None:
            return True
        cutoff = (await self.history_snapshot())['cutover_at']
        return cutoff is None or as_of >= cutoff.date()

    @staticmethod
    def history_rows(rows, snapshot, *, when):
        """按切点取原生历史：有切点只取切点及以后的（没写日期的不取），没切点全取。"""
        cutoff = snapshot['cutover_at']
        if cutoff is None:
            return list(rows)
        result = []
        for row in rows:
            day, clock = when(row)
            if day is None:
                continue
            if datetime.fromisoformat(str(day)[:10] + ' ' + clock_text(clock or '00:00:00')) >= cutoff:
                result.append(row)
        return result

    @staticmethod
    def native_history_rows(native, snapshot, *, when):
        """原生历史行：期初、切换分配、换单位这几种搬迁建账单不算一笔业务移动，不计一次。"""
        rows = [row for row in native if not (row.refs.get('_erpnext_source_key') or '').startswith(
            (NAMESPACE + ':opening:', NAMESPACE + ':opening-distribution:', NAMESPACE + ':uom-switch:'))]
        return InventoryLedger.history_rows(rows, snapshot, when=when)

    async def stocktake_points(self, rows, frozen):
        """切前实际分配与更正涉及的点并列，只列实盘候选，不计算自动调整量。"""
        points = {}
        snapshots = frozen.get('rows') or ()
        registered = {kind: {row['key'] for row in await self.batch_keys(kind)}
                      for kind in {row['kind'] for row in [*snapshots, *rows]}
                      if kind in self.settings.get('cycle_origins', {})}
        for raw in [*snapshots, *rows]:
            variants = [raw]
            if raw['kind'] in registered:
                supplied = str(raw.get('batch_no') or '')
                base = supplied.partition('@')[0]
                known = registered[raw['kind']]
                candidates = {supplied} if supplied in known else {
                    str(row.get('batch_no') or '') for row in snapshots if row['kind'] == raw['kind']
                    and str(row.get('batch_no') or '').partition('@')[0] == base}
                if not candidates:
                    candidates = {key for key in known if key.partition('@')[0] == base}
                variants = [{**raw, 'batch_no': key, '_identity_status': 'confirmed' if len(candidates) == 1 else 'candidate'}
                            for key in sorted(candidates)] if candidates else [{**raw, '_identity_status': 'unresolved'}]
            for point_row in variants:
                for side in ('from', 'to'):
                    locations = set(point_row.get('_stocktake_locations', {}).get(side, (point_row[side],)))
                    for location in locations:
                        wh = warehouse(self.settings, point_row['kind'], location)
                        if not wh:
                            continue
                        point = {**point_row, side + '_item': point_row.get('_stocktake_items', {}).get(location, point_row.get(side + '_item', point_row['item']))}
                        mapped = map_row(point, self.settings, side)
                        batch = batch_number({**point, side: location}, self.settings, side)
                        points[mapped['item_code'], batch, wh] = {'item_code': mapped['item_code'],
                            'item_name': mapped['item_name'], 'warehouse': wh, 'batch_no': batch, 'location': location,
                            'stock_uom': mapped['uom'], 'identity_status': point_row.get('_identity_status', 'confirmed')}
        balances = {(r['item_code'], r.get('batch_no') or '', r['warehouse']): str(r['quantity'])
                    for r in await self.balances(codes={key[0] for key in points})} if points else {}
        return [{**point, 'current_quantity': balances.get(key, '0')} for key, point in sorted(points.items())]

    async def qty_places(self, doctype):
        """该明细表数量字段在现场能存几位小数（字段精度、属性设置、系统浮点精度取最小）；只读。
        现场精度不随请求变：每个账本站点、每种明细表一个进程只读一次。"""
        site = (getattr(self.config, 'base_url', None), getattr(self.config, 'site', None), doctype)
        if site not in _QTY_PLACES:
            _QTY_PLACES[site] = await self._read_qty_places(doctype)
        return _QTY_PLACES[site]

    async def _read_qty_places(self, doctype):
        meta = await self.erp.doctype_meta(doctype)
        names = {'qty', 'transfer_qty'} if doctype == 'Stock Entry Detail' else {'qty'}
        fields = {field['fieldname']: field for field in meta['fields'] if field['fieldname'] in names}
        if set(fields) != names:
            raise LedgerUnavailable('无法核对原生库存数量字段精度')
        setters = await self.erp.list('Property Setter', fields=['field_name', 'value'], filters=[
            ['doc_type', '=', doctype], ['field_name', 'in', sorted(names)], ['property', '=', 'precision']])
        overrides = {setter['field_name']: setter['value'] for setter in setters}
        settings = await self.erp.call('frappe.client.get_value', doctype='System Settings', fieldname='float_precision')
        if not isinstance(settings, dict) or 'float_precision' not in settings:
            raise LedgerUnavailable('无法核对系统浮点精度')
        return min(int(overrides.get(name) or field.get('precision') or settings.get('float_precision') or 3)
                   for name, field in fields.items())

    async def validate_precision(self, actions):
        """不把 ERPNext 会取整的数交过去；单位整数约束与现场字段精度都只读。"""
        submits = [action for action in actions if (action['op'] == 'submit'
                       and action['doctype'] in ('Stock Entry', 'Stock Reconciliation', 'Delivery Note'))
                   or (action['op'] == 'invoice_from' and action['doc'].get('update_stock'))]
        if not submits:
            return
        ensured = {(action['doctype'], action['name']): action['doc'] for action in actions if action['op'] == 'ensure'}
        codes = {row['item_code'] for action in submits for row in action.get('lines', action['doc'].get('items', ()))}
        items = {row['name']: row for row in await self.erp.list('Item', fields=['name', 'stock_uom'],
                                                              filters=[['name', 'in', sorted(codes)]])}
        uoms = {row.get('stock_uom') or ensured.get(('Item', code), {}).get('stock_uom')
                for code in codes for row in [items.get(code, {})]}
        uom_rows = {row['name']: row for row in await self.erp.list('UOM', fields=['name', 'must_be_whole_number'],
                                                                filters=[['name', 'in', sorted(uoms - {None})]])}
        for action in submits:
            for row in action.get('lines', action['doc'].get('items', ())):
                amount = quantity(row['qty'])
                unit = row.get('uom') or items.get(row['item_code'], {}).get('stock_uom') or ensured.get(('Item', row['item_code']), {}).get('stock_uom')
                if uom_rows.get(unit, {}).get('must_be_whole_number') and amount % 1:
                    raise LedgerError('库存单位只允许整数：' + str(unit))
                if not amount % 1:
                    continue
                doctype = {'Stock Entry': 'Stock Entry Detail', 'Delivery Note': 'Delivery Note Item', 'Sales Invoice': 'Sales Invoice Item'}.get(action['doctype'], 'Stock Reconciliation Item')
                places = await self.qty_places(doctype)
                if amount != amount.quantize(Decimal(1).scaleb(-places)):
                    raise LedgerError(f'库存数量超出正式单位精度：{unit} / {amount} / {places} 位')

    async def _apply(self, actions, *, rows, preview):
        for action in actions:
            if action['op'] != 'submit' or action['doctype'] not in STOCK_DOCTYPES or action.get('sources'):
                continue
            doc = action['doc']
            action['sources'] = [doc['bizhub_source_key']]
            if message := doc.get('bizhub_source_message'):
                action['sources'].append(f'msg:{message}')
        try:
            await self.validate_precision(actions)
            return await self.erp.apply(actions, preview=preview)
        except LedgerStockShortage as exc:
            detail = dict(getattr(exc, 'detail', None) or {})
            detail['inventory_keys'] = sorted(set(detail.get('inventory_keys') or ()) | {
                key for row in rows for key in inventory_wait_keys(row, self.settings, 'from')})
            exc.detail = detail
            raise

    async def _closure_matches(self, closure):
        """检查单条 0 克生产报废闭环在 ERPNext 正式库里是否已完全落定（Batch 已停用且结存 0，Production Run 四栏一致）。"""
        runs = await self.erp.list(
            'Production Run',
            fields=['name', 'crystal_batch', 'historical_inbound_date', 'historical_inbound_source', 'crystal_weight_g'],
            filters=[['name', '=', closure['production_run']], ['docstatus', '<', 2]],
            live=True,
        )
        if len(runs) != 1:
            return False
        run = runs[0]
        if (run.get('crystal_batch') != closure['batch_no']
                or str(run.get('historical_inbound_date') or '')[:10] != str(closure['inbound_date'])
                or str(run.get('historical_inbound_source') or '') != str(closure['historical_inbound_source'])
                or quantity(run.get('crystal_weight_g') or 0) != Decimal(0)):
            return False
        batches = await self.erp.list(
            'Batch',
            fields=['name', 'item', 'disabled', 'batch_qty'],
            filters=[['name', '=', closure['batch_no']]],
            live=True,
        )
        if len(batches) != 1:
            return False
        batch = batches[0]
        return (batch.get('item') == closure['item_code']
                and int(batch.get('disabled') or 0) == 1
                and quantity(batch.get('batch_qty') or 0) == Decimal(0))

    async def _verify_zero_weight_closures(self, closures):
        """0 克生产报废闭环正式回读：核对 Batch 停用且结存 0、无有效库存流水、且 Production Run 四栏一致。"""
        for closure in closures:
            if not await self._closure_matches(closure):
                raise LedgerError(f"0 克报废闭环回读不一致：{closure['production_run']} / {closure['batch_no']}")
            bundles = await self.erp.list(
                'Serial and Batch Bundle',
                fields=['name'],
                filters=[['docstatus', '=', 1], ['is_cancelled', '=', 0],
                         ['Serial and Batch Entry', 'batch_no', '=', closure['batch_no']]],
                live=True,
            )
            if bundles:
                raise LedgerError(f"0 克报废闭环回读异常：批次 {closure['batch_no']} 存在有效库存流水")

    async def replace_plan(self, prefix, wanted, rows, *, preview=None, before_apply=None, follow=None, before_floor=None,
                           review_actions=None, reviews=(), match_only=False, closures=(), validate_plan=None):
        from copy import deepcopy
        from backend.kernel.runtime.public import is_preview_only
        from backend.modules.platform.operations.public import identity_of, fresh_key
        pending = _PENDING_PLANS.get()
        have, taken, amended = {}, set(), {}
        for dt, row in await self.current(prefix):
            key = row['bizhub_source_key']
            taken.add(key)
            identity = identity_of(key)
            if row['docstatus'] == 0:
                raise LedgerError('库存来源有未提交草稿：' + row['name'])
            if row['docstatus'] == 2:
                amended[identity] = row['name']
            elif row['docstatus'] == 1:
                if identity in have:
                    raise LedgerError('库存来源有重复有效单：' + identity)
                have[identity] = (dt, await self.erp.get(dt, row['name']))
        def matches_document(existing, spec):
            doctype, document = existing
            if doctype != spec['doctype']:
                return False
            # 发货单（T2）同一天的过账时刻不算内容：时刻取自单据提交时刻，入账失败重试会变，不能因此作废重记已有的发货单。
            ignored = {'posting_time'} if doctype in ('Delivery Note', 'Sales Invoice') else set()
            if match_only:
                ignored.add('set_posting_time')
            template = {k: v for k, v in spec['doc'].items() if k not in ignored}
            if doctype == 'Delivery Note':
                # Compare both directions while keeping the original key for ordinary shipments.
                template['items'] = [{'bizhub_no_vat_invoice': 0, **row} for row in template['items']]
            if doctype == 'Stock Entry' and document.get('purpose') == 'Material Transfer':
                # ERPNext derives the transfer rate from the outgoing stock ledger.
                template['items'] = [{k: v for k, v in row.items() if k != 'basic_rate'} for row in template['items']]
            return _shape(document, template) == _shape(spec['doc'], template)

        def matches(plan):
            return have.keys() == plan.keys() and all(matches_document(have[key], spec) for key, spec in plan.items())

        unchanged = matches(wanted)
        if have and not unchanged and before_floor is not None:
            original_rows, original_plan, original_closures = await before_floor()
            if matches(original_plan):
                rows, wanted, closures = original_rows, original_plan, original_closures
                unchanged = True
        matched_closures, pending_closures = [], []
        for closure in closures:
            if await self._closure_matches(closure):
                matched_closures.append(closure)
            else:
                pending_closures.append(closure)
        closures_unchanged = not pending_closures
        closure_summaries = [_closure_summary(c) for c in closures]
        if match_only:
            return bool(have or closures) and unchanged and closures_unchanged
        # 预览、执行都在计划时刻已定、尚未排入写入队列时核对。相同单据重送不产生新出库。
        if validate_plan is not None and not unchanged:
            await validate_plan(wanted)
        protected = {f"{NAMESPACE}:move:{row['source']}:" for row in rows if row.get('_protect_stock_reconciliation')}
        if protected and not unchanged:
            await self.check_stock_correction_after_reconciliation(
                [doc for key, (dt, doc) in have.items() if dt == 'Stock Entry' and key.startswith(tuple(protected))],
                [spec['doc'] for key, spec in wanted.items()
                 if spec['doctype'] == 'Stock Entry' and key.startswith(tuple(protected))],
            )
        if review_actions is not None:
            reviews = await review_actions(rows, wanted, preview=is_preview_only() if preview is None else preview)
        if pending is not None:
            # 整笔一起记（原子计划）时也先比内容：和现有原生单一样、本笔里也没排过同一来源的，就是零写入，不排进计划。
            # 带着要改的货品设置（如换单位时一并设的比例）不算零写入，照排进去由整笔请求改设置。
            changes_masters = any(action.get('op') == 'set' for spec in wanted.values() for action in spec.get('masters', ()))
            if (unchanged and closures_unchanged and not reviews and not changes_masters and not waybill_updates(have, wanted)
                    and not any(plan['prefix'] == prefix for plan in pending)):
                getattr(pending, 'settled', set()).add(prefix if isinstance(prefix, str) else prefix[0])
                return {'created': 0, 'cancelled': 0, 'unchanged': len(have) + len(matched_closures), 'requests': 0,
                        **({'zero_weight_closures': closure_summaries} if closures else {})}
            if before_apply is not None:
                await before_apply()
            pending.append({'config': self.config, 'settings': deepcopy(self.settings),
                            'prefix': prefix, 'wanted': deepcopy(wanted), 'rows': deepcopy(rows),
                            'closures': deepcopy(closures),
                            'follow': follow or _FOLLOW.get(), 'reviews': list(reviews)})
            return {'created': (0 if unchanged else len(wanted)) + len(pending_closures), 'cancelled': 0,
                    'unchanged': (len(have) if unchanged else 0) + len(matched_closures), 'requests': 0,
                    **({'zero_weight_closures': closure_summaries} if closures else {})}
        masters_needed = {}
        for spec in wanted.values():
            for action in spec['masters']:
                # 按“动作＋单据＋名字”去重：同一个货品的“缺了就建”和“改设置”（如换单位一并设的比例）两样都要，别互相盖掉。
                masters_needed[action['op'], action['doctype'], action['name']] = action
        closure_set_actions = {}
        for closure in pending_closures:
            for action in closure['actions']:
                if action['op'] == 'set':
                    closure_set_actions[action['doctype'], action['name']] = action
                else:
                    masters_needed[action['op'], action['doctype'], action['name']] = action
        # 仓库同样“缺了就建”。货品已有的设置（如允许负库存）照 ERPNext 里的，写库存不去改它。
        for row in rows:
            if row.get('_zero_weight_closure'):
                continue
            for location in (row['from'], row['to']):
                for action in warehouse_masters(self.settings, row['kind'], location, self.config.company):
                    masters_needed[action['op'], 'Warehouse', action['name']] = action
        settings_changes = [action for action in masters_needed.values() if action['op'] == 'set']
        closure_sets = list(closure_set_actions.values())
        waybill_actions = waybill_updates(have, wanted) if unchanged else []
        if unchanged and closures_unchanged and not reviews and not waybill_actions and not settings_changes:
            return {
                'created': 0, 'cancelled': 0, 'unchanged': len(have) + len(matched_closures), 'requests': 0,
                **({'zero_weight_closures': closure_summaries,
                    'stock_entries_created': 0,
                    'readback': {'verified': True, 'stock_entry_count': len(have),
                                 'zero_weight_closures': closure_summaries}} if closures else {}),
            }
        # 先建再改：“缺了就建”排在“改设置”前面。
        actions = [action for action in masters_needed.values() if action['op'] != 'set'] + settings_changes + waybill_actions
        preview_mode = is_preview_only() if preview is None else preview
        if unchanged:
            if pending_closures and before_apply is not None:
                await before_apply()
            result = await self._apply([*actions, *closure_sets, *reviews], rows=rows, preview=preview_mode)
            if pending_closures and not preview_mode:
                await self._verify_zero_weight_closures(closures)
            if reviews and not waybill_actions and not settings_changes and not closure_sets and result.get('status') == 'already_done':
                return {'created': 0, 'cancelled': 0, 'unchanged': len(have), 'requests': 0}
            return {
                'created': len(pending_closures), 'cancelled': 0,
                'unchanged': len(have) + len(matched_closures), 'requests': 1,
                **({'zero_weight_closures': closure_summaries,
                    'stock_entries_created': 0,
                    **({'readback': {'verified': True, 'stock_entry_count': len(have),
                                     'zero_weight_closures': closure_summaries}} if not preview_mode else {})}
                   if closures else {}),
            }
        if before_apply is not None:
            await before_apply()
        # 只作废重交本来源自己的单（总管 11-18）：补记日期在前的单不再连带作废重开后面别家的单，ERPNext 原生倒填会自己重排后面的
        # 流水、重算成本；补进来会让后面某个时点结存变负的，原生会拒收（LedgerFutureNegative），交值班台，不级联。
        follow = follow or _FOLLOW.get()
        cancel_at = len(actions)
        cancelled_deliveries = [doc['name'] for dt, doc in have.values() if dt == 'Delivery Note']
        corrections = {document_group(key): spec['stock_correction'] for key, spec in wanted.items()
                       if spec.get('stock_correction')}
        original_entries = defaultdict(list)
        for key, (dt, doc) in sorted(have.items(), key=lambda pair: (
                str(pair[1][1]['posting_date']), str(pair[1][1].get('posting_time') or ''),
                str(pair[1][1].get('creation') or ''), pair[1][1]['name']), reverse=True):
            if dt == 'Stock Reconciliation' and len(doc['items']) > 100:
                raise LedgerError('旧盘点超过百行，不能在后台拆开作废；整组保留')
            actions.append({'op': 'cancel', 'doctype': dt, 'name': doc['name']})
            if dt == 'Stock Entry' and document_group(key) in corrections:
                original_entries[document_group(key)].append(doc)
                if doc.get('modified'):
                    actions[-1]['expected_modified'] = doc['modified']
            amended[key] = doc['name']
        correction_remarks = {}
        for group, originals in original_entries.items():
            history = sorted({entry for prior in originals
                              for entry in self.stock_remarks_entries(prior.get('bizhub_correction_remarks')) if entry})
            correction_remarks[group], _ = self.append_stock_remarks(
                {'bizhub_correction_remarks': '\n\n'.join(history)}, **corrections[group])
        used_originals = {name for key, name in amended.items() if key in wanted}
        conversions = defaultdict(dict)
        for spec in wanted.values():
            for request in spec.get('before_delivery', ()):
                lines = conversions[request['name']]
                if lines.setdefault(request['docname'], request['conversion']) != request['conversion']:
                    raise LedgerError('同一订单行的发货换算不一致，请重新核对')

        def positions(doc):
            return {(row['item_code'], row.get('batch_no'), side, row[side])
                    for row in doc['items'] for side in ('s_warehouse', 't_warehouse') if row.get(side)}

        for key, spec in sorted(wanted.items(), key=lambda pair: (
                pair[1]['doc']['posting_date'], pair[1]['doc'].get('posting_time', ''), pair[1].get('sequence', 0), pair[0])):
            # 原生单只记库存事实（货品、批次、仓库、数量、类型、时刻、来源键）；行身份和业务关联在我们这边的来源单据上，不抄进长文本。
            kinds = self.settings.get('valued_kinds', ())
            valued_items = {action['name'] for action in spec['masters'] if action['doctype'] == 'Item'
                            and (item_registration(action['doc'].get('description')) or {}).get('kind') in kinds}
            doc = allow_zero_valuation(spec['doctype'], deepcopy(spec['doc']), valued_items=valued_items)
            doc['bizhub_source_key'] = fresh_key(doc['bizhub_source_key'], taken)
            if key in amended:
                doc['amended_from'] = amended[key]
            if spec.get('stock_correction') and (originals := original_entries.get(document_group(key))):
                doc['bizhub_correction_remarks'] = correction_remarks[document_group(key)]
                if key not in amended:
                    # When the posting is regrouped, retain the native link to
                    # the old voucher with the largest unique overlap.
                    slots = positions(doc)
                    overlaps = [(len(slots & positions(prior)), prior['name'])
                                for prior in originals if prior['name'] not in used_originals]
                    overlap = max((size for size, _ in overlaps), default=0)
                    best = [name for size, name in overlaps if overlap and size == overlap]
                    if len(best) == 1:
                        doc['amended_from'] = best[0]
                        used_originals.add(best[0])
            elif key in have and (remarks := have[key][1].get('bizhub_correction_remarks')):
                doc.setdefault('bizhub_correction_remarks', remarks)
            orders = sorted({request['name'] for request in spec.get('before_delivery', ())})
            for name in orders:
                if name in conversions:
                    actions.append({'op': 'order_items', 'doctype': 'Sales Order', 'name': name,
                                    'conversions': conversions.pop(name)})
            # 来源随动作声明（挂原图按它找图），只随请求走、不写进单据。
            if spec['doctype'] == 'Sales Invoice':
                lines = doc.pop('items')
                actions.append({'op': 'invoice_from', 'doctype': 'Sales Invoice', 'ref': doc['bizhub_source_key'],
                                'doc': doc, 'lines': lines, 'sources': list(spec.get('sources') or ())})
            else:
                actions.append({'op': 'submit', 'doctype': spec['doctype'], 'doc': doc,
                                **({'ref': delivery_ref(doc['bizhub_source_key'])} if spec['doctype'] == 'Delivery Note' else {}),
                                **({'sources': list(spec['sources'])} if spec.get('sources') else {}),
                                **({'repack_output_grams': spec['repack_output_grams']} if 'repack_output_grams' in spec else {})})
                if 'return_invoices' in spec:
                    actions[-1]['return_invoices'] = spec['return_invoices']
            submitted_action = actions[-1]
            for order_name in orders:
                actions.append({'op': 'comment', 'doctype': spec['doctype'], 'name': '$' + submitted_action['ref'],
                                'note': f"发货前把订单 {order_name} 的对应明细按实发数量换算，原下单块数留在订单行说明里"})
            if spec.get('timeline_note'):
                ref = submitted_action.setdefault('ref', doc['bizhub_source_key'])
                actions.append({'op': 'comment', 'doctype': spec['doctype'], 'name': '$' + ref,
                                'note': spec['timeline_note']})
            for attention in spec.get('posting_attention', ()):
                actions.extend([
                    {'op': 'comment', 'doctype': spec['doctype'], 'name': '$' + doc['bizhub_source_key'],
                     'note': attention['note']},
                    attention['todo'],
                ])

        # 同一个销售明细可能拆成多个发货行，同一个后续动作只接一次。
        delivery_actions = {json.dumps(action, sort_keys=True): action
                            for spec in wanted.values() for action in spec.get('after_delivery', ())}
        actions.extend(delivery_actions.values())
        if follow is not None:
            submitted = [{'ref': action['ref'], 'doc': action['doc'],
                          'return_invoices': action.get('return_invoices')}
                         for action in actions if action.get('ref', '').startswith('dn:') and action['op'] == 'submit']
            if actions:
                extra = await follow(submitted, cancelled_deliveries) or {}
                actions[cancel_at:cancel_at] = list(extra.get('before') or ())
                actions.extend(extra.get('after') or ())
        # 主数据和库存凭证同一请求，预览标记一路带到 ERPNext 保存点；0 克闭环改批次停用与轮次字段排在作废之后。
        actions.extend(closure_sets)
        actions.extend(reviews)
        if actions:
            await self._apply(actions, rows=rows, preview=preview_mode)
            if closures and not preview_mode:
                await self._verify_zero_weight_closures(closures)
        return {
            'created': len(wanted) + len(pending_closures), 'cancelled': len(have),
            'unchanged': len(matched_closures), 'requests': int(bool(actions)),
            **({'zero_weight_closures': closure_summaries,
                'stock_entries_created': len(wanted),
                **({'readback': {'verified': True, 'stock_entry_count': len(wanted),
                                 'zero_weight_closures': closure_summaries}} if not preview_mode else {})}
               if closures else {}),
        }

    @staticmethod
    def stock_remarks_note(remarks, *, source, actor, reason):
        token = fingerprint([source, actor, reason, remarks])
        return f'{actor} 更正说明：{reason}（{source}，记录 {token}）'

    @staticmethod
    def reconciliation_remarks_note(remarks, *, source, actor, reason):
        return f'{remarks}（{source}，{actor}，{reason}）'

    @staticmethod
    def latest_reconciliation_remarks(comments, *, source):
        """盘点单没有自带说明栏，备注记在自带评论里：取最新一条有效评论，去掉归属后缀还原说明原文。"""
        from html import unescape

        marker = f'（{source}，'
        for raw in comments or ():
            text = str(raw or '').strip()
            if not text:
                continue
            if 'data-stocktake-draft' in text:
                match = re.search(r'<pre[^>]*data-stocktake-remarks[^>]*>(.*?)</pre>', text, flags=re.DOTALL | re.IGNORECASE)
                text = unescape(match.group(1)).strip() if match else ''
            else:
                text = unescape(re.sub(r'<[^>]+>', '', re.sub(r'<br\s*/?>', '\n', text))).strip()
                text = re.sub(r'\\([\\`*_])', r'\1', text)
            # 关异常时写回原单的“异常结案：规则。理由：…”是结案记录，不是盘点原因，跳过取更早的备注。
            if not text or text.startswith('异常结案：'):
                continue
            if marker in text and text.endswith('）'):
                return text.rpartition(marker)[0]
            return text
        return ''

    async def reconciliation_comments_latest_first(self, name):
        rows = await self.erp.list(
            'Comment', fields=['content'], live=True, order_by='creation desc, name desc',
            filters=[['reference_doctype', '=', 'Stock Reconciliation'], ['reference_name', '=', name],
                     ['comment_type', '=', 'Comment']],
        )
        return [str(row.get('content') or '') for row in rows]

    _STOCK_REMARKS_HEAD = r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\+00:00｜'

    @classmethod
    def stock_remarks_entries(cls, value):
        """更正说明时间线拆成一条条（每条以“时间｜来源｜人”开头，条内本身可以有空行）。"""
        return re.split(rf'\n\n(?={cls._STOCK_REMARKS_HEAD})', value or '')

    @classmethod
    def latest_stock_remarks(cls, value):
        """最近追加的那一条说明的正文（去掉“时间｜来源｜人”那一行），和 :meth:`append_stock_remarks` 写入的是同一个值。"""
        entry = cls.stock_remarks_entries(value)[-1]
        if not re.match(cls._STOCK_REMARKS_HEAD, entry):
            return entry
        return entry.partition('\n')[2]

    @staticmethod
    def append_stock_remarks(doc, remarks, *, source, actor):
        stamp = datetime.now(UTC).isoformat(sep=' ', timespec='seconds')
        entry = f'{stamp}｜{source}｜{actor}'
        if remarks not in (None, ''):
            entry += f'\n{remarks}'
        previous = doc.get('bizhub_correction_remarks')
        return (f'{previous}\n\n{entry}' if previous else entry), entry

    async def stock_remarks_plan(self, vouchers, remarks, *, source, actor, reason):
        """Append one attributed entry and keep the existing timeline retry marker."""
        field = 'bizhub_correction_remarks'
        actions = []
        for doc in vouchers:
            doctype = doc.get('doctype') or 'Stock Entry'
            if doctype == 'Stock Reconciliation':
                note = self.reconciliation_remarks_note(remarks, source=source, actor=actor, reason=reason)
                if note in await self.erp.document_comments('Stock Reconciliation', doc['name']):
                    continue
                actions.append({'op': 'comment', 'doctype': 'Stock Reconciliation', 'name': doc['name'], 'note': note})
                continue
            note = self.stock_remarks_note(remarks, source=source, actor=actor, reason=reason)
            if note in await self.erp.document_comments('Stock Entry', doc['name']):
                continue
            combined, _ = self.append_stock_remarks(doc, remarks, source=source, actor=actor)
            actions.append({'op': 'set', 'doctype': 'Stock Entry', 'name': doc['name'],
                            'expected_modified': doc['modified'], 'values': {field: combined}})
            actions.append({'op': 'comment', 'doctype': 'Stock Entry', 'name': doc['name'], 'note': note})
        return actions

    async def apply_stock_correction(self, actions, *, preview):
        if not actions:
            return
        await self._apply(actions, rows=(), preview=preview)
        if not preview:
            field = 'bizhub_correction_remarks'
            for action in actions:
                if action['op'] == 'set' and action['doctype'] == 'Stock Entry' and field in action['values']:
                    name = action['name']
                    current = await self.erp.get('Stock Entry', name, live=True)
                    entry = self.stock_remarks_entries(action['values'][field])[-1]
                    if entry not in (current.get(field) or '') or current['docstatus'] != 1:
                        raise LedgerError(f'库存凭证 {name} 的说明回读不一致，请重新打开核对')
                elif action['op'] == 'comment' and action['doctype'] == 'Stock Reconciliation':
                    name = action['name']
                    current = await self.erp.get('Stock Reconciliation', name, live=True)
                    comments = await self.erp.document_comments('Stock Reconciliation', name)
                    if action['note'] not in comments or current['docstatus'] != 1:
                        raise LedgerError(f'盘点单 {name} 的评论回读不一致，请重新打开核对')

    async def update_stock_remarks(self, vouchers, remarks, *, source, actor, reason, preview):
        actions = await self.stock_remarks_plan(vouchers, remarks, source=source, actor=actor, reason=reason)
        await self.apply_stock_correction(actions, preview=preview)

    async def stock_batch_entries(self, names):
        """Read batch contents from the native bundle, including cleared legacy batch_no fields."""
        entries = defaultdict(dict)
        if names:
            child = '`tabSerial and Batch Entry`'
            rows = await self.erp.list('Serial and Batch Bundle', fields=[
                'name', f'{child}.batch_no as batch_no', f'{child}.qty as qty',
            ], filters=[['name', 'in', sorted(names)]])
            for row in rows:
                if row.get('batch_no'):
                    amounts = entries[row['name']]
                    batch = row['batch_no']
                    amounts[batch] = amounts.get(batch, Decimal(0)) + abs(quantity(row['qty']))
        return entries

    async def check_stock_correction_after_reconciliation(self, originals, replacements):
        """A later submitted count anchors the batch. Return the proposed difference for a fresh count."""
        if not originals:
            return
        bundles = await self.stock_batch_entries({
            row['serial_and_batch_bundle'] for doc in originals for row in doc['items']
            if row.get('serial_and_batch_bundle')
        })
        delta = defaultdict(Decimal)
        earliest = {}
        for docs, direction in ((originals, -1), (replacements, 1)):
            for doc in docs:
                stamp = posting_instant(doc)
                for row in doc['items']:
                    batch_amounts = bundles.get(row.get('serial_and_batch_bundle')) or ({
                        row['batch_no']: quantity(row['qty']) * quantity(row.get('conversion_factor') or 1)
                    } if row.get('batch_no') else {})
                    for batch, amount in batch_amounts.items():
                        for side, sign in (('s_warehouse', -1), ('t_warehouse', 1)):
                            if warehouse_name := row.get(side):
                                slot = (row['item_code'], batch, warehouse_name)
                                earliest[slot] = min(stamp, earliest.get(slot, stamp))
                                delta[slot] += direction * sign * amount
        if not earliest:
            return
        counts = await self.reconciliation_details(
            codes=sorted({code for code, _batch, _warehouse in earliest}),
            after=min(earliest.values()).date(), with_bundles=True,
        )
        count_bundles = await self.stock_batch_entries({
            row[field] for row in counts for field in ('serial_and_batch_bundle', 'current_serial_and_batch_bundle')
            if row.get(field)
        })
        anchors = set()
        for row in counts:
            batches = {row.get('batch_no')} | {
                batch for field in ('serial_and_batch_bundle', 'current_serial_and_batch_bundle')
                for batch in count_bundles.get(row.get(field), ())
            }
            stamp = posting_instant(row)
            if any(slot in earliest and stamp > earliest[slot]
                   for batch in batches if batch for slot in [(row['item_code'], batch, row['warehouse'])]):
                anchors.add(row['name'])
        if anchors:
            changes = '；'.join(f'货品 {code}，批次 {batch}，仓库 {wh}，差额 {amount.normalize():+f}'
                               for (code, batch, wh), amount in sorted(delta.items()) if amount)
            raise LedgerError(f'后面有盘点 {"、".join(sorted(anchors))}，请在盘点之后用现有库存调整入口按实调整。'
                              f'历史凭证保留。原更正差额：{changes or "0"}。如盘点已包含差额，无需再调整。')

    async def correct_migrated_stock_source(self, originals, rows, *, reason, actor, preview):
        """Run the native stock translation and correction against the proved migrated vouchers.

        一张老单在新站可以是一组库存单（``migrated_vouchers``）：整组作废、按更正后的内容重记，在同一笔原生事务里。
        """
        from backend.modules.platform.operations.public import identity_of

        pairs = [(doc['doctype'], doc) for doc in originals]
        _, wanted = await self._source_plan(rows, pairs, None)
        if not wanted:
            raise LedgerError('更正后没有要记的库存单，请转值班台人工核对，账未改动。')
        replacements = [(spec['doctype'], spec['doc']) for spec in wanted.values()]
        groups = {identity_of(doc['bizhub_source_key']) for _, doc in replacements}
        if len(groups) != 1:
            raise LedgerError('更正无法落在同一个来源上，请转值班台人工核对，账未改动。')
        await self.check_stock_correction_after_reconciliation(originals, [doc for _, doc in replacements])
        return await self.correct_stock_documents(pairs, replacements=replacements, reason=reason,
            preview=preview, stock_correction=dict(remarks=reason, source='来源消息更正', actor=actor),
            require_active=True, source_group=next(iter(groups)))

    async def stock_revision_plan(self, originals, *, replacements=(), reason, stock_correction=None,
                                  require_active=False, source_group=None):
        """准备库存估值、来源身份和关联销售动作，交共用原生修订口子组装整笔事务。"""
        from backend.modules.platform.operations.public import fresh_key, identity_of, native_revision_actions

        amended = (originals[0][1] if len(originals) == 1 and len(replacements) == 1
                   and replacements[0][0] == originals[0][0] else None)
        submitted = []
        taken = None
        for doctype, replacement in replacements:
            valued_items = set()
            valued_kinds = self.settings.get('valued_kinds', ())
            for code in {row['item_code'] for row in replacement['items']}:
                item = await self.erp.get('Item', code)
                identity = item_registration(item.get('description')) or {}
                if identity.get('kind') in valued_kinds:
                    valued_items.add(code)
            doc = allow_zero_valuation(doctype, dict(replacement), valued_items=valued_items)
            old_key = (amended or {}).get('bizhub_source_key')
            if source_group:
                group = source_group
            elif amended is not None:
                group = identity_of(old_key) if old_key else source_prefix(f"{doctype}:native:{amended['name']}").rstrip(':')
            else:
                raise LedgerError('一组库存单的更正要指明来源，请转值班台人工核对，账未改动。')
            if taken is None:
                current = await self.current(group + ':')
                if source_group and any(row['docstatus'] == 1 for _, row in current):
                    raise LedgerError('同一来源已经有另一张有效的正式单，请转值班台人工核对，账未改动。')
                taken = {row['bizhub_source_key'] for _, row in current}
            doc['bizhub_source_key'] = fresh_key(f'{group}:{fingerprint(replacement)}', taken)
            doc['bizhub_source'] = (replacement.get('bizhub_source') if source_group or amended is None
                                    else amended.get('bizhub_source'))
            if stock_correction:
                doc['bizhub_correction_remarks'], _ = self.append_stock_remarks(amended or {}, **stock_correction)
            if doctype == 'Delivery Note':
                ref = delivery_ref(doc['bizhub_source_key'])
            else:
                ref = 'inventory' if len(replacements) == 1 else doc['bizhub_source_key']
            if amended and (message := amended.get('bizhub_source_message')):
                doc['bizhub_source_message'] = message
            submitted.append({'ref': ref, 'doc': doc, 'doctype': doctype})
        actions = native_revision_actions(originals, submitted, note=reason, require_active=require_active,
                                          check_modified=bool(stock_correction))
        delivery_names = [original['name'] for doctype, original in originals if doctype == 'Delivery Note']
        deliveries = [{'ref': action['ref'], 'doc': action['doc']} for action in actions
                      if action['op'] == 'submit' and action['doctype'] == 'Delivery Note']
        if (delivery_names or deliveries) and (follow := _FOLLOW.get()) is not None:
            extra = await follow(deliveries, delivery_names) or {}
            # 开票、收款仍接在发货提交之后，整笔联动办完才记更正原因。
            actions = [*(extra.get('before') or ()), *(a for a in actions if a['op'] != 'comment'),
                       *(extra.get('after') or ()), *(a for a in actions if a['op'] == 'comment')]
        return actions, submitted

    async def correct_stock_documents(self, originals, *, replacements=(), reason, preview, stock_correction=None,
                                      require_active=False, source_group=None):
        actions, submitted = await self.stock_revision_plan(
            originals, replacements=replacements, reason=reason, stock_correction=stock_correction,
            require_active=require_active, source_group=source_group)
        result = await self._apply(actions, rows=(), preview=preview)
        if preview and stock_correction and submitted:
            result['correction_remarks'] = submitted[0]['doc']['bizhub_correction_remarks']
        return result

    @staticmethod
    def stock_source_label(doc):
        """库存移动的正式来源须与来源键指纹一致；整库搬迁写的单据（来源键 ``opening:`` 开头）
        来源栏是搬迁照老单据带过来、读回核过的，照认。"""
        label = doc.get('bizhub_source')
        key = str(doc.get('bizhub_source_key') or '')
        return label if label and (key.startswith(source_prefix(label)) or key.startswith('opening:')) else ''

    async def replace_opening(self, kind, day, balances, *, preview=None):
        config = type('OpeningConfig', (), {'company': self.config.company, 'start_date': day})()
        settings = dict(self.settings)
        if not settings.get('opening_account'):
            accounts = await self.erp.list('Account', fields=['name'], filters=[
                ['company', '=', self.config.company], ['account_type', '=', 'Temporary']])
            if len(accounts) != 1:
                raise LedgerError('期初需要唯一的过渡科目')
            settings['opening_account'] = accounts[0]['name']
        plan = build_plan({'moves': []}, {'balances': balances}, config, settings)
        prefix = f'{NAMESPACE}:opening:{kind}:'
        old = [await self.erp.get(dt, row['name']) for dt, row in await self.current(prefix) if row['docstatus'] == 1]
        wanted = plan['documents']
        if old and opening_quantities(old) == opening_quantities(s['doc'] for s in wanted.values()):
            return {'created': 0, 'cancelled': 0, 'unchanged': len(old), 'requests': 0}
        return await self.replace_plan(prefix, wanted, [], preview=preview)

    async def inventory_items(self, kind):
        """原生货品身份登记；没有旧库存行的手工凭证也能被共同读口枚举。"""
        items = {}
        for item in await self.erp.list('Item', fields=['name', 'description'], filters=[['name', 'like', 'BOS-INV-%']]):
            identity = item_registration(item.get('description'))
            if identity and identity.get('kind') == kind:
                items[item['name']] = identity['item']
        return items

    async def shipment_lines(self, *, start=None, end, include_returns=False, customer=None,
                             item_codes=(), names=(), return_against=(), origin_fields=False,
                             po_no=None, waybills=None, source_keys=(), source_prefixes=()):
        """Read submitted delivery lines, with exact native shipment and source filters."""
        child = 'tabDelivery Note Item'
        fields = ['name', 'posting_date', 'posting_time', 'bizhub_source_key', 'customer', 'customer_name', 'is_return']
        columns = ['item_code', 'item_name', 'item_group', 'batch_no', 'stock_qty', 'stock_uom', LINE_FIELD]
        if origin_fields:
            fields += ['return_against', 'po_no', 'lr_no']
            columns += ['bizhub_customer_shipment_no', 'qty', 'uom', 'conversion_factor', 'warehouse', 'rate', 'dn_detail', 'returned_qty',
                        'serial_and_batch_bundle', 'bizhub_billing_deductions']
        fields += [f'`{child}`.{key} as {key}' for key in columns] + [f'`{child}`.name as detail_name']
        filters = [['company', '=', self.config.company], ['docstatus', '=', 1]]
        if end:
            filters.append(['posting_date', 'between', [str(start), str(end)]] if start else
                           ['posting_date', '<=', str(end)])
        elif start:
            filters.append(['posting_date', '>=', str(start)])
        if customer:
            filters.append(['customer', '=', customer])
        if po_no:
            filters.append(['po_no', '=', po_no])
        if source_keys:
            filters.append(['bizhub_source_key', 'in', sorted(source_keys)])
        if waybills is not None:
            matches = await self.delivery_waybills(waybills, start=start, end=end)
            delivery_names = {row['name'] for row in matches}
            names = delivery_names.intersection(names) if names else delivery_names
            if not names:
                return []
        if item_codes:
            filters.append(['Delivery Note Item', 'item_code', 'in', sorted(item_codes)])
        if names:
            filters.append(['name', 'in', sorted(names)])
        if return_against:
            filters += [['return_against', 'in', sorted(return_against)], ['is_return', '=', 1]]
        elif not include_returns:
            filters.append(['is_return', '=', 0])
        source_filters = [['bizhub_source_key', 'like', f'{prefix}%'] for prefix in sorted(source_prefixes)]
        rows = await self.erp.list('Delivery Note', fields=fields, filters=filters,
                                  **({'or_filters': source_filters} if source_filters else {}))
        if origin_fields and any(not row.get('detail_name') for row in rows):
            raise LedgerUnavailable('正式发货单查询没有返回原生行号')
        return [dict(row, doctype='Delivery Note') for row in rows if row.get('detail_name')]

    async def shipment_reference_lines(self, targets, *, start=None, end=None, **scope):
        """Read the submitted outbound lines named by an explicit reference or legacy lookup."""
        deliveries = [target for target in targets
                      if target['doctype'] == 'Delivery Note' and target.get('docstatus', 1) == 1]
        if not deliveries:
            return []
        names = {target['name'] for target in deliveries}
        whole = {target['name'] for target in deliveries if not target.get('line')}
        exact = {(target['name'], line['name'] if isinstance(line, Mapping) else line)
                 for target in deliveries if (line := target.get('line'))}
        rows = await self.shipment_lines(start=start, end=end, names=names, origin_fields=True, **scope)
        return [row for row in rows if row['name'] in whole or (row['name'], row['detail_name']) in exact]

    async def return_invoice_lines(self, *, customer, item_codes, names=(), delivery_details=(),
                                   return_against=(), returns_only=False, stock_only=False, before=None):
        """Read original invoice lines and credits through native parent and child links."""
        child = '`tabSales Invoice Item`'
        fields = ['name', 'customer', 'customer_name', 'posting_date', 'posting_time',
                  'is_return', 'return_against', 'update_stock', 'bizhub_source_key']
        fields += [f'{child}.{key} as {key}' for key in (
            'item_code', 'item_name', 'batch_no', 'stock_qty', 'stock_uom', 'qty', 'uom', 'conversion_factor',
            'warehouse', 'rate', 'amount', 'delivery_note', 'dn_detail', 'sales_invoice_item', 'serial_and_batch_bundle')]
        fields += [f'{child}.name as detail_name']
        filters = [['company', '=', self.config.company], ['docstatus', '=', 1], ['customer', '=', customer],
                   ['is_return', '=', int(bool(return_against or returns_only))]]
        if item_codes:
            filters.append(['Sales Invoice Item', 'item_code', 'in', sorted(item_codes)])
        if return_against:
            filters.append(['return_against', 'in', sorted(return_against)])
        if names:
            filters.append(['name', 'in', sorted(names)])
        if delivery_details:
            filters.append(['Sales Invoice Item', 'dn_detail', 'in', sorted(delivery_details)])
        if stock_only:
            filters += [['update_stock', '=', 1], ['Sales Invoice Item', 'delivery_note', 'is', 'not set'],
                        ['Sales Invoice Item', 'dn_detail', 'is', 'not set']]
        if before:
            filters.append(['posting_date', '<=', str(before)])
        rows = await self.erp.list('Sales Invoice', fields=fields, filters=filters)
        if any(not row.get('detail_name') for row in rows):
            raise LedgerUnavailable('正式销售单查询没有返回原生行号')
        return [dict(row, doctype='Sales Invoice') for row in rows]

    async def origin_batch_number(self, row):
        if row.get('batch_no'):
            return row['batch_no']
        bundle = row.get('serial_and_batch_bundle')
        if not bundle:
            return None
        doc = await self.erp.get('Serial and Batch Bundle', bundle)
        entries = doc.get('entries')
        if not entries:
            raise LedgerUnavailable('原发货批次包没有明细')
        batches = {entry.get('batch_no') for entry in entries}
        # Only a single batch owns the full row's stock quantity.
        return next(iter(batches)) if len(batches) == 1 else None

    async def origin_batch(self, row, batch_no):
        return await self.origin_batch_number(row) == batch_no

    async def batch_keys(self, kind, *, items=None):
        """按原生货品登记的种类枚举批号，完整保留入库轮次。"""
        items = await self.inventory_items(kind) if items is None else items
        if not items:
            return []
        return [{'key': batch_label(row['name'], row['item']), 'batch_no': row['name'], 'item': items[row['item']]}
            for row in await self.erp.list('Batch', fields=['name', 'item'], filters=[['item', 'in', list(items)]])
            if row['item'] in items]

    async def reconciliation_details(self, *, codes=(), as_of=None, after=None, with_bundles=False, batches=None):
        """原生有效盘点明细连表一次读；空货品集合明确是空结果。"""
        if not codes or batches == []:
            return []
        child = 'tabStock Reconciliation Item'
        fields = ['name', 'posting_date', 'posting_time', 'bizhub_source_key', 'creation']
        fields += [f'`{child}`.{key} as {key}' for key in ('item_code', 'batch_no', 'qty', 'warehouse')]
        fields += [f'`{child}`.name as detail_name']
        if with_bundles:
            fields += [f'`{child}`.{key} as {key}' for key in ('serial_and_batch_bundle', 'current_serial_and_batch_bundle')]
        filters = [['company', '=', self.config.company], ['docstatus', '=', 1], ['items.item_code', 'in', list(codes)]]
        if batches:
            filters.append(["items.batch_no", "in", batches])
        if as_of:
            filters.append(['posting_date', '<=', str(as_of)])
        if after is not None:
            filters.append(['posting_date', '>=', str(after)])
        return await self.erp.list('Stock Reconciliation', fields=fields, filters=filters,
                                   order_by='posting_date, posting_time, creation, name', live=bool(batches))

    async def balances_after_reconciliation(self, documents, *, warehouses):
        """End-of-day quantities from submitted count lines and subsequent native movements."""
        if not documents or any(int(doc['docstatus']) != 1 for doc in documents):
            raise LedgerError('盘点回读缺少已提交凭证')
        days = {str(doc['posting_date']) for doc in documents}
        if len(days) != 1:
            raise LedgerError('盘点回读须为同一业务日')
        day, = days
        positions = {}
        anchors = {}
        for doc in documents:
            for item in doc['items']:
                key = item['item_code'], item['warehouse']
                if key in positions:
                    raise LedgerError('盘点回读有重复货品仓位')
                positions[key] = Decimal(str(item['qty']))
                anchors[key] = (posting_instant(doc), str(doc.get('creation') or ''))
        codes = {code for code, _ in positions}
        missing = {(code, wh) for code in codes for wh in warehouses} - positions.keys()
        if missing:
            # ERPNext removes unchanged rows. Start those warehouses at the
            # previous close and still count every movement on the answer date.
            previous = await self.balances(codes=sorted(codes), as_of=date.fromisoformat(day) - timedelta(days=1))
            previous = {(row['item_code'], row['warehouse']): row['quantity'] for row in previous}
            for key in missing:
                positions[key] = previous.get(key, Decimal(0))
                anchors[key] = (datetime.min, '')
        rows = await self.erp.list('Stock Ledger Entry', fields=[
            'name', 'item_code', 'warehouse', 'posting_date', 'posting_time', 'creation',
            'voucher_type', 'voucher_no', 'actual_qty', 'qty_after_transaction',
        ], filters=[
            ['company', '=', self.config.company], ['is_cancelled', '=', 0], ['posting_date', '=', day],
            ['item_code', 'in', sorted({code for code, _ in positions})],
            ['warehouse', 'in', sorted({wh for _, wh in positions})],
        ])
        counted = {doc['name'] for doc in documents}
        for row in sorted(rows, key=lambda row: (posting_instant(row), str(row.get('creation') or ''), row['name'])):
            key = row['item_code'], row['warehouse']
            if (key not in positions or row['voucher_no'] in counted
                    or (posting_instant(row), str(row.get('creation') or '')) <= anchors[key]):
                continue
            if row['voucher_type'] == 'Stock Reconciliation':
                positions[key] = Decimal(str(row['qty_after_transaction']))
            else:
                positions[key] += Decimal(str(row['actual_qty']))
        return [dict(item_code=code, warehouse=wh, quantity=qty) for (code, wh), qty in positions.items()]

    async def repack_batch_paths(self, batches, *, through=None):
        """Follow submitted native repacks of the same batch label. None means ambiguous."""
        starts = set(batches) - {None, ''}
        edges = await self._repack_batch_edges(starts, through=through, direction='Outward')
        return repack_paths(starts, edges)

    async def repack_batch_ancestors(self, batches, *, through):
        """Find candidate original batches for the requested batches only."""
        starts = set(batches) - {None, ''}
        return set(await self._repack_batch_edges(starts, through=through, direction='Inward'))

    async def _repack_batch_edges(self, starts, *, through, direction):
        frontier, visited = starts, set()
        edges = defaultdict(set)
        bundle_filters = [['voucher_type', '=', 'Stock Entry'], ['docstatus', '=', 1], ['is_cancelled', '=', 0]]
        batch_field = '`tabSerial and Batch Entry`.batch_no as batch_no'
        while frontier:
            visited.update(frontier)
            matches = await self.erp.list('Serial and Batch Bundle', fields=['voucher_no', batch_field],
                filters=[*bundle_filters, ['type_of_transaction', '=', direction],
                         ['Serial and Batch Entry', 'batch_no', 'in', sorted(frontier)]])
            vouchers = {row['voucher_no'] for row in matches if row['batch_no'] in frontier}
            if not vouchers:
                break
            repacks = [row['name'] for row in await self.erp.list('Stock Entry', fields=['name'], filters=[
                ['name', 'in', sorted(vouchers)], ['company', '=', self.config.company],
                ['docstatus', '=', 1], ['purpose', '=', 'Repack'],
                *([['posting_date', '<=', through.isoformat()]] if through else []),
            ])]
            if not repacks:
                break
            rows = await self.erp.list('Serial and Batch Bundle',
                fields=['voucher_no', 'type_of_transaction', 'item_code', batch_field],
                filters=[*bundle_filters, ['voucher_no', 'in', repacks]])
            following = set()
            sources = frontier if direction == 'Outward' else {
                row['batch_no'] for row in rows if row['type_of_transaction'] == 'Outward'
            }
            for source, targets in repack_edges(rows, sources).items():
                if direction == 'Outward':
                    edges[source].update(targets)
                    following.update(target for target, _ in targets if target)
                elif any(target in frontier for target, _ in targets):
                    edges[source].update(targets)
                    following.add(source)
            frontier = following - visited
        return edges

    async def balances(self, *, codes=(), batches=(), as_of=None):
        """批号取批次余额，非批号取仓库余额；失败原样抛出，不退回旧表。"""
        cutoff = as_of if isinstance(as_of, datetime) else None
        day = cutoff.date() if cutoff else as_of
        filters = [['item_code', 'in', list(codes)]] if codes else [['item_code', 'like', 'BOS-INV-%']]
        batch_filters = [['name', 'in', list(batches)]] if batches else [['item', 'in', list(codes)]] if codes else [['item', 'like', 'BOS-INV-%']]
        batched_items = {}
        for batch in await self.erp.list('Batch', fields=['name', 'item'], filters=batch_filters, live=bool(batches)):
            batched_items[batch['name']] = batch['item']
        batched = set(batched_items.values())
        result = []
        if as_of is None:
            if not codes or set(codes) - batched:
                result = [dict(row, quantity=Decimal(str(row['actual_qty'])), batch_no='') for row in
                          await self.erp.list('Bin', fields=['item_code', 'warehouse', 'actual_qty'], filters=filters, live=bool(batches))]
        else:
            # 按批次管理的货品由下面 ERPNext 的批次结存按日期给出，不读流水；只有不分批次的货品取那一刻每个仓最后一条的
            # 发生后结存（盘点单的流水“变动数”记 0、结存记在“发生后结存”里，不能把变动数加总）。
            plain = [code for code in codes if code not in batched] if codes else None
            if plain is None or plain:
                ledger_filters = [['item_code', 'in', plain]] if plain else filters + ([['item_code', 'not in', sorted(batched)]] if batched else [])
                latest = {}
                for row in await self.erp.list('Stock Ledger Entry', fields=['item_code', 'warehouse', 'qty_after_transaction',
                        'posting_date', 'posting_time', 'creation', 'name'],
                        filters=ledger_filters + [['company', '=', self.config.company], ['posting_date', '<=', str(day)], ['is_cancelled', '=', 0]]):
                    stamp = posting_instant(row)
                    if cutoff and stamp > cutoff:
                        continue
                    key = row['item_code'], row['warehouse']
                    order = (stamp, str(row.get('creation') or ''), str(row.get('name') or ''))
                    if key not in latest or order > latest[key][0]:
                        latest[key] = (order, Decimal(str(row['qty_after_transaction'])))
                result = [dict(item_code=code, warehouse=wh, quantity=qty, batch_no='') for (code, wh), (_o, qty) in latest.items()]
        warehouses = {r['name'] for r in await self.erp.list('Warehouse', fields=['name'], filters=[['company', '=', self.config.company]])}
        result = [r for r in result if r['item_code'] not in batched]
        if batched:
            # 原生接口支持一次读可见仓的批号结存；按已读货品/仓库集合裁取，不逐件跨网。
            params = {'for_stock_levels': True, 'consider_negative_batches': True,
                      'ignore_reserved_stock': True}
            if len(batches) == 1:
                params["batch_no"] = next(iter(batches))
            if as_of is not None:
                params.update(posting_date=str(day), posting_time=cutoff.strftime('%H:%M:%S') if cutoff else '23:59:59',
                              do_not_check_future_batches=True)
            rows = await self.erp.call('erpnext.stock.doctype.batch.batch.get_batch_qty', **params)
            if not isinstance(rows, list) or any(not {'batch_no', 'warehouse', 'qty'} <= r.keys() for r in rows):
                raise LedgerUnavailable('批次余额返回不完整')
            result.extend(dict(item_code=batched_items[r['batch_no']], batch_no=r['batch_no'],
                               warehouse=r['warehouse'], quantity=Decimal(str(r['qty']))) for r in rows
                          if r['batch_no'] in batched_items and Decimal(str(r['qty'])))
        return [r for r in result if r['warehouse'] in warehouses]


async def inventory_source_links(db, sources, *, limit=20):
    """旧 SQLite 单据头表已封存停用，调用方直接读 ERPNext 原生库存单据。"""
    _ = (db, sources, limit)
    return []


async def native_stock_report(erp, *, company: str, ledger: bool, from_date: date, to_date: date,
                              warehouse: str = "", item_code: str = "") -> dict:
    """只用本人权限。未开账指所查日期前公司尚无有效库存流水，与筛选后无余额分开。"""
    report = "Stock Ledger" if ledger else "Stock Balance"

    def unavailable(status):
        return dict(status=status, report=report, rows=None, quantity=None, value=None)

    if not company:
        return unavailable("unopened")
    if from_date > to_date or (to_date - from_date).days > 366:
        raise ValueError("请核对日期，单次最多查一年")
    filters = dict(company=company, from_date=from_date.isoformat(), to_date=to_date.isoformat())
    if warehouse:
        filters["warehouse"] = [warehouse]
    if item_code:
        filters["item_code"] = [item_code]
    try:
        companies = await erp.read_method_get("frappe.client.get_list", doctype="Company", fields='["name"]',
                                              filters=json.dumps({"name": company}), limit_page_length=1)
        if not isinstance(companies, list):
            return unavailable("failed")
        if not companies or companies[0].get("name") != company:
            return unavailable("forbidden")
        data = await erp.read_method_get("frappe.desk.query_report.run", report_name=report, filters=json.dumps(filters),
                                         ignore_prepared_report=1)
        if not isinstance(data, dict) or not isinstance(data.get("result"), list) or data.get("prepared_report"):
            return unavailable("failed")
        rows = []
        for index, row in enumerate(data["result"]):
            # Frappe add_total_row 在字典明细后附加数组。日期列起头的流水合计没有文字。
            labels = {"total", "合计", "总计"}
            if isinstance(row, list) and row and index == len(data["result"]) - 1 and (
                    str(row[0]).strip().casefold() in labels or ledger and not row[0] and data.get("add_total_row")):
                continue
            if not isinstance(row, dict):
                return unavailable("failed")
            if (row.get("is_total_row") or row.get("is_total") or
                    not row.get("warehouse") and str(row.get("item_code") or "").strip().casefold() in labels):
                continue
            if not ledger and (not row.get("item_code") or not row.get("warehouse")):
                return unavailable("failed")
            rows.append(row)
        if not rows:
            posted = await erp.read_method_get("frappe.client.get_list", doctype="Stock Ledger Entry",
                filters=json.dumps([["company", "=", company], ["is_cancelled", "=", 0],
                                    ["posting_date", "<=", to_date.isoformat()]]), limit_page_length=1)
            if not isinstance(posted, list):
                return unavailable("failed")
            if not posted:
                return unavailable("unopened")
        if ledger:
            return dict(status="ok", report=report, rows=rows)
        quantity, value = (sum((Decimal(str(row[key])) for row in rows), Decimal(0))
                           for key in ("bal_qty", "bal_val"))
        if not quantity.is_finite() or not value.is_finite():
            return unavailable("failed")
        return dict(status="ok", report=report, rows=rows, quantity=quantity, value=value)
    except LedgerError as exc:
        return unavailable("forbidden" if exc.status_code in (401, 403) else "failed")
    except PermissionError:
        return unavailable("forbidden")
    except (LedgerUnavailable, KeyError, ArithmeticError, TypeError, ValueError):
        return unavailable("failed")
