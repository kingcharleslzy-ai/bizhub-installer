"""单据库存端口的 ERPNext 实现；企业只交货品身份、单位和库位配置。"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import replace
from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal

from backend.kernel.runtime.public import DocumentKernelError, PostedMove
from backend.modules.platform.operations.public import (
    LedgerCancellationPermissionDenied, LedgerError, LedgerUnavailable, MIGRATION_KEY_PREFIX, base_key, fingerprint, identity_of,
    remap_prior_names, resolve_prior_reference,
)
from backend.modules.inventory.public.erpnext import InventoryLedger, NAMESPACE, LINE_FIELD, native_document_notes, map_row, quantity, source_identity, warehouse
from .policy import material_policy
from backend.modules.inventory.public.erpnext import batch_number, batch_label, source_content, inventory_wait_keys, native_virtual_location, counted, pending_plans
from backend.modules.inventory.public.erpnext import document_group, entry_type, posting_instant

_SOURCE = ContextVar('inventory_intake_source', default=None)
# 正在记账的单据（单据号 → 这次要记的库存翻译）：新单、改单的这一版还没存进本地时，回读按它认原生明细是哪一行。
_INFLIGHT_LINES = ContextVar('inventory_inflight_lines', default=None)
MOVE_REFS_LINK = 'inventory_move_refs'
USE_LOSS_LINE_SUFFIX = ':use-loss'
logger = logging.getLogger(__name__)


def _matches_recorded_payload(incoming, recorded, carried_fields):
    if isinstance(incoming, dict) and isinstance(recorded, dict):
        return all(_matches_recorded_payload(incoming.get(key), recorded.get(key), carried_fields)
                   for key in incoming.keys() | recorded.keys()
                   if key not in carried_fields or incoming.get(key) not in (None, '', [], ()))
    if isinstance(incoming, (list, tuple)) and isinstance(recorded, (list, tuple)):
        return len(incoming) == len(recorded) and all(
            _matches_recorded_payload(left, right, carried_fields) for left, right in zip(incoming, recorded))
    return incoming == recorded


def _matches_recorded_command(command, saved, *, carried_fields=(), provenance_fields=(), include_split=False):
    if saved.doc_type != command.doc_type or saved.source.kind != command.source.kind:
        return False
    if saved.source != command.source and not (include_split and saved.source.ref.startswith(command.source.ref + ':')):
        return False
    incoming = {key: value for key, value in command.payload.items() if key not in provenance_fields}
    recorded = {key: value for key, value in saved.payload.items() if key not in provenance_fields}
    return _matches_recorded_payload(incoming, recorded, carried_fields)


async def _migrated_vouchers(ledger, db, document_id, body):
    """切换前老单在新站的那组库存单（旧 SQLite 库存行表已封存，仅按 body.row_refs 查搬迁凭证）。"""
    from backend.kernel.runtime.public import row_refs
    _ = (db, document_id)
    refs = set(row_refs(body))
    if not refs:
        raise LedgerError('切换前的老单没有记老表行号，请转值班台人工核对，账未改动。')
    document = body.get('document') or {}
    reference = ledger.settings.get('legacy_stocktake_references', {}).get(document.get('doc_type'))
    stocktake_key = None
    if reference:
        stocktake_id = (document.get('header') or {}).get(reference['field'])
        if type(stocktake_id) is int and stocktake_id > 0:
            stocktake_key = f"{MIGRATION_KEY_PREFIX}{reference['table']}:{stocktake_id}"
    originals = await ledger.migrated_vouchers(refs, stocktake_key=stocktake_key)
    if any(not doc.get('modified') for doc in originals):
        raise LedgerError('切换前的老单在新站没认到唯一有效的正式单，请转值班台人工核对，账未改动。')
    return originals


def _stock_entry_inputs(doc, identity):
    return Counter((row['item_code'], row[identity], row['s_warehouse'], Decimal(str(row['qty'])))
                   for row in doc['items'] if row.get('s_warehouse') and row.get(identity))


async def recorded_stock_replay(db, command, *, carried_fields=(), provenance_fields=(),
                                include_split=False, moves_stock=True, legacy_matches=None):
    """旧 SQLite 单据头表已封存停用，不再提供旧本地单据重放证明，返回 None。"""
    _ = (db, command, carried_fields, provenance_fields, include_split, moves_stock, legacy_matches)
    return None


def stock_replay_result(documents):
    return {'created': 0, 'cancelled': 0, 'unchanged': max(1, len(documents)), 'requests': 0,
            'documents': [doc['name'] for _, doc in documents]}


def move_number(value):
    return int(fingerprint({'erpnext_stock_move': value})[:12], 16)


async def _current_party_name(db, party_id):
    from backend.modules.master_data.public import master_source, run_standard_read

    def resolve(connection):
        source = master_source(connection)
        current, seen = int(party_id), set()
        while current not in seen:
            seen.add(current)
            party = source.entity("business_parties", current)
            if party is None:
                raise LedgerError(f'出货客户 {party_id} 不存在')
            successor = party.get("successor_party_id")
            if not successor:
                return str(party.get("canonical_name") or "")
            current = int(successor)
        raise LedgerError(f'出货客户 {party_id} 的接替关系成环')

    return await run_standard_read(db, resolve)


def native_move_number(source_key, detail, values):
    """技术重建保留业务移动身份；真正更正按原生内容键及明细业务内容换身份。"""
    if not values.get('line_key'):
        return move_number(detail.get('detail_name') or detail.get('name'))
    return move_number({'source_key': ':'.join(source_key.split(':')[:4]),
        'move': {key: value for key, value in values.items() if key != 'refs'},
        'slot': {key: detail.get(key) for key in ('item_code', 'batch_no', 's_warehouse', 't_warehouse', 'warehouse')}})


def measured_piece_loss_row(row, location, amount):
    move = row['_move']
    refs = {key: value for key, value in move['refs'].items()
            if key not in ('posting_attention', 'repack_group', 'repack_measures_loss')}
    return {**row, 'to': location, 'quantity': str(amount), 'weight_g': amount,
            '_move': {**move, 'line_key': move['line_key'] + USE_LOSS_LINE_SUFFIX,
                      'to_location': location, 'quantity': Decimal(0), 'weight_g': amount, 'refs': refs}}


def _business_clock(moment):
    """单据提交时刻（库里存世界时）→ 业务时区的时钟，和过账日、切换点同一口径（原来直接取世界时，早 8 小时）。"""
    if moment is None:
        return '00:00:00'
    from datetime import UTC
    from zoneinfo import ZoneInfo
    from backend.config import settings
    return moment.replace(tzinfo=UTC).astimezone(ZoneInfo(settings.business_timezone)).strftime('%H:%M:%S')


def is_zero_weight_scrap_closure(settings, kind, line):
    """明确 0 克生产入库报废闭环：按克记、非盘点、明确传 0（非 None）、来自生产入库源、去向为报废、且绑定生产轮次。

    为什么与未称重（weight_g is None）分开（所有者 12-10 批复）：
    - 未称重（None）的报废品仍走缺省克重规则；
    - 明确 0 克生产报废闭环绝不套缺省克重、不建有重量的库存流水，只把空批次置停用并回挂 Production Run；
    - 普通非报废或未绑定生产轮次的 0 克移动（如销售、调拨误填 0 克）仍按非法数量拦截。
    """
    key = str(line.item_key)
    weighed = kind in settings.get('weight_kinds', ()) and not counted(settings, kind, key)
    if not weighed or getattr(line, 'qty_after', None) is not None:
        return False
    weight = line.weight_g
    if weight is None:
        return False
    try:
        numeric = Decimal(str(weight))
    except Exception:
        return False
    if not numeric.is_finite() or numeric != 0:
        return False
    refs = getattr(line, 'refs', None) or {}
    return (
        line.from_location in settings.get('cycle_origins', {}).get(kind, ())
        and line.to_location == 'scrap'
        and bool(refs.get('production_run'))
    )


def _read_memo():
    """只读请求范围（网页查看、快照重算）里的本次记忆；写入路径不在范围里，返回 None 照常现查。"""
    from backend.kernel.runtime.public import read_request_cache
    cache = read_request_cache()
    return None if cache is None else cache.setdefault('inventory_adapter_memo', {})


class ErpStockAdapter:
    # 原生账本负责写时/撤时的全时段负余额校验，不再用冻结的旧流水判断。
    owner_checks_balance = True
    native_stock_ref_fields = ()

    @staticmethod
    def ledger_rows(moves):
        from backend.modules.inventory.public import LedgerMove
        rows = []
        for move in moves:
            label = move.refs.get('_erpnext_source_label') or ''
            model, separator, identity = label.partition(':')
            legacy = separator and identity.isdigit()
            rows.append(LedgerMove(move_date=move.move_date, spec=move.item_key, from_location=move.from_location,
                to_location=move.to_location, quantity=int(move.quantity) if move.quantity % 1 == 0 else move.quantity,
                source_model=model if legacy else 'business_document' if move.document_id is not None else 'erpnext_inventory', source_id=int(identity) if legacy else move.document_id or move.move_id,
                source_line_key=move.line_key or str(move.move_id), qty_after=move.qty_after,
                pair_source=('business_document', move.refs['_pair_document_ids'][0]) if len(move.refs.get('_pair_document_ids') or ()) == 1 else None, pair_date=move.refs.get('_pair_date'),
                document_type=move.refs.get('_document_type') or '', source_kind=move.refs.get('_source_kind') or '',
                batch_no=move.refs.get('_batch_no'), posting_order=tuple(str(move.refs.get(key) or '') for key in ('_posting_time', '_creation', '_erpnext_document', '_detail_idx'))))
        return rows

    @staticmethod
    def locations_for_warehouse(settings, kind, name):
        locations = list(settings['warehouses'].get(kind, {}))
        prefixes = tuple(settings.get('warehouse_prefixes', {}).get(kind, {}))
        locations += [loc for loc in settings.get('location_names', {})
                      if loc not in locations and prefixes and loc.startswith(prefixes)]
        return [loc for loc in locations if warehouse(settings, kind, loc) == name]

    @staticmethod
    def balance_at(moves, locations, *, item_key=None, field='quantity'):
        locations = {locations} if isinstance(locations, str) else set(locations)
        return sum((Decimal(str(getattr(move, field) or 0)) * (
            int(move.to_location in locations) - int(move.from_location in locations))
            for move in moves if item_key is None or move.item_key == item_key), Decimal(0))

    def native_location(self, settings, kind, label, wh, fallback, side, posting_type=None):
        """原生明细一端的库位：来源行记的库位和仓库对得上就用它；虚拟一端（无仓库）先按原生移动类型认，再按企业参数；
        其余按仓库认唯一库位。"""
        if fallback:
            try:
                if warehouse(settings, kind, fallback) == wh:
                    return settings.get('native_location_aliases', {}).get(kind, {}).get(fallback, fallback)
            except LedgerError:
                pass
        if not wh:
            return native_virtual_location(settings, kind, posting_type, side)
        rule = settings.get('batch_kinds', {}).get(kind)
        if rule and label != rule.get('default'):
            for prefix in rule.get('location_prefixes', ()):
                loc = prefix + (label or '')
                if warehouse(settings, kind, loc) == wh:
                    return loc
        configured = self.locations_for_warehouse(settings, kind, wh)
        if configured:
            return configured[0]
        return None

    @staticmethod
    def native_stock_line(settings, kind, source_rows, detail, posting_type):
        """Read the original source row, or its generated weight-only loss line."""
        line_key = str(detail.get(LINE_FIELD) or detail.get('line_key') or '')
        loss_location = settings.get('measured_piece_kinds', {}).get(kind)
        if (posting_type == 'Material Issue' and loss_location and line_key.endswith(USE_LOSS_LINE_SUFFIX)
                and detail.get('s_warehouse') and not detail.get('t_warehouse')):
            parent = source_rows.get(line_key.removesuffix(USE_LOSS_LINE_SUFFIX))
            if parent is not None:
                return measured_piece_loss_row(parent, loss_location, Decimal(str(detail['qty']))), loss_location
            return None, loss_location
        return source_rows.get(line_key), None

    async def lines_for(self, db, document_id, body, kind):
        """这张单这一品类的库存翻译（按来源行号）：正在记账的单用这次要记的那份，其余用本单当前版本。"""
        inflight = (_INFLIGHT_LINES.get() or {}).get(int(document_id)) if document_id is not None else None
        if inflight is not None:
            return {str(row['_move'].get('line_key') or ''): row for row in inflight if row['kind'] == kind}
        return await self.document_lines(db, body, kind)

    async def earlier_lines(self, db, document_id, kind):
        """旧 SQLite 单据版本表已封存停用，返回空映射。"""
        _ = (db, document_id, kind)
        return {}

    async def document_lines(self, db, body, kind):
        """本单当前版本里这一品类的库存翻译，按来源行号：原生明细凭自带的来源行号认回这一行。"""
        from backend.kernel.runtime.public import document_catalog, snapshot_moves
        from types import SimpleNamespace
        context = SimpleNamespace(header=(body.get('document') or {}).get('header') or {})
        rows = [await document_catalog().adapter(move.item_kind).raw_line(db, move, document=context)
                for move in snapshot_moves(body) if hasattr(document_catalog().adapter(move.item_kind), 'raw_line')]
        return {str(row['_move'].get('line_key') or ''): row for row in rows if row['kind'] == kind}

    @staticmethod
    def stock_unit(kind, settings, key=None):
        if counted(settings, kind, key):
            return '件'
        return '克' if kind in settings.get('weight_kinds', ()) else settings.get('piece_kinds', {}).get(kind, '')

    @staticmethod
    def native_amounts(selected, values, amount, settings, unit_weight=None):
        """一条原生明细的（件数，克重）：原生数量按库存单位记，件数按来源单据这一行的件数照原生占比折算。

        按克记的品类（weight_kinds）原生数量就是克；按件记、另带克重的（piece_kinds）原生数量是件；其余只有数量。
        ``unit_weight``：这件原生货品按件记（库存单位是件，见 ``counted_unit_weights``）时它的单件预估克重。
        按件还是按克看原生货品自己的单位，不看物品键：同一类换成按件以前的按克货品仍按克读（两种货品同一个物品键）。"""
        kind = selected['kind']
        own = Decimal(str(selected.get('quantity') or 0))
        share = (Decimal(str(values['quantity'])) * amount / own) if own else amount
        if unit_weight is not None:
            return amount, amount * unit_weight   # 按件数记的那几类：原生数量就是件数，克数是件数×单件预估
        if kind in settings.get('weight_kinds', ()):
            # 一个批次一件的整件进出，件数就是来源行的件数（不按克数折算：整件出库出的是结存克数）；
            # 其余按克记的件数就是克数。
            return (Decimal(str(values['quantity'])) if kind in settings.get('piece_batch_kinds', ()) else amount), amount
        if kind in settings.get('piece_kinds', {}):
            weight = values.get('weight_g')
            return amount, None if weight is None else Decimal(str(weight)) * amount / Decimal(str(values['quantity']))
        return (share if kind == 'material' else amount), None

    @contextmanager
    def intake_context(self, command):
        token = _SOURCE.set((command.doc_type, command.source.kind, command.source.ref))
        try:
            yield
        finally:
            _SOURCE.reset(token)

    def source_excluded(self, move):
        source = _SOURCE.get()
        return bool(source and source_identity(':'.join(source)) in {
            move.refs.get('_erpnext_source_identity'), *move.refs.get('_erpnext_source_aliases', ())})

    async def context_moves(self, db, excluded=(), *, item_keys=()):
        _ = excluded
        source = _SOURCE.get()
        if not source:
            return []
        return [move for move in await self.history_moves(db, item_keys) if self.source_excluded(move)]

    @staticmethod
    def has_bound_session(db):
        return getattr(db, 'bind', None) is not None

    async def ledger(self, db):
        _ = db
        settings = dict(material_policy().shadow_settings())
        ledger = InventoryLedger(settings=settings)
        if getattr(self, 'table_item_kind', self.item_kind) == 'material':
            from backend.kernel.runtime.public import once_per_read
            locations = await once_per_read('material_inventory_location_keys', ledger.config.company,
                                            lambda: self._material_locations(ledger))
            settings['warehouses'] = {**settings['warehouses'], 'material': {
                **settings['warehouses'].get('material', {}), **locations}}
            ledger.settings = settings
            await ledger.read_warehouse_settings()
        return ledger

    @classmethod
    async def active_material_locations(cls):
        ledger = InventoryLedger(settings=material_policy().shadow_settings())
        try:
            return [(warehouse, original) for warehouse, original in await cls.material_location_records(ledger)
                    if not warehouse["disabled"] and original.get("item_kind") == "material"
                    and original.get("usage") != "virtual" and original.get("status") == "active"]
        finally:
            await ledger.close()

    @staticmethod
    async def _material_locations(ledger):
        locations = {}
        for row, original in await ErpStockAdapter.material_location_records(ledger):
            key = original['key']
            if key in locations and locations[key] != row['warehouse_name']:
                raise LedgerError('库位来源记录对应多个仓库')
            locations[key] = row['warehouse_name']
        return locations

    @staticmethod
    async def material_location_records(ledger):
        rows = await ledger.erp.list('Warehouse', fields=['name', 'warehouse_name', 'disabled', 'bizhub_source_key'],
                                    filters=[['company', '=', ledger.config.company], ['is_group', '=', 0],
                                             ['bizhub_source_key', 'like', 'opening:locations:%']])
        by_name = {row['name']: row for row in rows}
        if not by_name:
            return []
        files = await ledger.erp.list('File', fields=['attached_to_name', 'file_url', 'file_name'], filters=[
            ['attached_to_doctype', '=', 'Warehouse'], ['attached_to_name', 'in', sorted(by_name)],
            ['is_private', '=', 1], ['file_name', 'like', 'legacy-locations-%.json']])
        locations = []
        for file in files:
            row = by_name[file['attached_to_name']]
            raw = await ledger.erp.read_private_file(file['file_url'])
            if raw is None:
                raise LedgerError('库位来源记录无法读取')
            archive = json.loads(raw)
            for fact in archive.get('sources') or ():
                original = fact.get('original') or {}
                if (fact.get('key') == f"locations:{original.get('id')}"
                        and 'opening:' + fact['key'] == archive.get('key') and original.get('key')
                        and file['file_name'] == f"legacy-locations-{original['id']}.json"):
                    locations.append((row, original))
        return locations

    async def resolve_migrated_document(self, db, head, spec, body):
        from backend.kernel.runtime.public import MigratedDocumentEffect, row_refs

        # 有老表行就先认正式单，除非目录明确登记仍以老表为账。库存历史起点只用来识别站点。
        if spec.legacy_ledger or not row_refs(body):
            return None

        code = 'migrated_document_unresolved'
        risk = 'formal_relation_ambiguous'
        try:
            ledger = InventoryLedger(settings=material_policy().shadow_settings())
            try:
                try:
                    marker = await ledger.erp.native_history_from(refresh_field=True)
                except (LedgerError, LedgerUnavailable, ValueError, TypeError, AttributeError) as exc:
                    raise DocumentKernelError(code, '现在读不到站点设置，请转值班台人工核对，账未改动。', risk_code=risk) from exc
                if not marker:
                    return None
                originals = await _migrated_vouchers(ledger, db, head.id, body)
            finally:
                await ledger.close()
        except (LedgerUnavailable, ValueError, TypeError) as exc:
            raise DocumentKernelError(code, '现在读不到新站或正式单据，请转值班台人工核对，账未改动。', risk_code=risk) from exc
        except LedgerError as exc:
            raise DocumentKernelError(code, str(exc), risk_code=risk) from exc

        async def apply(db, *, reason, actor, preview=None, dry_run=False):
            from backend.kernel.runtime.public import is_preview_only

            ledger = InventoryLedger(settings=material_policy().shadow_settings())
            try:
                inspect_only = dry_run or is_preview_only()
                if preview is None:
                    result = await ledger.correct_stock_documents(
                        [(doc['doctype'], doc) for doc in originals], reason=reason, preview=inspect_only,
                        require_active=True)
                else:
                    lines = preview.planned_moves
                    label = f'{spec.doc_type}:{head.source_kind}:{head.source_ref}'
                    when = min(originals, key=posting_instant).get('posting_time') or '00:00:00'
                    rows = [{**row, '_direct_stock': True, 'source': source_identity(label), 'source_label': label}
                            for row in await self.source_rows(db, lines, when=when, document=preview.document)]
                    rows = await self.prepare_source_rows(db, ledger, label, rows, lines, document_id=head.id,
                                                          document=preview.document, originals=originals)
                    result = await ledger.correct_migrated_stock_source(
                        originals, rows, reason=reason, actor=actor, preview=inspect_only)
                if any(doc['name'] not in (result.get('cancelled') or ()) for doc in originals):
                    raise DocumentKernelError(code, '新站未确认作废原单，请在值班台核对正式单状态。', risk_code=risk)
                return result
            except LedgerCancellationPermissionDenied as exc:
                kinds = '、'.join(dict.fromkeys(doc['doctype'] for doc in originals))
                raise DocumentKernelError(
                    'migrated_document_permission_denied',
                    f"新站上值班台账号没有作废或修订这类正式单（{kinds}）的权限，这件先转值班台人工处理，账未改动。",
                    risk_code='formal_write_permission_missing',
                ) from exc
            except (LedgerError, LedgerUnavailable) as exc:
                raise DocumentKernelError(code, str(exc), risk_code=risk) from exc
            finally:
                await ledger.close()

        identity = ((originals[0]['doctype'], originals[0]['name']) if len(originals) == 1 else
                    ('migrated_group', ','.join(sorted(f"{doc['doctype']}:{doc['name']}" for doc in originals))))
        return MigratedDocumentEffect(identity, apply)

    async def ledger_scale(self, db):
        """账本数量字段最末一位（库存移动明细数量精度，例 0.001）；精度一个进程读一次，见 ``qty_places``。"""
        ledger = InventoryLedger()
        try:
            return Decimal(1).scaleb(-await ledger.qty_places('Stock Entry Detail'))
        finally:
            await ledger.close()

    async def raw_line(self, db, line, *, when='00:00:00', document=None, material_target_unit=None):
        kind = getattr(self, 'table_item_kind', self.item_kind)
        key = str(line.item_key)
        unit = None
        # 按克记的品类（企业参数 weight_kinds）：账本数量就是克重；没写克重的按企业缺省（每件克数×件数，备注写明），没有缺省就拒收。
        settings = material_policy().shadow_settings()
        # 同一品类里按件数记的那几类（企业参数 counted_keys）：数量是件数，单上的克数只作这张单的附带。
        weighed = kind in settings.get('weight_kinds', ()) and not counted(settings, kind, key)
        weight = line.weight_g
        zero_weight_closure = is_zero_weight_scrap_closure(settings, kind, line)
        qty, note = (weight if weighed else line.quantity), None
        if weighed and qty is None and getattr(line, 'qty_after', None) is None:
            default = material_policy().missing_weight(kind, line)
            if default is not None:
                qty, note = default[0] * Decimal(str(line.quantity)), default[1]
                weight = qty
            elif kind in settings.get('piece_batch_kinds', ()) and warehouse(settings, kind, line.from_location):
                # 整件出库（卖出、归废、领料一整块）：出多少克在写入前按这件此刻的结存定（见 replace_document），不用单据报的克重。
                qty = line.quantity
        count = getattr(line, 'qty_after', None)
        if weighed and count is not None:
            # 盘点：按克记的品类盘后数也是克。盘没了就是 0；写了克重用克重；没写的按企业缺省（每件克数×盘后件数）。
            qty = line.quantity
            if Decimal(str(count)) == 0:
                count = Decimal(0)
            elif line.weight_g is not None:
                count = Decimal(str(line.weight_g))
            elif (default := material_policy().missing_weight(kind, line)) is not None:
                count, note = default[0] * Decimal(str(count)), default[1]
            else:
                raise LedgerError('盘点缺克重，不能用件数冒充')
        if qty is None:
            raise LedgerError('库存移动缺克重，不能用件数冒充')
        if kind == 'material':
            from .material_inventory_event_service import material_location_target, material_move_masters, convert_material_quantity
            item, source_unit = await material_move_masters(db, key, line.refs.get('unit_id'))
            targets = [material_target_unit] if material_target_unit is not None else []
            for location_key in (() if targets else (line.from_location, line.to_location)):
                from .material_moves import MATERIAL_VIRTUAL_LOCATIONS
                if location_key not in MATERIAL_VIRTUAL_LOCATIONS:
                    target, _baseline, _cutoff = await material_location_target(db, item, location_key)
                    if target:
                        targets.append(target)
            if not targets or len({r.id for r in targets}) != 1 or source_unit is None:
                raise LedgerError('物料库存单位不唯一，不能猜换算')
            qty = await convert_material_quantity(db, item.id, qty, source_unit=source_unit, target_unit=targets[0])
            unit = targets[0].display_name
        if getattr(line, 'qty_after', None) is None:
            amount = Decimal(str(qty))
            if not amount.is_finite() or (amount < 0 if zero_weight_closure else amount <= 0):
                raise DocumentKernelError('stock_move_quantity_invalid', str(qty), risk_code='numeric_closure_failed')
            if line.weight_g is not None and (not Decimal(str(line.weight_g)).is_finite() or Decimal(str(line.weight_g)) < 0):
                raise DocumentKernelError('stock_move_quantity_invalid', str(line.weight_g), risk_code='numeric_closure_failed')
            if kind not in settings.get('fractional_quantity_kinds', ()) and Decimal(str(line.quantity)) % 1:
                raise DocumentKernelError('stock_move_quantity_invalid', str(line.quantity), risk_code='numeric_closure_failed')
        item = await material_policy().inventory_item(db, kind, key, unit=unit, document=document)
        row = {'date': str(line.move_date), 'time': when, 'kind': kind, 'item': item,
               'batch_no': key if kind in settings.get('batch_item_key_kinds', ()) else '', 'quantity': str(qty),
               'from': line.from_location, 'to': line.to_location,
               'weight_g': weight,
               '_move': {**{key: getattr(line, key) for key in ('item_kind', 'item_key', 'line_key', 'from_location', 'to_location', 'quantity', 'weight_g', 'move_date', 'party_id')}, 'refs': dict(line.refs)}}
        if zero_weight_closure:
            row['_zero_weight_closure'] = True
            row['batch_date'] = str(line.move_date)
        if document and document.header.get('protect_stock_reconciliation'):
            row['_protect_stock_reconciliation'] = True
        # 负责方给这一行的说明（如贵金属实称克重与扣账数不同）随行带进单据备注，备注不进指纹。
        note = '；'.join(filter(None, (note, (line.refs or {}).get('stock_note'))))
        if note:
            row['note'] = note
        rules = getattr(self, 'allocation_rules', None)
        if rules is not None:
            row['_stocktake_locations'] = {side: rules.removal_order.get(row[side], (row[side],)) for side in ('from', 'to')}
            row['_stocktake_items'] = {location: await material_policy().inventory_item(db, kind, rules.group(key, location), document=document)
                for locations in row['_stocktake_locations'].values() for location in locations}
            for side in ('from', 'to'):
                grouped = rules.group(key, row[side])
                row[side + '_item'] = await material_policy().inventory_item(db, kind, grouped, document=document)
        if count is not None:
            row['count'] = str(count)
        return row

    async def item_codes(self, db, keys, ledger):
        """读写共用货品身份；物料读取覆盖正式单位及原生实际用过的所有单位编码。
        只读请求里同一组货品只认一次（一次页面读数会经移动、盘点、事件多次走到这里，逐个货品查库）。"""
        kind = getattr(self, 'table_item_kind', self.item_kind)
        memo = _read_memo()
        memo_key = ('item_codes', kind, frozenset(map(str, keys)))
        if memo is not None and memo_key in memo:
            codes, units = memo[memo_key]
            return dict(codes), dict(units)
        codes, units = await self._item_codes(db, keys, ledger, kind)
        if memo is not None:
            memo[memo_key] = (dict(codes), dict(units))
        return codes, units

    async def counted_unit_weights(self, ledger, codes):
        """按件数记的那几类（企业参数 counted_keys）货品的原生“单件重量”：克重是预估，件数 × 它（换算时设一次，进出不改）。
        只认库存单位真是件的货品：换成按件以前的按克货品和新货品同一个物品键，它的数量是克，不在这里。"""
        kind = getattr(self, 'table_item_kind', self.item_kind)
        wanted = [code for code, key in codes.items() if counted(ledger.settings, kind, key)]
        if not wanted:
            return {}
        piece = self.stock_unit(kind, ledger.settings, next(key for code, key in codes.items() if code in wanted))
        return {row['name']: Decimal(str(row.get('weight_per_unit') or 0)) for row in await ledger.erp.list(
            'Item', fields=['name', 'weight_per_unit', 'stock_uom'], filters=[['name', 'in', wanted]])
            if row.get('stock_uom') == piece}

    async def _item_codes(self, db, keys, ledger, kind):
        codes, units = {}, {}
        if kind == 'material':
            # 原生只认单位叫法；同一叫法有在用和已停用两条时认在用那条（停用的旧单位记录不能拿来换算，否则同一个“瓶”也换不过去）。
            from types import SimpleNamespace
            from backend.modules.master_data.public import master_source, run_standard_read

            rows = await run_standard_read(None, lambda connection: master_source(connection).units())
            candidates = [SimpleNamespace(**dict(row)) for row in rows]
            native = await ledger.erp.list('Item', fields=['name', 'stock_uom'], filters=[['name', 'like', 'BOS-INV-%']])
            native_units = {row['name']: row['stock_uom'] for row in native}
            used = set(native_units.values())
            for key in keys:
                for unit in sorted(candidates, key=lambda unit: (unit.status != 'active', unit.id)):
                    if unit.display_name not in used:
                        continue
                    item = await material_policy().inventory_item(db, kind, key, unit=unit.display_name, read_only=True)
                    code = map_row({'kind': kind, 'item': item}, ledger.settings)['item_code']
                    if code not in units and native_units.get(code) == unit.display_name:
                        codes[code], units[code] = str(key), unit
            refs = await ledger.erp.list('BizHub Master Ref', parent='Item', fields=['parent', 'ref_id'],
                filters=[['parenttype', '=', 'Item'], ['parentfield', '=', 'bizhub_master_refs'],
                         ['ref_table', '=', 'material_items'], ['ref_id', 'in', list(keys)]])
            legacy = {row['parent']: str(row['ref_id']) for row in refs if row['parent'].startswith('BH-LEGACY-')}
            if legacy:
                by_name = {}
                for unit in sorted(candidates, key=lambda unit: (unit.status != 'active', unit.id)):
                    by_name.setdefault(unit.display_name, unit)
                for row in await ledger.erp.list('Item', fields=['name', 'stock_uom'],
                        filters=[['name', 'in', list(legacy)], ['is_stock_item', '=', 1]]):
                    if row['stock_uom'] not in by_name:
                        raise LedgerError('历史物料库存单位未闭合')
                    codes[row['name']], units[row['name']] = legacy[row['name']], by_name[row['stock_uom']]
            return codes, units
        rules = getattr(self, 'allocation_rules', None)
        keys = set(map(str, keys))
        if rules:
            keys |= {rules.group(key, location) for key in keys for location in rules.stock_locations}
        has_aliases = kind in ledger.settings.get('item_key_alias_kinds', ())
        for key in sorted(keys) if has_aliases else keys:
            item = await material_policy().inventory_item(db, kind, key, read_only=True)
            if item is not None:
                code = map_row({'kind': kind, 'item': item}, ledger.settings)['item_code']
                # Keep the caller's key for document matching, preferring the physical key if both were requested.
                if not has_aliases or code not in codes or key == item['identity'].partition(':')[2]:
                    codes[code] = key
        return codes, units

    async def material_uom_factors(self, db, item_id, target_unit, voucher_code=None):
        """Use the original voucher's Item for replay and the target standard Item for new registrations."""
        ledger = await self.ledger(db)
        try:
            item = await material_policy().inventory_item(db, 'material', str(item_id), unit=target_unit.display_name,
                                                          read_only=True)
            code = voucher_code or map_row({'kind': 'material', 'item': item}, ledger.settings)['item_code']
            if not await ledger.erp.list('Item', fields=['name'], filters=[['name', '=', code]]):
                return {}
            return await ledger.item_uom_factors(code)
        finally:
            await ledger.close()

    async def material_quantity(self, db, code, amount, codes, units, ledger, *, location=None):
        """原生物料数量换成物料的页面单位（默认单位，给了库位就用库位的结存单位）：单位换算只认 ERPNext 货品自带的换算表。
        返回（数量，单位）；换不过去时数量是 None：调用方不把它算进合计，读流水的那处标“单位没对上”。"""
        from backend.kernel.runtime.public import once_per_read
        from backend.modules.master_data.public import entity_record
        item_id = int(codes[code])
        item = await once_per_read("inventory_material_item", item_id, lambda: entity_record(None, "material", item_id))
        target = (await once_per_read("inventory_material_unit", item.default_unit_id,
                  lambda: entity_record(None, "unit", item.default_unit_id)) if item and item.default_unit_id else None)
        if location is not None:
            from .material_inventory_event_service import material_location_target
            target, _baseline, _cutoff = await material_location_target(db, item, location)
        if target is None:
            raise LedgerError('物料库存计量单位未闭合')
        if units[code].display_name == target.display_name:
            return Decimal(str(amount)), target
        factor = (await ledger.item_uom_factors(code)).get(target.display_name)
        if not factor:
            return None, target
        return Decimal(str(amount)) / factor, target

    async def canonical_lines(self, db, lines, *, exclude_document_ids=(), document=None):
        settings = material_policy().shadow_settings()
        rules = settings.get('cycle_origins', {})
        kind = getattr(self, 'table_item_kind', self.item_kind)
        unique = settings.get('unique_on_hand_items', {}).get(kind, ())
        for line in lines:
            if line.from_location not in rules.get(kind, ()) or not unique:
                continue
            raw = await self.raw_line(db, line, document=document)
            if raw['item']['identity'] not in unique:
                continue
            positions = await self.load(db, [line.item_key.partition('@')[0]], exclude_document_ids=exclude_document_ids)
            target = warehouse(settings, kind, line.to_location)
            locations = {location for location in settings['warehouses'].get(kind, {}) if target and warehouse(settings, kind, location) == target}
            if any(self.balance_at(positions, locations, item_key=key) > 0 for key in {move.item_key for move in positions}):
                raise DocumentKernelError('duplicate_inbound', line.item_key)
        raw = [await self.raw_line(db, line, document=document) for line in lines]
        document_id = next(iter(exclude_document_ids), None)
        source = _SOURCE.get()
        bound = await self.bind_source_rows(db, raw, label=':'.join(source or ('preview',)), document_id=document_id)
        return [replace(line, item_key=row['_move']['item_key']) for line, row in zip(lines, bound)]

    async def frozen_cycle_keys(self, db, document_id):
        return {}

    async def unique_inbound_cycle(self, db, item_key, as_of):
        """企业适配器给：这块在 as_of 及以前恰好一条有效入库时返回那一轮；默认认不出。"""
        return None

    async def bind_source_rows(self, db, rows, *, label, document_id, freeze=False):
        """逐件批号以入库来源区分轮次；出库须用明确引用或唯一的原生在手批。"""
        rules = material_policy().shadow_settings().get('cycle_origins', {})
        result, history, positions = [], {}, {}
        frozen = await self.frozen_cycle_keys(db, document_id)
        settings = material_policy().shadow_settings()
        for raw in rows:
            if raw['kind'] not in rules or 'count' in raw:
                result.append(raw)
                continue
            key = str(raw['_move']['item_key'])
            base = key.partition('@')[0]
            refs = raw['_move'].get('refs') or {}
            if refs.get('return_origin') and refs.get('return_batch'):
                item_code = map_row(raw, settings, 'to')['item_code']
                target_key = batch_label(refs['return_batch'], item_code)
                if refs.get('return_item_code') != item_code or target_key.partition('@')[0] != base:
                    raise DocumentKernelError('inventory_batch_identity_unresolved', key, risk_code='reference_ambiguous')
            elif freeze and base in frozen:
                target_key = base + '@' + str(frozen[base])
            elif freeze and '@' in key:
                target_key = key
            elif freeze and raw['from'] not in rules[raw['kind']]:
                # 出库没写明是哪一轮：这块在单据日及以前恰好一条有效入库才算明确；零条或多条仍认不出，不猜。
                cycle = await self.unique_inbound_cycle(db, base, raw.get('date'))
                if cycle is None:
                    raise DocumentKernelError('inventory_batch_identity_unresolved', key)
                target_key = base + '@' + str(cycle)
            elif raw['from'] in rules[raw['kind']]:
                cycle = frozen.get(base) or move_number(label + ':' + raw['_move'].get('line_key', base))
                target_key = base + '@' + str(cycle)
            else:
                if base not in history:
                    history[base] = await self.native_events(db, [base])
                    positions[base] = await self.load(db, [base])
                    from types import SimpleNamespace
                    for pending in InventoryLedger.pending_rows():
                        values = pending.get('_move') or {}
                        if pending['kind'] != raw['kind'] or str(values.get('item_key') or '').partition('@')[0] != base:
                            continue
                        proof = SimpleNamespace(**{**values, 'quantity': Decimal(str(pending['quantity'])),
                            'move_id': move_number(pending['source_label'] + ':' + values['line_key']),
                            'document_id': pending.get('_document_id')})
                        history[base].append(proof)
                        positions[base].append(proof)
                matched = raw['_move'].get('refs', {}).get('matched_inbound_movement_id')
                explicit = {m.item_key for m in history[base]
                    if m.move_id == matched or m.refs.get('_legacy_movement_id') == matched} if matched else set()
                if '@' in key:
                    explicit.update(m.item_key for m in positions[base] if m.item_key == key)
                owned = {m.item_key for m in history[base] if m.document_id == document_id and document_id is not None}
                if raw.get('_direct_stock') and '@' in key:
                    # 直写指明了批次：只认明确对上的那一批（按引用的入库流水认，或批号本身在手）；对不上就拦，不猜。
                    if not explicit:
                        raise DocumentKernelError('inventory_batch_identity_unresolved', key, risk_code='reference_ambiguous')
                    candidates = explicit
                elif explicit:
                    candidates = explicit
                elif owned:
                    candidates = owned
                else:
                    origin_wh = warehouse(settings, raw['kind'], raw['from'])
                    locations = {loc for loc in settings['warehouses'].get(raw['kind'], {})
                        if origin_wh and warehouse(settings, raw['kind'], loc) == origin_wh} or {raw['from']}
                    candidates = {m.item_key for m in positions[base]
                        if self.balance_at(positions[base], locations, item_key=m.item_key) > 0}
                if not candidates:
                    # 有在手但库位不符仍交原不变量；已无在手不能借历史入库抢先报重复出库。
                    on_hand = {loc for loc in settings['warehouses'].get(raw['kind'], {})
                               if warehouse(settings, raw['kind'], loc)}
                    if raw['to'] not in settings.get('shortage_wait_targets', {}).get(raw['kind'], ()) or any(
                            self.balance_at(positions[base], on_hand, item_key=m.item_key) > 0
                            for m in positions[base]):
                        candidates = {m.item_key for m in history[base] if m.from_location in rules[raw['kind']]}
                if raw['to'] in settings.get('shortage_wait_targets', {}).get(raw['kind'], ()) and warehouse(settings, raw['kind'], raw['from']):
                    on_hand = {loc for loc in settings['warehouses'].get(raw['kind'], {})
                               if warehouse(settings, raw['kind'], loc)}
                    candidates = {candidate for candidate in candidates
                                  if candidate in owned or self.balance_at(positions[base], on_hand, item_key=candidate) > 0}
                if not candidates:
                    from backend.modules.platform.operations.public import LedgerStockShortage
                    exc = LedgerStockShortage('库存暂时不足，等同货品入库后自动重试')
                    exc.detail = {'inventory_keys': sorted(inventory_wait_keys(raw, settings, 'from'))}
                    raise exc
                if len(candidates) != 1:
                    cycle = await self.unique_inbound_cycle(db, base, raw.get('date'))
                    candidate = base + '@' + str(cycle) if cycle is not None else None
                    if candidate not in candidates:
                        raise DocumentKernelError('inventory_batch_identity_unresolved', key,
                            risk_code='reference_ambiguous')
                    candidates = {candidate}
                target_key, = candidates
            result.append({**raw, 'batch_no': target_key,
                '_move': {**raw['_move'], 'item_key': target_key}})
        return result

    async def prepare_source_rows(self, db, ledger, label, rows, lines, *, document_id=None, document=None, originals=()):
        from backend.kernel.runtime.public import document_catalog

        catalog = document_catalog()
        bound = []
        for kind in dict.fromkeys(row['kind'] for row in rows):
            adapter = next(catalog.adapter(line.item_kind) for line in lines
                if getattr(catalog.adapter(line.item_kind), 'table_item_kind', line.item_kind) == kind)
            bound.extend(await adapter.bind_source_rows(db, [row for row in rows if row['kind'] == kind],
                label=label, document_id=document_id))
        rows = bound
        for adapter in {line.item_kind: catalog.adapter(line.item_kind) for line in lines}.values():
            rows = await adapter.allocate(db, rows, ledger, document_id=document_id, document=document)
        rows = await self.prepare_whole_piece_rows(ledger, label, rows, originals=originals)
        rows = await self.prepare_zero_weight_closure_rows(ledger, label, rows)
        settings = ledger.settings
        # 出到客户记原生发货单（T2）：客户按现在的名字（主体合并过的顺着接替方找），和销售发票同一个客户。
        deliveries = ledger.settings.get('delivery_locations', {})
        header = dict(document.header) if document is not None else {}
        for row in rows:
            party = (row.get('_move') or {}).get('party_id')
            if party and row.get('to') == deliveries.get(row['kind']):
                row['customer'] = await _current_party_name(db, party)
                waybills = material_policy().delivery_waybills(header, party)
                if len({carrier for carrier, _number in waybills}) == 1:
                    # 这家客户这一票的运单都记在发货单运单栏；分几个包裹走时几个号用逗号写在同一栏。
                    row['waybill'] = [waybills[0][0], ','.join(sorted({number for _carrier, number in waybills}))]
        # Each return Owner supplies the verified native line to the stock plan.
        input_lines = getattr(document, 'lines', ())
        doc_type = getattr(document, 'doc_type', None)
        origin_rule = settings.get('return_origin_lines', {}).get(doc_type)
        key_field = origin_rule and origin_rule.get('line_key_field')
        first_origin = input_lines[0] if origin_rule is not None and not key_field and input_lines else None
        keyed_origins = {line[key_field]: line for line in input_lines} if key_field else {}
        for row in rows:
            move = row.get('_move') or {}
            selected = first_origin or keyed_origins.get(move.get('line_key'))
            if not selected or not selected.get('return_origin'):
                continue
            if selected.get('return_batch'):
                row['native_batch_no'] = selected['return_batch']
            party = move.get('party_id')
            if not party or 'count' in row or row.get('from') != deliveries.get(row['kind']) or not warehouse(settings, row['kind'], row.get('to')):
                continue
            if map_row(row, settings, 'to')['item_code'] != selected['return_item_code']:
                raise LedgerError('退货库存货品与选定的原销售行不一致')
            origin = selected['return_origin']
            row.update(customer=selected['customer_name'], return_against=origin['name'],
                       return_detail=origin['line'], return_doctype=origin['doctype'],
                       return_rate=selected['return_rate'], return_invoices=selected['return_invoice_lines'])
            if notes := selected.get('return_reference_notes'):
                row['note'] = '；'.join(filter(None, [row.get('note'), *notes]))
        return rows

    async def prepare_whole_piece_rows(self, ledger, label, rows, *, originals=()):
        settings = ledger.settings
        slots = {}
        for index, row in enumerate(rows):
            kind = row['kind']
            if ('count' not in row and kind in settings.get('weight_kinds', ())
                    and kind in settings.get('piece_batch_kinds', ())
                    and (origin := warehouse(settings, kind, row['from']))):
                slots[index] = (batch_number(row, settings, 'from'), origin)
        if not slots:
            return rows
        balances = await ledger.whole_batch_quantity(f'{NAMESPACE}:move:{source_identity(label)}:',
                                                     set(slots.values()), originals=originals)
        measured_kinds = settings.get('measured_piece_kinds', {})
        prepared = []
        for index, row in enumerate(rows):
            prepared.append(row)
            if index not in slots:
                continue
            whole = balances.get(slots[index], Decimal(0))
            loss_location = measured_kinds.get(row['kind'])
            weight = (row.get('_move') or {}).get('weight_g')
            measured = Decimal(str(weight)) if loss_location and weight is not None else Decimal(0)
            if measured > 0 and measured > whole:
                raise LedgerError(f'实称 {measured} 克高于可用结存 {whole} 克，请复称并核实正差后再外发')
            if 0 < measured < whole:
                row['quantity'] = str(measured)
                prepared.append(measured_piece_loss_row(row, loss_location, whole - measured))
            elif whole > 0:
                row['quantity'] = str(whole)
        return prepared

    async def prepare_zero_weight_closure_rows(self, ledger, label, rows):
        """0 克生产报废闭环的空批次安全复用与防冲突校验。

        为什么需要：此前预建的空批次或错单作废留下的空批次若不复用而另建新批，
        同一物品编号会出现多个批次导致档案读口无法唯一认回；复用前必核零结存、
        无有效库存流水且未挂其他轮次。
        """
        from backend.modules.inventory.public.erpnext import zero_weight_closure_source

        settings = ledger.settings
        source = source_identity(label)
        for row in rows:
            if not row.get('_zero_weight_closure'):
                continue
            move = row.get('_move') or {}
            refs = move.get('refs') or {}
            run_name = refs.get('production_run')
            if not run_name:
                raise LedgerError('0 克报废闭环必须绑定生产轮次')
            item_code = map_row(row, settings, 'to')['item_code']
            computed_batch = batch_number(row, settings, 'to')
            base = str(move.get('item_key') or '').partition('@')[0]
            runs = await ledger.erp.list(
                'Production Run',
                fields=['name', 'crystal_batch', 'historical_inbound_source'],
                filters=[['name', '=', run_name], ['docstatus', '<', 2]],
                live=True,
            )
            if len(runs) != 1:
                raise LedgerError(f'生产轮次不存在或已作废：{run_name}')
            run = runs[0]
            existing_batch = run.get('crystal_batch')
            expected_source = zero_weight_closure_source(source, move.get('line_key') or existing_batch or computed_batch)
            existing_source = str(run.get('historical_inbound_source') or '').strip()
            if existing_source and existing_source != expected_source:
                raise LedgerError(f'生产轮次 {run_name} 已由其他来源闭环（{existing_source}），不能重复按 0 克报废闭环')

            async def has_stock_activity(batch_name):
                bundles = await ledger.erp.list(
                    'Serial and Batch Bundle',
                    fields=['name'],
                    filters=[['docstatus', '=', 1], ['is_cancelled', '=', 0],
                             ['Serial and Batch Entry', 'batch_no', '=', batch_name]],
                    live=True,
                )
                return bool(bundles)

            async def linked_other_runs(batch_name):
                return await ledger.erp.list(
                    'Production Run',
                    fields=['name'],
                    filters=[['crystal_batch', '=', batch_name], ['docstatus', '<', 2], ['name', '!=', run_name]],
                    live=True,
                )

            if existing_batch:
                batch_rows = await ledger.erp.list(
                    'Batch', fields=['name', 'item', 'batch_qty'],
                    filters=[['name', '=', existing_batch]], live=True,
                )
                if len(batch_rows) == 1:
                    batch_doc = batch_rows[0]
                    if Decimal(str(batch_doc.get('batch_qty') or 0)) != 0 or await has_stock_activity(existing_batch):
                        raise LedgerError(f'生产轮次 {run_name} 已关联有库存流水的批次 {existing_batch}，不能按 0 克报废闭环')
                    if batch_doc.get('item') == item_code:
                        row['native_batch_no'] = existing_batch
                        continue
            or_filters = [
                ['name', '=', computed_batch],
                ['name', '=', f'{item_code}:{base}'],
                ['name', 'like', f'{item_code}:{base}@%'],
                ['name', '=', base],
                ['name', 'like', f'{base}@%'],
            ]
            candidates = await ledger.erp.list(
                'Batch',
                fields=['name', 'item', 'batch_qty'],
                filters=[['item', '=', item_code]],
                or_filters=or_filters,
                live=True,
            )
            matching = [
                b for b in candidates
                if batch_label(b['name'], b['item']).replace('＠', '@').partition('@')[0] == base
            ]
            exact = next((b for b in matching if b['name'] == computed_batch), None)
            if exact is not None:
                if (Decimal(str(exact.get('batch_qty') or 0)) != 0
                        or await has_stock_activity(exact['name'])
                        or await linked_other_runs(exact['name'])):
                    raise LedgerError(f'批次 {exact["name"]} 已有库存流水或已挂其他轮次，不能按 0 克报废闭环')
                row['native_batch_no'] = exact['name']
                continue
            for candidate in sorted(matching, key=lambda item: item['name']):
                if (Decimal(str(candidate.get('batch_qty') or 0)) == 0
                        and not await has_stock_activity(candidate['name'])
                        and not await linked_other_runs(candidate['name'])):
                    row['native_batch_no'] = candidate['name']
                    break
        return rows

    async def source_rows(self, db, lines, *, when, document):
        from backend.kernel.runtime.public import document_catalog

        catalog = document_catalog()
        return [await catalog.adapter(line.item_kind).raw_line(db, line, when=when, document=document)
                for line in lines]

    async def replace_stock_source(self, db, label, lines, *, when='00:00:00', document=None,
                                   basis='', ledger=None, rows=None, document_id=None, prepare=None,
                                   evidence_sources=(), timeline_note='', direct=False, todo_actions=(), **options):
        """Use the same movement translation for source commands and document posting."""
        own_ledger = ledger is None
        if own_ledger:
            ledger = await self.ledger(db)
        try:
            if rows is None:
                rows = await self.source_rows(db, lines, when=when, document=document)
            if direct or basis:
                rows = [{**row, '_direct_stock': True} for row in rows]
            if basis:
                rows = [{**row, 'note': '；'.join(dict.fromkeys(filter(None, (row.get('note'), basis))))}
                        for row in rows]
            if evidence_sources or timeline_note:
                rows = [{**row, 'evidence_sources': evidence_sources, 'timeline_note': timeline_note} for row in rows]
            async def prepare_and_review(rows):
                from backend.kernel.runtime.public import is_preview_only

                prepared = (await self.prepare_source_rows(db, ledger, label, rows, lines,
                            document_id=document_id, document=document) if prepare is None else await prepare(rows))
                if options.get('preview') is not True and not is_preview_only():
                    # The stock plan rejects a return with no original dispatch.
                    # Record only the actionable issue before that rejection.
                    await self.review_unmatched_returns(db, document_id, prepared, ledger, label)
                return prepared

            async def reviews(rows, wanted, *, preview):
                from backend.modules.inventory.public.erpnext import inventory_review_action, source_prefix

                actions = await self.review_unit_conversions(db, document_id, rows, ledger, wanted, preview=preview)
                deliveries = {}
                for spec in wanted.values():
                    for review, line, code in spec.get('delivery_reviews', ()):
                        entry = deliveries.setdefault(review['identity'], (review, spec['doc']['customer'], set()))
                        entry[2].add((line, code))
                for review, customer, line_keys in deliveries.values():
                    actions.append(await inventory_review_action(db, None, kind='delivery_order_line_review',
                        identity=review['identity'], message=f"{customer}，来源 {label}。{review['message']}", points=review['points'],
                        proof={'source': source_prefix(label), 'customer': customer, 'po': '', 'lines': sorted(line_keys)}))
                return [*{action['keys'][0]: action for action in actions}.values(), *todo_actions]

            if document is not None and (correction := document.header.get('stock_correction')):
                options['stock_correction'] = correction
            return await ledger.replace_source(label, rows, prepare=prepare_and_review, review_actions=reviews, **options)
        finally:
            if own_ledger:
                await ledger.close()

    @staticmethod
    async def archived_stock_source(erp, doctype, doc):
        """Resolve the original parent of one migrated stock voucher from its own migration keys."""
        key = str(doc.get('bizhub_source_key') or '').split(':')
        if len(key) < 3 or key[0] != 'opening' or not key[2].isdecimal():
            return None

        async def original(table, identity, *, attached):
            name = f'legacy-{table}-{identity}.json'
            filters = [['is_private', '=', 1], ['file_name', '=', name]]
            if attached:
                filters += [['attached_to_doctype', '=', doctype], ['attached_to_name', '=', doc['name']]]
            files = await erp.list('File', fields=['file_url'], filters=filters)
            if len(files) != 1:
                return None
            data = json.loads(await erp.read_private_file(files[0]['file_url']) or '{}')
            ref = f'{table}:{identity}'
            facts = [f['original'] for f in data.get('sources') or ()
                     if f.get('key') == ref and str((f.get('original') or {}).get('id')) == str(identity)]
            return facts[0] if data.get('key') == 'opening:' + ref and len(facts) == 1 else None

        if key[1] == 'business_documents_cutover':
            head = await original('business_documents', key[2], attached=False)
        elif key[1] == 'stock_moves':
            move = await original('stock_moves', key[2], attached=True)
            if not move or move.get('is_cancelled') or not move.get('document_id'):
                return None
            head = await original('business_documents', move['document_id'], attached=False)
        else:
            return None
        if head and head.get('docstatus') == 1 and all(head.get(k) for k in ('doc_type', 'source_kind', 'source_ref')):
            return ':'.join(str(head[k]) for k in ('doc_type', 'source_kind', 'source_ref'))
        return None

    async def material_voucher_matches(self, db, ledger, move, voucher):
        from .material_inventory_event_service import material_move_masters, convert_material_quantity

        item, unit = await material_move_masters(db, move.item_key, move.refs.get('unit_id'))
        codes, units = await self.item_codes(db, [move.item_key], ledger)
        native, = voucher['items']
        code = native.get('item_code')
        if not item or not unit or codes.get(code) != str(move.item_key) or units[code].display_name != native.get('stock_uom'):
            return False
        qty = await convert_material_quantity(db, item.id, move.quantity, source_unit=unit, target_unit=units[code], voucher_code=code)
        settings = await ledger.read_warehouse_settings()
        origin = warehouse(settings, 'material', move.from_location) or None
        target = warehouse(settings, 'material', move.to_location) or None
        purpose = 'Material Transfer' if origin and target else 'Material Issue' if origin else 'Material Receipt'
        return (voucher.get('stock_entry_type') == entry_type(settings, 'material', purpose, move.from_location, move.to_location)
                and Decimal(str(native['transfer_qty'])) == qty
                and (native.get('s_warehouse') or None) == origin and (native.get('t_warehouse') or None) == target)

    @staticmethod
    def distinct_message_rows(message, left, right):
        from hashlib import sha256

        if not message or not message.content:
            return False
        text = message.content
        digest = sha256(text.encode()).hexdigest()[:24]
        row_key = rf'material_inventory_event:[0-9a-f]{{32}}:row:{digest}:([1-9][0-9]*)'
        a, b = re.fullmatch(row_key, left), re.fullmatch(row_key, right)
        return bool(a and b and a[1] != b[1] and max(int(a[1]), int(b[1])) <= len(text.splitlines()))

    async def migrated_source_replay(self, db, ledger, preview):
        """A message can own several registrations. A parent-only match cannot authorize another movement."""
        from backend.modules.platform.source_ingress.public import message_store

        cmd = preview.command
        parent = cmd.source.ref.partition(':')[0]
        if cmd.source.kind not in {'msg', 'review', 'return_case'} or not parent.isdecimal():
            return None
        identity = ({'source_kind': 'wechat', 'source_id': parent} if cmd.source.kind == 'msg'
                    else {'table': 'sales_return_cases' if cmd.source.kind == 'return_case' else 'wechat_parse_reviews',
                          'legacy_id': parent})
        targets = {(ref['doctype'], ref['name']) for ref in await ledger.erp.lookup_legacy_reference(**identity)}
        stock_types = {'Stock Entry', 'Stock Reconciliation', 'Delivery Note', 'Purchase Receipt', 'Sales Invoice'}
        material_message = cmd.source.kind == 'msg' and cmd.doc_type == 'material_inventory_event'
        legacy_key = cmd.payload.get('legacy_record_key') if material_message else None
        accepted_refs = {cmd.source.ref}
        if legacy_key:
            accepted_refs.add(f'{parent}:{legacy_key}')
        historical_head = False
        if cmd.source.kind == 'msg':
            if cmd.doc_type == 'material_inventory_event':
                rows = await ledger.erp.list('Stock Entry', fields=['name'], filters=[
                    ['bizhub_source', 'like', f'{cmd.doc_type}:msg:{parent}:%']])
                rows += await ledger.erp.list('Stock Entry', fields=['name'], filters=[
                    ['bizhub_source', '=', f'{cmd.doc_type}:msg:{parent}']])
                targets.update(('Stock Entry', row['name']) for row in rows)
            message = await message_store.get_message(int(parent), with_links=True)
            targets.update(message.links if message else ())
            for kind in stock_types - {'Stock Reconciliation'}:
                rows = await ledger.erp.list(kind, fields=['name'], filters=[['bizhub_source_message', '=', parent]])
                targets.update((kind, row['name']) for row in rows)
        if cmd.source.kind == 'return_case':
            case_key = f'opening:sales_return_cases:{parent}'
            files = await ledger.erp.list('File', fields=['file_url'], filters=[
                ['is_private', '=', 1], ['bizhub_source_key', '=', case_key]])
            for file in files:
                case = json.loads(await ledger.erp.read_private_file(file['file_url']) or '{}')
                if case.get('key') != case_key or not any(
                    f.get('key') == case_key.removeprefix('opening:')
                    and str((f.get('original') or {}).get('id')) == parent for f in case.get('sources') or ()
                ):
                    raise DocumentKernelError('migrated_document_unresolved', '案件原件身份不符，请核实。',
                                              risk_code='formal_relation_ambiguous')
                for item in (case.get('archive_metadata') or {}).get('items') or ():
                    table, _, ident = str(item.get('source') or '').partition(':')
                    if table != 'sales_return_case_items' or not ident.isdecimal():
                        raise DocumentKernelError('migrated_document_unresolved', '案件原行编号不明确，请核实。',
                                                  risk_code='formal_relation_ambiguous')
                    refs = await ledger.erp.lookup_legacy_reference(table=table, legacy_id=ident)
                    targets.update((row['doctype'], row['name']) for row in refs)
        matches = []
        labels = {f'{cmd.doc_type}:{cmd.source.kind}:{ref}' for ref in accepted_refs}
        prefix = f'{cmd.doc_type}:{cmd.source.kind}:{parent}:'
        conflict = DocumentKernelError('migrated_document_unresolved', '库存来源不能逐笔核实，请核对原单。',
                                       risk_code='formal_relation_ambiguous')
        for kind, name in sorted(targets):
            if kind not in stock_types:
                continue
            doc = await ledger.erp.get(kind, name)
            if cmd.doc_type == 'sales_return_inbound' and kind in {'Delivery Note', 'Sales Invoice'} and not doc.get('is_return'):
                origins = [ref for line in preview.document.lines
                           for ref in (line.get('return_origin'), *(line.get('return_invoice_lines') or ())) if ref]
                if not any(ref['doctype'] == kind and ref['name'] == name for ref in origins):
                    raise conflict
                continue
            if kind == 'Sales Invoice' and not doc.get('update_stock'):
                continue
            source = ledger.stock_source_label(doc)
            archived = await self.archived_stock_source(ledger.erp, kind, doc)
            if archived and source and source != archived and not source.startswith('opening:'):
                raise conflict
            source = archived or source or ''
            if source not in labels:
                if (material_message and source.startswith(prefix)
                        and kind == 'Stock Entry' and doc.get('docstatus') == 1 and doc.get('company') == ledger.config.company
                        and len(preview.planned_moves) == 1):
                    if self.distinct_message_rows(message, cmd.source.ref.partition(':')[2], source[len(prefix):]):
                        continue
                raise conflict
            if (cmd.doc_type != 'material_inventory_event' or kind != 'Stock Entry' or doc.get('docstatus') != 1
                    or doc.get('company') != ledger.config.company or len(preview.planned_moves) != 1
                    or len(doc.get('items') or ()) != 1 or str(doc.get('posting_date')) != str(preview.document.business_date)):
                raise conflict
            move, = preview.planned_moves
            if not await self.material_voucher_matches(db, ledger, move, doc):
                raise conflict
            matches.append((kind, doc))
        if len(matches) > 1 or (historical_head and not matches):
            raise conflict
        if material_message and not matches:
            # Cancelled migrated movements may survive only in private originals.
            if not message:
                raise conflict
            originals = await ledger.erp.list('File', fields=['name'], filters=[
                ['is_private', '=', 1], ['file_name', '=', f'legacy-wechat_messages-{parent}.json']])
            if originals:
                raise conflict
        return matches or None

    async def apply_stock_command(self, db, preview, *, basis='', submitted_at=None, posting_time=None,
                                  dry_run=None, master_updates=(), before_apply=None, match_only=False, todo_actions=(),
                                  verify_native_source=False, validate_plan=None):
        """Post an already validated Owner plan without persisting a document version."""
        command = preview.command
        label = f'{command.doc_type}:{command.source.kind}:{command.source.ref}'
        # 人工答复确认的一单，先在 ERPNext 上核同来源的历史库存单（同来源已有单、撤销或草稿单、搬迁凭证），
        # 核过没有就是首次入账照记。为什么：老库 12-05 停用后历史来源只在 ERPNext 上，原来“没开核对就一律拦”
        # 把答复后的首次入账（小晶体入库、冯建发货，12-07）都当成历史更正拦下；防线是核对本身，不是一律拦。
        if command.confirmed_correction and preview.decision in {'new', 'amend'} and not match_only:
            verify_native_source = True
        if preview.decision == 'supplement':
            return {'created': 0, 'cancelled': 0, 'unchanged': 1, 'requests': 0}
        if preview.decision == 'same_source':
            from backend.kernel.runtime.public import document_catalog

            recognize = getattr(document_catalog().spec(command.doc_type).owner, "posted_native_documents", None)
            if recognize and (posted := await recognize(db, preview.document, command.source)):
                if master_updates or before_apply or todo_actions:
                    raise LedgerError("历史凭证重送含有额外写入，请重新核对。")
                return stock_replay_result(posted)
            ledger = await self.ledger(db)
            try:
                active = await ledger.source_documents(label)
                return stock_replay_result(active)
            finally:
                await ledger.close()
        lines = preview.planned_moves
        if not lines and (preview.decision == 'new' or match_only):
            return None if match_only else {'created': 0, 'cancelled': 0, 'unchanged': 0, 'requests': 0}
        head = None
        ledger = await self.ledger(db)
        try:
            active = await ledger.source_documents(label)
            if verify_native_source and not match_only:
                if active:
                    matched = await self.apply_stock_command(db, preview, posting_time=posting_time, submitted_at=submitted_at,
                                                             basis=basis, dry_run=True, match_only=True)
                    if matched:
                        return stock_replay_result(matched)
                    raise DocumentKernelError("native_stock_source_conflict", "同来源库存单内容不同，请经原单更正。",
                                              risk_code="formal_relation_ambiguous")
                from backend.modules.inventory.public.erpnext import source_prefix
                prior = await ledger.current(source_prefix(label))
                if prior:
                    from backend.kernel.runtime.public import document_catalog
                    catalog = document_catalog()
                    all_zero_closures = bool(lines) and all(
                        is_zero_weight_scrap_closure(
                            ledger.settings,
                            getattr(catalog.adapter(line.item_kind), 'table_item_kind', line.item_kind),
                            line,
                        )
                        for line in lines
                    )
                    # 仅对“全部为明确 0 克生产报废闭环且历史单均已作废（docstatus=2，无草稿）”放行，
                    # 例如此前误按缺省重量入账并已作废错单后的同来源复办；普通库存单及草稿单防线不变。
                    if not (all_zero_closures and all(row.get('docstatus') == 2 for _, row in prior)):
                        raise DocumentKernelError("native_stock_source_conflict", "同来源有已撤销或草稿库存单，请核实原单。",
                                                  risk_code="formal_relation_ambiguous")
            if verify_native_source and not active:
                migrated = await self.migrated_source_replay(db, ledger, preview)
                if migrated:
                    return migrated if match_only else stock_replay_result(migrated)
            if match_only and not active:
                return None
            when = posting_time or _business_clock(head.submitted_at if head else submitted_at)
            if posting_time is None and active and not head:
                when = min((str(doc['posting_time']) for _, doc in active if doc.get('posting_time')), default=when)
            evidence = tuple(dict.fromkeys(f'msg:{int(value)}' for value in (
                command.payload.get('source_image_id'), command.payload.get('context_message_id'),
            ) if str(value or '').isdigit() and str(value) != command.source.ref))
            replay_rows = None
            if match_only and command.doc_type == 'material_inventory_event' and len(active) == 1 and len(lines) == 1:
                kind, voucher = active[0]
                details = voucher.get('items') or []
                if kind == 'Stock Entry' and len(details) == 1:
                    codes, units = await self.item_codes(db, [lines[0].item_key], ledger)
                    code = details[0]['item_code']
                    if codes.get(code) == str(lines[0].item_key) and units[code].display_name == details[0]['stock_uom']:
                        if code.startswith('BH-LEGACY-'):
                            return active if (str(voucher['posting_date']) == str(preview.document.business_date)
                                and await self.material_voucher_matches(db, ledger, lines[0], voucher)) else None
                        replay_rows = [await self.raw_line(db, lines[0], when=when, document=preview.document,
                                                           material_target_unit=units[code])]
            if not match_only and not active and command.doc_type == 'material_inventory_event':
                stock_settings = await ledger.read_warehouse_settings()
                for move in lines:
                    from .material_inventory_event_service import material_move_masters
                    master, _unit = await material_move_masters(db, move.item_key, move.refs.get('unit_id'))
                    codes, _units = await self.item_codes(db, [move.item_key], ledger)
                    legacy = {code for code in codes if code.startswith('BH-LEGACY-')}
                    names = await ledger.erp.list('Item', fields=['name', 'item_name'], filters=[
                        ['name', 'like', 'BH-LEGACY-%'], ['is_stock_item', '=', 1],
                        ['item_name', 'like', master.canonical_name + '%']])
                    legacy.update(r['name'] for r in names if re.split(r'[（(]', r['item_name'], 1)[0].strip() == master.canonical_name)
                    if legacy:
                        places = {warehouse(stock_settings, 'material', loc) for loc in (move.from_location, move.to_location)}
                        instant = posting_instant({'posting_date': move.move_date, 'posting_time': when})
                        for as_of in (None, instant):
                            balances = await ledger.balances(codes=sorted(legacy), as_of=as_of)
                            if any(r['warehouse'] in places and r['quantity'] > 0 for r in balances):
                                raise DocumentKernelError('material_legacy_stock_present', '该仓仍有旧货号余额，请人工核对。',
                                                          risk_code='master_data_ambiguous')
            with self.intake_context(command):
                result = await self.replace_stock_source(db, label, lines, ledger=ledger, when=when, rows=replay_rows,
                    document=preview.document, basis=basis, document_id=head.id if head else None, direct=True,
                    evidence_sources=evidence, timeline_note=command.reason if active else '', preview=dry_run,
                    master_updates=master_updates, before_apply=before_apply, match_only=match_only, todo_actions=todo_actions,
                    validate_plan=validate_plan)
            if match_only:
                return active if result is True else None
            if not dry_run and pending_plans() is None:
                result['documents'] = [doc['name'] for _, doc in await ledger.source_documents(label)]
            return result
        finally:
            await ledger.close()

    async def replace_document(self, db, document_id, version, lines, *, document=None):
        _ = (db, version, lines, document)
        raise DocumentKernelError('legacy_document_store_retired', str(document_id))

    async def _replace_document_source(self, db, document_id, head, lines, *, document=None):
        _ = (db, head, lines, document)
        raise DocumentKernelError('legacy_document_store_retired', str(document_id))

    @staticmethod
    async def wake_incoming(db, rows, settings):
        from backend.modules.platform.agent_runtime.public import wake_inventory_waits
        keys = {key for row in rows if not row.get('_zero_weight_closure') and warehouse(settings, row['kind'], row['to'])
                for key in inventory_wait_keys(row, settings, 'to')}
        if keys:
            await wake_inventory_waits(db, inventory_keys=keys)

    async def finish_plan(self, db, lines, *, document=None, wake=True):
        """整组原生请求之后才刷新派生缓存、唤醒等待；共用原回调与等待身份。"""
        from backend.kernel.runtime.public import document_catalog, is_preview_only
        if is_preview_only():
            return
        catalog = document_catalog()
        for kind in {line.item_kind for line in lines}:
            await catalog.adapter(kind).refresh_derived(db, {line.item_key for line in lines if line.item_kind == kind})
        if wake:
            rows = [await catalog.adapter(line.item_kind).raw_line(db, line, document=document) for line in lines]
            ledger = await self.ledger(db)
            try:
                await self.wake_incoming(db, rows, ledger.settings)
            finally:
                await ledger.close()

    async def post_counts(self, db, *, source_model, source_ids, rows, scope=None, preserve_sources=(),
                          count_time=None, basis=None, before_opening_review=None):
        from types import SimpleNamespace
        ledger = await self.ledger(db)
        result = {'cancelled': 0, 'inserted': 0, 'unchanged': 0}
        try:
            opening = await ledger.latest_opening_at() if before_opening_review else None
            if scope is not None:
                # 删除盘点时从原生有效凭证找要撤的来源；冻结旧流水不再充当来源索引。
                kind = getattr(self, 'table_item_kind', self.item_kind)
                codes = set(await ledger.inventory_items(kind))
                keep = {source_identity(f'{source_model}:{source_id}') for source_id in source_ids} | set(preserve_sources)
                prefixes = set()
                for dt, row in await ledger.current(NAMESPACE + ':move:'):
                    if dt != 'Stock Reconciliation' or row['docstatus'] != 1:
                        continue
                    source = row['bizhub_source_key'].split(':')[3]
                    if source in keep:
                        continue
                    doc = await ledger.erp.get(dt, row['name'])
                    if str(scope[0]) <= str(doc['posting_date']) <= str(scope[1]) and any(item['item_code'] in codes for item in doc['items']):
                        prefixes.add(f'{NAMESPACE}:move:{source}:')
                for prefix in sorted(prefixes):
                    report = await ledger.replace_plan(prefix, {}, [])
                    result['cancelled'] += report['cancelled']
            for source_id in sorted(set(source_ids)):
                raw = []
                for row in rows:
                    if row.source_id != source_id:
                        continue
                    line = SimpleNamespace(item_key=row.spec, from_location=row.from_location, to_location=row.to_location,
                        quantity=Decimal(row.quantity), weight_g=None, move_date=row.move_date, qty_after=row.qty_after,
                        refs={}, item_kind=self.item_kind, line_key=row.source_line_key, party_id=None)
                    record = await self.raw_line(db, line)
                    record['_count_source'] = [source_model, source_id, row.source_line_key]
                    if count_time:
                        record['count_time'] = count_time
                    if basis:
                        record['note'] = basis
                    raw.append(record)
                label = f'{source_model}:{source_id}'
                if opening and any(date.fromisoformat(row['date']) < opening.date() for row in raw):
                    report = await ledger.review_stocktake(label, raw, before_opening_review)
                else:
                    report = await ledger.replace_source(label, raw)
                if report.get('stocktake_required'):
                    result['stocktake_required'] = True
                for target, key in (('cancelled', 'cancelled'), ('inserted', 'created'), ('unchanged', 'unchanged')):
                    result[target] += report[key]
            return result
        finally:
            await ledger.close()

    async def post_opening(self, db, *, day, opening_location, lines, preview=True):
        from types import SimpleNamespace
        if len({(line.item_key, line.location) for line in lines}) != len(lines):
            raise ValueError('opening_line_duplicated')
        ledger = await self.ledger(db)
        try:
            raw = []
            for row in lines:
                line = SimpleNamespace(item_key=row.item_key, from_location=opening_location, to_location=row.location,
                    quantity=Decimal(row.quantity), weight_g=row.weight_g, move_date=day, refs={},
                    item_kind=self.item_kind, line_key='', party_id=row.party_id)
                record = await self.raw_line(db, line)
                raw.append({**record, 'location': row.location})
            report = await ledger.replace_opening(getattr(self, 'table_item_kind', self.item_kind), day, raw, preview=preview)
            return {'cancelled': report['cancelled'], 'inserted': report['created'], 'unchanged': report['unchanged']}
        finally:
            await ledger.close()

    def current_position_moves(self, moves, *, as_of=None):
        """只有当前持有包才归并结存；load 保留带日期移动供逐日重放。"""
        rules = getattr(self, 'allocation_rules', None)
        if rules is None:
            return moves
        from backend.modules.inventory.public import latest_counts, move_sort_key, resolve, roll
        logical = self.ledger_rows(moves)
        quantities = resolve(rules, roll(rules, sorted(
            [move for move in logical if move.qty_after is None], key=lambda move: move_sort_key(rules, move)),
            as_of=as_of or date.max, anchor=latest_counts(rules, logical, as_of=as_of or date.max)))
        return [PostedMove(move_id=move_number(['position', self.item_kind, key, loc]),
            item_kind=self.item_kind, item_key=key, from_location='erpnext_opening', to_location=loc,
            quantity=Decimal(amount), weight_g=None, move_date=as_of or date.today())
            for (key, loc), amount in quantities.items() if loc in rules.stock_locations and amount]

    async def stock_balances(self, db, ledger, item_keys, *, snapshot=None):
        """现场核对统一取数：切后取原生结存，未切取同一拼接移动的结存。"""
        snapshot = snapshot if snapshot is not None else await ledger.history_snapshot()
        if snapshot['cutover_at'] is not None:
            codes, _units = await self.item_codes(db, item_keys, ledger)
            return await ledger.balances(codes=tuple(codes)) if codes else []
        totals = defaultdict(Decimal)
        moves = self.current_position_moves(await self.load(db, item_keys, include_source=True, history_snapshot=snapshot))
        kind = getattr(self, 'table_item_kind', self.item_kind)
        slots = {(move.item_key, loc) for move in moves for loc in (move.from_location, move.to_location)
                 if warehouse(ledger.settings, kind, loc)}
        for key, loc in slots:
            amount = self.balance_at(moves, loc, item_key=key)
            if not amount:
                continue
            exemplar = next(move for move in moves if move.item_key == key and loc in (move.from_location, move.to_location))
            weight = abs(self.balance_at(moves, loc, item_key=key, field='weight_g')) if exemplar.weight_g is not None else None
            row = await self.raw_line(db, replace(exemplar, from_location='erpnext_opening', to_location=loc,
                quantity=abs(amount), weight_g=weight, qty_after=None))
            slot = map_row(row, ledger.settings, 'to')['item_code'], batch_number(row, ledger.settings, 'to'), warehouse(ledger.settings, kind, loc)
            totals[slot] += (1 if amount > 0 else -1) * Decimal(str(row.get('count', row['quantity'])))
        return [dict(item_code=code, batch_no=batch, warehouse=wh, quantity=amount)
                for (code, batch, wh), amount in totals.items()]

    async def assert_available(self, db, lines, *, exclude_document_ids=(), document=None):
        from backend.modules.platform.operations.public import LedgerStockShortage
        ledger = await self.ledger(db)
        try:
            settings = ledger.settings
            native_opening_kinds = settings.get('native_opening_kinds', ())
            raw = [await self.raw_line(db, line, document=document) for line in lines]
            # On these vouchers ERPNext checks the opening first, then stock at the actual posting time.
            raw = [row for row in raw if 'count' in row or row['kind'] not in native_opening_kinds]
            if not raw:
                return
            document_id = next(iter(exclude_document_ids), None)
            baseline = []
            if any(row['kind'] in settings.get('cycle_origins', {}) and warehouse(settings, row['kind'], row['from']) for row in raw):
                raw = await self.bind_source_rows(db, raw, label=':'.join(_SOURCE.get() or ('preview',)),
                    document_id=document_id)
            rules = getattr(self, 'allocation_rules', None)
            if rules is not None and any(self._is_allocation_demand(row, rules, document) for row in raw):
                raw = await self.allocate(db, raw, ledger, document_id=document_id, document=document)
                settings = ledger.settings
            effects, whole = {}, set()
            for row, multiplier in [(row, 1) for row in raw] + [(row, -1) for row in baseline]:
                entire = ('count' not in row and warehouse(settings, row['kind'], row['from'])
                          and row['kind'] in settings.get('piece_batch_kinds', ()) and row['kind'] in settings.get('weight_kinds', ()))
                for side, sign in (('from', -1), ('to', 1)):
                    loc = row[side]
                    wh = warehouse(settings, row['kind'], loc)
                    if wh:
                        mapped = map_row(row, settings, side)
                        slot = mapped['item_code'], batch_number(row, settings, side), wh
                        if entire:
                            # 整件出库（称重和损耗合计仍是结存克数）只要求这件此刻在出货处有余额。
                            if side == 'from':
                                whole.add(slot)
                            continue
                        effects[slot] = effects.get(slot, Decimal(0)) + multiplier * sign * Decimal(row.get('count', row['quantity']))
            for slot in whole:
                effects[slot] = effects.get(slot, Decimal(0)) - Decimal('1e-9')   # 只要求这件此刻有余额
            if not any(value < 0 for value in effects.values()):
                return
            stocks = {(row['item_code'], row.get('batch_no') or '', row['warehouse']): row['quantity']
                      for row in await self.stock_balances(db, ledger, {row['_move']['item_key'] for row in raw})}
            stocks = await ledger.with_pending_effects(stocks)
            excluded_moves = [move for target in exclude_document_ids for move in await self.document_moves(db, int(target))]
            excluded_moves.extend(await self.context_moves(db, exclude_document_ids,
                item_keys={row['_move']['item_key'] for row in raw}))
            for move in excluded_moves:
                row = await self.raw_line(db, move)
                mapped = map_row(row, ledger.settings)
                for side, sign in (('from', 1), ('to', -1)):
                    loc = row[side]
                    wh = warehouse(ledger.settings, row['kind'], loc)
                    if wh:
                        slot = mapped['item_code'], batch_number(row, ledger.settings, side), wh
                        stocks[slot] = stocks.get(slot, Decimal(0)) + sign * Decimal(row['quantity'])
            short = [slot for slot, effect in effects.items() if stocks.get(slot, Decimal(0)) + effect < 0]
            if short:
                # 够不够和 ERPNext 自己拦负库存同一口径：整站允许负库存，或货品自己允许的（切换前的老货品还没关的），ERPNext 照记，这里也不拦。
                if int((await ledger.erp.get('Stock Settings', 'Stock Settings')).get('allow_negative_stock') or 0):
                    return
                allowed = {row['name'] for row in await ledger.erp.list('Item', fields=['name'], filters=[
                    ['name', 'in', sorted({slot[0] for slot in short})], ['allow_negative_stock', '=', 1]])}
                short = [slot for slot in short if slot[0] not in allowed]
            if short:
                # 缺在哪个仓、差多少、同货品别的仓还有多少，随缺货一起带出去：等待到点转值班台时写进原因，
                # 值班台和所有者一眼看出是选错仓还是真缺货（12-17 选了空的未镀膜仓、成品次品仓有货，#4572）。
                names = {mapped['item_code']: mapped['item_name'] for row in raw
                         if warehouse(ledger.settings, row['kind'], row['from'])
                         for mapped in [map_row(row, ledger.settings, 'from')]}
                short_codes = {slot[0] for slot in short}

                def amount(value):
                    return format(Decimal(str(value)).normalize(), 'f')

                def stock_line(slot, **extra):
                    return {'item_code': slot[0], 'item_name': names.get(slot[0], slot[0]), 'batch_no': slot[1],
                            'warehouse': slot[2], 'on_hand': amount(stocks.get(slot, 0)), **extra}

                exc = LedgerStockShortage('库存暂时不足，等同货品入库后自动重试')
                exc.detail = {'inventory_keys': sorted({key for row in raw
                    for key in inventory_wait_keys(row, ledger.settings, 'from')}),
                    'short': [stock_line(slot, needed='整件' if slot in whole else amount(-effects[slot])) for slot in short],
                    'elsewhere': [stock_line(slot) for slot, on_hand in sorted(stocks.items())
                                  if slot[0] in short_codes and slot not in short and on_hand > 0]}
                raise exc
        finally:
            await ledger.close()

    async def rule_moves(self, db, moves, *, document=None, document_id=None):
        return moves

    def _is_allocation_demand(self, row, rules, document):
        return row['from'] in rules.removal_order and row['to'] == 'customer' and (
            row['_move']['line_key'] == rules.demand_line_key
            or getattr(document, 'doc_type', None) == getattr(self, 'allocation_demand_document_type', '')
        )

    async def allocate(self, db, rows, ledger, *, document_id, document=None):
        from copy import deepcopy
        from backend.modules.inventory.public import resolve, roll, latest_counts, move_sort_key, LedgerMove
        rules = getattr(self, 'allocation_rules', None)
        if rules is None:
            return rows
        own = [row for row in rows if row['kind'] == self.table_item_kind]
        if not own:
            return rows
        await ledger.read_warehouse_settings()
        keys = {row['_move']['item_key'] for row in own}
        groups = keys | {rules.group(key, location) for key in keys for location in rules.stock_locations}
        codes = {}
        for key in groups:
            item = await material_policy().inventory_item(db, self.table_item_kind, key, read_only=True)
            if item is not None:
                codes[map_row({'kind': self.table_item_kind, 'item': item}, ledger.settings)['item_code']] = key
        snapshot = await ledger.history_snapshot()
        stocks = await self.stock_balances(db, ledger, groups, snapshot=snapshot)
        balances = {(key, location): sum(int(stock['quantity']) for stock in stocks
                    if codes.get(stock['item_code']) == key
                    and stock['warehouse'] == warehouse(ledger.settings, self.table_item_kind, location))
                    for key in groups for location in rules.stock_locations}
        history = await self.history_moves(db, groups, snapshot=snapshot)
        if document_id is None:
            owned = [move for move in history if self.source_excluded(move)]
        else:
            owned = await self.document_moves(db, document_id)
            history = [move for move in history if move.document_id != document_id]
        for move in owned:
            for location, sign in ((move.from_location, 1), (move.to_location, -1)):
                if location in rules.stock_locations:
                    slot = rules.group(move.item_key, location), location
                    balances[slot] = balances.get(slot, 0) + sign * int(move.quantity)
        effects = {}
        if document_id is not None:
            # 本地历史单据按原配对和盘点抵扣。原生直写的回收量已按原生外发凭证核验，
            # 直接用该数量进入下面同一套分仓和冲抵规则。
            logical = self.ledger_rows([move for move in history if move.qty_after is None])
            pending = [LedgerMove(move_date=date.fromisoformat(row['date']), spec=row['_move']['item_key'],
                from_location=row['from'], to_location=row['to'], quantity=int(Decimal(row['quantity'])),
                source_model='business_document', source_id=document_id, source_line_key=row['_move']['line_key']) for row in own]
            paired = await self.rule_moves(db, logical + pending, document=document, document_id=document_id)
            counts = self.ledger_rows([move for move in history if move.qty_after is not None])
            day = max(move.move_date for move in pending)
            roll(rules, sorted(paired, key=lambda move: move_sort_key(rules, move)), as_of=day,
                 anchor=latest_counts(rules, counts, as_of=day), effects=effects)
        result = [row for row in rows if row not in own]
        for supplied in own:
            row = deepcopy(supplied)
            key, origin = row['_move']['item_key'], row['from']
            amount = effects.get(('business_document', document_id, row['_move']['line_key']), int(Decimal(row['quantity'])))
            row['quantity'] = str(amount)
            row['_move']['quantity'] = str(amount)
            if not amount:
                continue
            trace = []
            if self._is_allocation_demand(row, rules, document):
                line_key = row['_move']['line_key']
                legacy_demand = line_key == rules.demand_line_key
                group = rules.group(key, origin)
                resolved = resolve(rules, {**balances, (group, 'sale:' + origin): amount}, trace)
                drawn = [(location, -change) for g, location, step, change in trace if g == group and step == 'draw:' + origin]
                short = amount - sum(value for _loc, value in drawn)
                if short and legacy_demand:
                    drawn.append((origin, short))
                elif short:
                    # 回到原仓的缺口与原仓已分到的数量共用同一个行键。
                    by_location = dict(drawn)
                    by_location[origin] = by_location.get(origin, 0) + short
                    drawn = list(by_location.items())
                for location, value in drawn:
                    record = deepcopy(row)
                    record.update({'from': location, 'quantity': str(value)})
                    record['_move'].update({'from_location': location, 'quantity': str(value)})
                    if legacy_demand or location != origin:
                        record['from_item'] = await material_policy().inventory_item(db, row['kind'], rules.group(key, location))
                        record['_move']['line_key'] = line_key + ':' + location
                    result.append(record)
                balances = resolved
                if short:
                    balances[group, origin] = balances.get((group, origin), 0) - short
                continue
            for location, sign in ((origin, -1), (row['to'], 1)):
                if location in rules.stock_locations:
                    slot = rules.group(key, location), location
                    balances[slot] = balances.get(slot, 0) + sign * amount
            planning = dict(balances)
            if row['to'] in rules.stock_locations:
                slot = rules.group(key, row['to']), row['to']
                planning[slot] -= amount
            resolve(rules, planning, trace)
            for group, location, step, change in trace:
                if step != 'cover:' + origin or change >= 0 or location == row['to']:
                    continue
                target = step.partition(':')[2]
                record = deepcopy(row)
                record.update({'from': location, 'to': target, 'quantity': str(-change)})
                record['_move'].update({'from_location': location, 'to_location': target,
                    'quantity': str(-change), 'line_key': row['_move']['line_key'] + ':cover:' + location})
                for side in ('from', 'to'):
                    record[side + '_item'] = await material_policy().inventory_item(db, row['kind'], rules.group(key, record[side]))
                result.append(record)
                balances[group, location] = balances.get((group, location), 0) + change
                balances[group, target] = balances.get((group, target), 0) - change
            # 漏记的上盘沿原工序链倒冲；上游也不足时照实留下负数，交货品负库存配置。
            for upstream, downstream in reversed(tuple(zip(rules.process_chain, rules.process_chain[1:]))):
                group = rules.group(key, downstream)
                shortage = -balances.get((group, downstream), 0)
                if shortage <= 0:
                    continue
                record = deepcopy(row)
                record.update({'from': upstream, 'to': downstream, 'quantity': str(shortage)})
                record['_move'].update({'from_location': upstream, 'to_location': downstream, 'quantity': str(shortage),
                    'line_key': row['_move']['line_key'] + ':backflush:' + upstream})
                for side in ('from', 'to'):
                    record[side + '_item'] = await material_policy().inventory_item(db, row['kind'], rules.group(key, record[side]))
                result.append(record)
                balances[group, downstream] = 0
                balances[group, upstream] = balances.get((group, upstream), 0) - shortage
            result.append(row)
        return result

    async def document_moves(self, db, document_id, *, include_cancelled=False):
        """旧 SQLite 单据头表已封存停用，返回空列表。"""
        _ = (db, document_id, include_cancelled)
        return []

    async def source_moves(self, db, label, *, document_id=None, include_cancelled=False):
        ledger = await self.ledger(db)
        try:
            rows = await ledger.current(f'{NAMESPACE}:move:{source_identity(label)}:')
            if rows:
                await ledger.read_warehouse_settings()
            skipped_warehouses = 0
            output = []
            fallback = earlier = None
            body = {}
            patches = {}
            current_refs = {}
            message_id = None
            unit_weights = {}   # 原生货品 → 按件记时的单件预估克重（按克记的为 None），本次读回里每个货品只问一次
            return_origins = None
            for dt, row in rows:
                if row['docstatus'] != 1 and not (include_cancelled and row['docstatus'] == 2):
                    continue
                doc = await ledger.erp.get(dt, row['name'])
                # 原生单只记库存事实；物品身份、行键和关联按明细自带的来源行号，从本单当前版本那一行认，数量、仓库、有效状态取原生凭证。
                kind = getattr(self, 'table_item_kind', self.item_kind)
                if fallback is None:
                    fallback = await self.lines_for(db, document_id, body, kind)
                delivery = dt in ('Delivery Note', 'Sales Invoice')   # 发货单行的仓库是出货仓（来源一侧），数量按库存单位读 stock_qty
                posting_type = doc.get('stock_entry_type')
                for index, detail in enumerate(doc.get('items') or []):
                    selected, _ = self.native_stock_line(ledger.settings, kind, fallback, detail, posting_type)
                    if selected is None and dt == 'Sales Invoice':
                        if return_origins is None:
                            return_origins = {}
                            for key, move in fallback.items():
                                ref = move['_move']['refs'].get('return_origin')
                                if not isinstance(ref, str):
                                    continue
                                doctype, _, tail = ref.partition(':')
                                name, _, line = tail.partition(':')
                                if doctype == 'Sales Invoice' and name and line:
                                    return_origins[key] = await resolve_prior_reference(
                                        ledger.erp, {'doctype': doctype, 'name': name, 'line': line})
                        candidates = [fallback[key] for key, origin in return_origins.items()
                                      if origin['name'] == doc['return_against']
                                      and origin['line'] == detail.get('sales_invoice_item')
                                      and fallback[key]['from'] == ledger.settings['delivery_locations'].get(fallback[key]['kind'])]
                        if len(candidates) == 1:
                            selected = candidates[0]
                    if selected is None and row['docstatus'] == 2 and document_id is not None:
                        # 已作废的旧单：来源行可能只在本单更早的版本里（改单换了行键），按版本从新到旧找
                        if earlier is None:
                            earlier = await self.earlier_lines(db, document_id, kind)
                        selected, _ = self.native_stock_line(ledger.settings, kind, earlier, detail, posting_type)
                    if selected is None:
                        continue
                    if posting_type == 'Repack' and not detail.get('is_finished_item'):
                        continue
                    values = dict(selected['_move'])
                    if selected['kind'] in ledger.settings.get('cycle_origins', {}):
                        values['item_key'] = batch_label(detail.get('batch_no'), detail['item_code'])   # 轮次只在原生批号上
                    if row['docstatus'] == 1 and values.get('line_key') in current_refs:
                        values['refs'] = {**(values.get('refs') or {}), **current_refs[values['line_key']]}
                    kind = selected['kind']
                    label = batch_label(detail.get('batch_no'), detail['item_code'])
                    if delivery and doc.get('is_return'):
                        # 退货发货单：仓库是收回的那一侧（去向），来源仍是客户；数量为负，按绝对值读
                        values['to_location'] = self.native_location(ledger.settings, kind, label,
                            detail.get('warehouse'), values.get('to_location'), 'to', doc.get('stock_entry_type'))
                    elif dt != 'Stock Reconciliation':   # 拆开的来源行按原生明细实际的仓库落库位；盘点就是来源行记的那一处
                        values['from_location'] = self.native_location(ledger.settings, kind, label,
                            detail.get('warehouse') if delivery else detail.get('s_warehouse'), values.get('from_location'), 'from', doc.get('stock_entry_type'))
                        if not delivery:
                            values['to_location'] = self.native_location(ledger.settings, kind, label,
                                detail.get('t_warehouse') or detail.get('warehouse'), values.get('to_location'), 'to', doc.get('stock_entry_type'))
                    if values.get('from_location') is None or values.get('to_location') is None:
                        skipped_warehouses += 1
                        continue
                    if doc.get('stock_entry_type') == 'Repack':
                        values['from_location'] = selected['from']
                    amount = abs(Decimal(str(detail['stock_qty']))) if delivery else Decimal(str(detail['qty']))
                    if detail['item_code'] not in unit_weights:
                        unit_weights.update({detail['item_code']: None,
                                             **await self.counted_unit_weights(ledger, {detail['item_code']: values.get('item_key')})})
                    count, weight = self.native_amounts(selected, values, amount, ledger.settings, unit_weights[detail['item_code']])
                    output.append(PostedMove(move_id=native_move_number(row['bizhub_source_key'], detail, values),
                        item_kind=self.item_kind, item_key=str(values['item_key']),
                        from_location=values['from_location'], to_location=values['to_location'], quantity=count,
                        weight_g=weight, move_date=date.fromisoformat(str(doc['posting_date'])[:10]),
                        document_id=int(document_id) if document_id is not None else None, party_id=values.get('party_id'), line_key=values.get('line_key') or '',
                        refs={**({'source_wechat_message_id': message_id} if message_id else {}), **(values.get('refs') or {}), '_erpnext_docstatus': row['docstatus']}, sort_key=move_number(row['name']),
                        qty_after=amount if dt == 'Stock Reconciliation' else None))
            if skipped_warehouses:
                logger.warning('原生来源凭证跳过 %d 行未登记仓库', skipped_warehouses)
            if include_cancelled:
                # 倒序撤/正序重建不等于业务更正；同内容的原生重建历史只展示一次。
                unique = {}
                for move in output:
                    identity = (move.line_key, move.item_key, move.from_location, move.to_location,
                                move.quantity, move.weight_g, move.move_date, move.party_id,
                                json.dumps({key: value for key, value in move.refs.items() if not key.startswith('_erpnext')}, sort_keys=True, default=str)) if move.line_key else ('native', move.move_id)
                    if identity not in unique or move.refs.get('_erpnext_docstatus') == 1:
                        unique[identity] = move
                output = list(unique.values())
            return output
        finally:
            await ledger.close()

    async def legacy_source_identities(self, db, rows):
        """旧行的明确单据或来源身份；不靠编号、数量或日期猜同源。"""
        contexts = await self.document_contexts(db)
        identities = set()
        for row in rows:
            doc_id = getattr(row, 'document_id', None)
            model = getattr(row, 'source_model', None) or getattr(row, 'related_model', None)
            source_id = getattr(row, 'source_id', None) or getattr(row, 'related_id', None)
            if model == 'business_document':
                doc_id = source_id
            if model and source_id is not None:
                identities.add(source_identity(f'{model}:{source_id}'))
            elif getattr(row, '__tablename__', None) and getattr(row, 'id', None) is not None:
                identities.add(source_identity(f'{row.__tablename__}:{row.id}'))
            if doc_id in contexts:
                head = contexts[doc_id]['head']
                identities.add(source_identity(f'{head.doc_type}:{head.source_kind}:{head.source_ref}'))
        return identities

    async def history_moves(self, db, item_keys, *, as_of=None, snapshot=None, posted_moves=None):
        """历史移动：只读原生流水（老库存流水已封存，#4076 第 4 条），切点以前、搬迁建账单不计。"""
        if snapshot is None:
            ledger = await self.ledger(db)
            try:
                snapshot = await ledger.history_snapshot()
            finally:
                await ledger.close()
        native = await self.native_events(db, item_keys, as_of=as_of) if posted_moves is None else posted_moves
        return InventoryLedger.native_history_rows(native, snapshot,
            when=lambda row: (row.move_date, row.refs.get('_posting_time')))

    def replay_positions(self, moves):
        ordered = sorted(moves, key=lambda move: (move.move_date or date.min,
            move.qty_after is not None, str(move.refs.get('_posting_time') or ''), move.sort_key or move.move_id))
        positions = []
        for move in ordered:
            if move.qty_after is not None:
                move = replace(move, from_location='erpnext_opening',
                    quantity=Decimal(str(move.qty_after)) - self.balance_at(
                        positions, move.to_location, item_key=move.item_key))
            positions.append(move)
        return positions

    async def load(self, db, item_keys, *, exclude_document_ids=(), as_of=None, exclude_rows=(), include_source=False, posted_moves=None, posted_counts=None, history_snapshot=None):
        keys = sorted(set(map(str, item_keys)))
        if not keys:
            return []
        wanted = self.wanted_keys(keys)
        ledger = await self.ledger(db)
        try:
            kind = getattr(self, 'table_item_kind', self.item_kind)
            batch_item_key = kind in ledger.settings.get('batch_item_key_kinds', ())
            snapshot = history_snapshot if history_snapshot is not None else await ledger.history_snapshot()
            cutoff = snapshot['cutover_at']
            excluded = set(exclude_document_ids)
            move_tables = {'stock_moves', *ledger.settings.get('legacy_move_table_aliases', ())}
            excluded_move_ids = {row_id for table, row_id in exclude_rows if table in move_tables}

            def keep(move):
                return (move.document_id not in excluded and (include_source or not self.source_excluded(move))
                        and move.move_id not in excluded_move_ids)

            def replay(merged):
                return self.replay_positions(move for move in merged if keep(move))

            if cutoff is None or (as_of is not None and as_of < cutoff.date()):
                # 没有切点（空白新站），或查询日早于切点：按原生流水逐笔重放。
                return replay(await self.history_moves(db, keys, as_of=as_of, snapshot=snapshot,
                    posted_moves=None if posted_moves is None else await self.native_events(db, keys, as_of=as_of,
                        posted_moves=posted_moves, posted_counts=posted_counts)))
            # 切点以后：切点补一行把每个库位对到 ERPNext 的结存，之后是原生流水；结存始终以 ERPNext 为准。
            masters, units = await self.item_codes(db, keys, ledger)
            if batch_item_key and masters and not self.has_bound_session(db) and len(keys) <= 8:
                batches = await self._matching_batches(ledger, masters, keys)
                rows = await ledger.balances(codes=tuple(masters), batches=batches, as_of=as_of) if batches else []
            else:
                rows = await ledger.balances(codes=tuple(masters), as_of=as_of) if masters else []
            native = await self.native_moves(db, keys, as_of=as_of) if posted_moves is None else posted_moves
            if rows:
                await ledger.read_warehouse_settings()
            totals, grams = {}, {}
            skipped_warehouses = 0
            weighed = kind in ledger.settings.get('weight_kinds', ())
            per_piece = weighed and kind in ledger.settings.get('piece_batch_kinds', ())
            unit_weights = await self.counted_unit_weights(ledger, masters)
            for row in rows:
                if not row['quantity']:
                    continue
                batch = batch_label(row.get('batch_no'), row['item_code'])
                if batch_item_key:
                    if not self.wants_label(batch_item_key, batch, wanted):
                        continue
                    key = batch
                else:
                    key = masters.get(row['item_code'])
                    if key is None:
                        continue
                configured = self.locations_for_warehouse(ledger.settings, kind, row['warehouse'])
                loc = self.native_location(ledger.settings, kind, batch, row['warehouse'], None, 'to')
                if loc is None:
                    skipped_warehouses += 1
                    continue
                if loc in configured:
                    loc = configured[0]
                    if len(configured) > 1:
                        last = [move for move in native if move.item_key == key and move.to_location in configured]
                        if last:
                            loc = last[-1].to_location
                amount = row['quantity']
                if kind == 'material':
                    amount, _unit = await self.material_quantity(db, row['item_code'], amount, masters, units, ledger)
                    if amount is None:
                        continue  # 单位换不过去的不进合计；读流水那处标出
                if row['item_code'] in unit_weights:
                    grams[key, loc] = grams.get((key, loc), Decimal(0)) + Decimal(str(amount)) * unit_weights[row['item_code']]
                elif weighed:
                    grams[key, loc] = grams.get((key, loc), Decimal(0)) + Decimal(str(amount))
                    if per_piece:
                        amount = Decimal(1) if Decimal(str(amount)) > 0 else Decimal(0)   # 一个批次一件：有余额就是一件
                totals[key, loc] = totals.get((key, loc), Decimal(0)) + amount
            if skipped_warehouses:
                logger.warning('原生仓库结存跳过 %d 行未登记仓库', skipped_warehouses)
            # 明细提供原单身份与重量；数量和当前库位只认原生结存。期初差额是原生锚点。
            effects = {}
            weights = {}
            for move in native:
                for loc, sign in ((move.from_location, -1), (move.to_location, 1)):
                    if warehouse(ledger.settings, kind, loc):
                        slot = move.item_key, loc
                        effects[slot] = effects.get(slot, Decimal(0)) + sign * move.quantity
                        weights[slot] = weights.get(slot, Decimal(0)) + sign * (move.weight_g or Decimal(0))
            initial = []
            for (key, loc) in totals.keys() | effects.keys():
                amount = totals.get((key, loc), Decimal(0)) - effects.get((key, loc), Decimal(0))
                # 按克记的：克重单独对齐（原生克数 − 原生移动克重），件数按上面的口径对齐；其余对齐行不带克重。
                weight = grams.get((key, loc), Decimal(0)) - weights.get((key, loc), Decimal(0)) if weighed else None
                if amount or weight:
                    initial.append(PostedMove(move_id=move_number(f'anchor:{kind}:{key}:{loc}'), item_kind=self.item_kind,
                        item_key=key, from_location='erpnext_opening', to_location=loc, quantity=amount, weight_g=weight,
                        move_date=cutoff.date(), document_id=None, refs={'_posting_time': cutoff.strftime('%H:%M:%S'),
                            **({'unit_id': await self.anchor_unit_id(db, key, masters, units, ledger)} if kind == 'material' else {})}))
            return initial + [move for move in native if keep(move)]

        finally:
            await ledger.close()

    async def count_identities(self, db, years):
        return []

    async def unconvertible_materials(self, db):
        """现在换不过去的物料（物料号 → 说明）：原生货品单位和物料页面单位不同、ERPNext 货品换算表里又没有。页面据此标出“单位没对上”。"""
        from backend.modules.master_data.public import master_source, run_standard_read

        keys = await self.inventory_keys(db)
        ledger = await self.ledger(db)
        try:
            codes, units = await self.item_codes(db, keys, ledger)
            items_rows, unit_rows = await run_standard_read(
                db,
                lambda conn: (list(master_source(conn).table("material_items")), list(master_source(conn).units())),
            )
            items = {str(row["id"]): row for row in items_rows}
            unit_by_id = {int(row["id"]): row for row in unit_rows}
            found = {}
            for code, key in codes.items():
                item = items.get(key)
                default_id = item.get("default_unit_id") if item else None
                default = unit_by_id.get(int(default_id)) if default_id else None
                stock = units[code].display_name
                default_name = str(default.get("display_name") or "") if default else ""
                if not default_name or stock == default_name or (await ledger.item_uom_factors(code)).get(default_name):
                    continue
                found[int(key)] = f'ERPNext 按“{stock}”记，没有“1 {default_name} = 多少 {stock}”的换算，这部分不进合计'
            return found
        finally:
            await ledger.close()

    async def review_unit_conversions(self, db, document_id, raw, ledger, wanted, *, preview):
        """物料记进 ERPNext 的单位和物料页面单位不同、ERPNext 货品换算表里又没有这一换算时，交值班台补换算（同“请盘实数”一套）；
        补上前这几行不进合计（material_quantity）。"""
        from backend.modules.master_data.public import entity_record
        from backend.modules.inventory.public.erpnext import inventory_review_action

        actions, seen = [], set()
        masters = [action for spec in wanted.values() for action in spec['masters'] if action['doctype'] == 'Item']
        posted_codes = {item['item_code'] for spec in wanted.values() for item in spec['doc']['items']}
        for row in raw:
            if row.get('kind') != 'material':
                continue
            material = await entity_record(db, 'material', int(row['_move']['item_key'])) if row.get('_move') else None
            default = await entity_record(db, 'unit', material.default_unit_id) if material and material.default_unit_id else None
            stock = row['item'].get('uom')
            if default is None or not stock or stock == default.display_name:
                continue
            code = map_row(row, ledger.settings)['item_code']
            identity = f'unit:{code}:{default.display_name}'
            if identity in seen or code not in posted_codes:
                continue
            seen.add(identity)
            updates = [action['values'] for action in masters if action['op'] == 'set' and action['name'] == code]
            uoms = next((values['uoms'] for values in reversed(updates) if 'uoms' in values), None)
            if uoms is None:
                found = await ledger.erp.list('Item', fields=['name'], filters=[['name', '=', code]])
                if found and (await ledger.item_uom_factors(code)).get(default.display_name, 0) > 0:
                    continue
                uoms = next((action['doc'].get('uoms') or () for action in masters
                             if not found and action['op'] == 'ensure' and action['name'] == code), ())
            if any(item['uom'] == default.display_name and quantity(item['conversion_factor']) > 0 for item in uoms):
                continue
            points = [{'item_code': code, 'item_name': material.canonical_name, 'stock_uom': stock, 'page_unit': default.display_name}]
            actions.append(await inventory_review_action(db, document_id, kind='inventory_unit_conversion_review', identity=identity,
                message=(f'物料“{material.canonical_name}”在 ERPNext 按“{stock}”记，页面单位是“{default.display_name}”，'
                         f'ERPNext 货品换算表里没有“1 {default.display_name} = 多少 {stock}”。补上换算之前，这个物料的这几行不进合计。'),
                points=points, proof={'item': code, 'unit': default.display_name}, reference=('Item', code), preview=preview))
        return actions

    async def review_unmatched_returns(self, db, document_id, raw, ledger, label):
        """Report a missing original dispatch without allowing a receipt that would leave receivables open."""
        from backend.modules.inventory.public.erpnext import inventory_review_action, source_prefix

        deliveries = ledger.settings.get('delivery_locations', {})
        returns = [row for row in raw if 'count' not in row and not row.get('return_against')
                   and (row.get('_move') or {}).get('party_id')
                   and row.get('from') == deliveries.get(row['kind']) and warehouse(ledger.settings, row['kind'], row.get('to'))]
        if not returns:
            return
        matched, entries, actions = set(), defaultdict(set), {}
        for dt, doc in await ledger.source_documents(label):
            if dt == 'Sales Invoice' and doc.get('is_return'):
                matched.update(str(row['_move']['line_key']) for row in returns for item in doc.get('items') or ()
                               if row['_move']['refs'].get('return_origin') ==
                               f"Sales Invoice:{doc['return_against']}:{item.get('sales_invoice_item')}")
            elif dt == 'Delivery Note' and doc.get('is_return'):
                matched.update(str(item.get(LINE_FIELD) or '') for item in doc.get('items') or ())
            elif dt == 'Stock Entry':
                for item in doc.get('items') or ():
                    if item.get(LINE_FIELD) and item.get('t_warehouse') and not item.get('s_warehouse'):
                        entries[str(item[LINE_FIELD])].add(doc['name'])
        source_message = label.rsplit(':', 1)[-1] if ':msg:' in label else ''
        for row in returns:
            line = str((row.get('_move') or {}).get('line_key') or '')
            if line in matched:
                continue
            customer = await _current_party_name(db, row['_move']['party_id'])
            item = row['item'].get('name') or row['_move'].get('item_key')
            amount = f"{row['quantity']} {row['item'].get('uom') or ''}".strip()
            receipts = sorted(entries[line])
            receipt_text = (f'库存已记入库凭证（{"、".join(receipts)}）。请走更正入口给原销售单开退货销售单。'
                            if receipts else '本次尚未入库、尚未冲应收。请补原发货单，再重办退货。')
            action = await inventory_review_action(db, document_id, kind='return_receivable_review',
                identity=f'return:{label}:{line}',
                message=f'客户“{customer}”退回 {item} {amount}（{row["date"]}），没有可挂的原发货单。{receipt_text}',
                points=[{'customer': customer, 'item': item, 'quantity': str(row['quantity']), 'uom': row['item'].get('uom'),
                         'return_date': str(row['date']), 'line_key': line, 'stock_entries': receipts,
                         'source_label': label, 'source_message': source_message}],
                proof={'customer': customer, 'item': map_row(row, ledger.settings, 'to')['item_code'],
                       'unit': row['item']['uom'], 'quantity': str(row['quantity']),
                       **({} if receipts else {'source': source_prefix(label), 'line': line})},
                reference=('Stock Entry', receipts[0]) if receipts else None)
            actions[action['keys'][0]] = action
        if actions:
            await ledger.erp.apply(list(actions.values()))

    async def anchor_unit_id(self, db, key, masters, units, ledger):
        """切点那行的单位：按原生货品的物料页面单位；没有原生货品的没有单位。"""
        code = next((code for code, value in masters.items() if value == key), None)
        if code is not None:
            return (await self.material_quantity(db, code, Decimal(0), masters, units, ledger))[1].id
        return None

    async def native_events(self, db, item_keys=(), *, as_of=None, posted_moves=None, posted_counts=None):
        """有真实过账时点的移动和绝对盘点，盘点不伪装成入库。"""
        moves = list(await self.native_moves(db, item_keys, as_of=as_of) if posted_moves is None else posted_moves)
        counts = await self.native_counts(db, item_keys, as_of=as_of) if posted_counts is None else posted_counts
        count_units = {}
        if getattr(self, 'table_item_kind', self.item_kind) == 'material' and counts:
            from backend.modules.master_data.public import master_source, run_standard_read
            wanted_ids = {int(count.spec) for count in counts if str(count.spec).isdigit()}
            if wanted_ids:
                rows = await run_standard_read(db, lambda conn: list(master_source(conn).table("material_items")))
                count_units = {
                    str(row["id"]): row.get("default_unit_id")
                    for row in rows
                    if int(row["id"]) in wanted_ids and row.get("default_unit_id") is not None
                }
        for count in counts:
            order = count.posting_order
            moves.append(PostedMove(move_id=move_number(['Stock Reconciliation', count.key, count.spec]),
                item_kind=self.item_kind, item_key=count.spec, from_location='stocktake', to_location=count.to_location,
                quantity=Decimal(0), weight_g=None, move_date=count.move_date, qty_after=Decimal(str(count.qty_after)),
                refs={**({'unit_id': count_units[count.spec]} if count.spec in count_units else {}),
                    '_erpnext_doctype': 'Stock Reconciliation', '_batch_no': count.batch_no,
                    '_erpnext_source_identity': source_identity(f'{count.source_model}:{count.source_id}'),
                    '_erpnext_source_label': f'{count.source_model}:{count.source_id}',
                    '_posting_time': order[0] if order else '', '_creation': order[1] if len(order) > 1 else '',
                    '_erpnext_document': order[2] if len(order) > 2 else '',
                    '_detail_idx': order[3] if len(order) > 3 else '',
                    '_erpnext_detail_name': order[3] if len(order) > 3 else count.source_line_key}))
        moves.sort(key=lambda move: (move.move_date, *(str(move.refs.get(key) or '') for key in
            ('_posting_time', '_creation', '_erpnext_document', '_detail_idx'))))
        return [replace(move, sort_key=index) for index, move in enumerate(moves, 1)]

    async def native_batch_context(self, db, locations, *, as_of=None):
        return {}

    async def read_native_inventory(self, db, item_keys=(), *, as_of=None):
        """共同读取边界：真正有日期的移动、盘点和当前持有分开返回。"""
        keys = list(item_keys) or await self.inventory_keys(db)
        wanted = self.wanted_keys(keys)
        ledger = await self.ledger(db)
        try:
            snapshot = await ledger.history_snapshot()
        finally:
            await ledger.close()
        native = await self.native_moves(db, keys, as_of=as_of)
        native_counts = await self.native_counts(db, keys, as_of=as_of)
        events = await self.native_events(db, keys, as_of=as_of, posted_moves=native, posted_counts=native_counts)
        history = await self.history_moves(db, keys, as_of=as_of, snapshot=snapshot, posted_moves=events)
        moves = [move for move in history if move.qty_after is None]
        counts = self.ledger_rows([move for move in history if move.qty_after is not None])
        positions = self.current_position_moves(await self.load(db, keys, as_of=as_of, include_source=True, posted_moves=native,
            posted_counts=native_counts, history_snapshot=snapshot), as_of=as_of)
        batches = {}
        for move in moves:
            batch = move.refs.get('_batch_no') or move.item_key
            entry = batches.setdefault(batch, {'batch_no': batch, 'item_key': move.item_key,
                'cycle': move.item_key.partition('@')[2] or None, 'party_id': move.party_id,
                'documents': set(), 'source_labels': set(), 'stock_uom': move.refs.get('_stock_uom'),
                'closure_state': None})
            if move.document_id is not None:
                entry['documents'].add(move.document_id)
            if move.refs.get('_erpnext_source_label'):
                entry['source_labels'].add(move.refs['_erpnext_source_label'])
            if move.refs.get('_processing_settlement_status'):
                entry['closure_state'] = move.refs['_processing_settlement_status']
        settings = material_policy().shadow_settings()
        kind = getattr(self, 'table_item_kind', self.item_kind)
        quantities, weights, unknown = defaultdict(Decimal), defaultdict(Decimal), set()
        for move in positions:
            for location, sign in ((move.from_location, -1), (move.to_location, 1)):
                if not warehouse(settings, kind, location):
                    continue
                key = move.item_key, location
                quantities[key] += sign * move.quantity
                if move.weight_g is None:
                    unknown.add(key)
                else:
                    weights[key] += sign * move.weight_g
        current = [{'item_kind': self.item_kind, 'item_key': key, 'spec': key, 'location': location, 'quantity': qty,
            'weight_g': None if (key, location) in unknown else weights[key, location],
            'cycle': key.partition('@')[2] or None} for (key, location), qty in sorted(quantities.items()) if qty]
        contexts = await self.native_batch_context(db, {row['location'] for row in current} | {location for move in moves for location in (move.from_location, move.to_location)}, as_of=as_of)
        current = [{**row, **contexts.get(row['location'], {})} for row in current]
        from backend.modules.inventory.public import opening_history
        history = await opening_history(db, self.item_kind)
        return {'as_of': as_of, 'item_keys': keys, 'moves': moves, 'counts': counts, 'positions': current,
            'position_moves': positions, 'processing_batches': contexts,
            'historical_snapshot': None if history is None else {'as_of': history.day,
                'pack_version': history.pack_version, 'sha256': history.sha256, 'payload': history.payload},
            'batches': [{**entry, 'documents': sorted(entry['documents']), 'source_labels': sorted(entry['source_labels'])}
                        for entry in batches.values()]}

    async def inventory_keys(self, db):
        """企业实体仅交旧身份；原生货品身份枚举是共同读取能力。"""
        kind = getattr(self, 'table_item_kind', self.item_kind)
        keys = set(await material_policy().inventory_keys(db, kind) or ())
        ledger = await self.ledger(db)
        try:
            # 逐件轮次的编号校验由企业实体适配承接，通用层不替企业认编号。
            if kind not in ledger.settings.get('cycle_origins', {}):
                keys.update(item['identity'].partition(':')[2] for item in (await ledger.inventory_items(kind)).values())
        finally:
            await ledger.close()
        return sorted(str(key) for key in keys if key)

    @staticmethod
    def wanted_keys(keys):
        """调用方要的那几件，做成集合只算一次：（明确到轮次的批号，只给了编号的物品）。"""
        keys = [str(key) for key in keys]
        return frozenset(keys), frozenset(key for key in keys if '@' not in key)

    @staticmethod
    def wants_label(batch_item_key, label, wanted):
        """原生行是不是调用方要的那几件：逐件库存同一个货品下按批号（编号@轮次）分，只给编号时认它的各轮；其余按货品已筛过。"""
        if not batch_item_key:
            return True
        exact, bases = wanted
        return label in exact or label.partition('@')[0] in bases

    async def _matching_batches(self, ledger, codes, keys):
        from backend.kernel.runtime.public import once_per_read

        wanted = self.wanted_keys(keys)
        async def read():
            alternatives = []
            for key in sorted(wanted[0]):
                alternatives.extend([["name", "=", key], ["name", "like", "%:" + key]])
                if key in wanted[1]:
                    alternatives.extend([["name", "like", key + "@%"], ["name", "like", "%:" + key + "@%"]])
            rows = await ledger.erp.list("Batch", fields=["name"], filters=[["item", "in", sorted(codes)]],
                                         or_filters=alternatives, live=True)
            return [row["name"] for row in rows
                    if self.wants_label(True, batch_label(row["name"], row["name"].partition(":")[0]), wanted)]
        return await once_per_read("inventory_batches_by_key", (ledger.config.company, tuple(sorted(codes)), tuple(sorted(keys))), read)

    async def native_counts(self, db, item_keys=(), *, as_of=None):
        from backend.modules.inventory.public import LedgerMove
        kind = getattr(self, 'table_item_kind', self.item_kind)
        keys = list(item_keys) or await self.inventory_keys(db)
        wanted = self.wanted_keys(keys)
        ledger = await self.ledger(db)
        try:
            if not await ledger.reads_native(as_of):
                return []
            batch_item_key = kind in ledger.settings.get('batch_item_key_kinds', ())
            has_aliases = kind in ledger.settings.get('item_key_alias_kinds', ())
            codes, units = await self.item_codes(db, keys, ledger)
            output = []
            batches = None
            if batch_item_key and codes and not self.has_bound_session(db) and 0 < len(keys) <= 8:
                batches = await self._matching_batches(ledger, codes, keys)
            details = await ledger.reconciliation_details(codes=codes, as_of=as_of, batches=batches)
            identities = {}
            for fact in await self.count_identities(db, {int(str(row['posting_date'])[:4]) for row in details}):
                identities.setdefault(source_identity(f'{fact.source_model}:{fact.source_id}'), []).append(fact)
            for row in details:
                if row.get('item_code') not in codes:
                    continue
                if not self.wants_label(batch_item_key, batch_label(row.get('batch_no'), row['item_code']), wanted):
                    continue  # 和读移动同一个口径：只给调用方要的物品（逐件库存一个货品下按批号分）
                source_key = str(row.get('bizhub_source_key') or '')
                if source_key.startswith((NAMESPACE + ':opening:', NAMESPACE + ':opening-distribution:')):
                    continue  # 期初是当前结存锚点，不再冒充带日期的业务盘点。
                source = source_key.split(':')
                raw = []
                for fact in identities.get(source[3] if len(source) > 3 else '', ()):
                    if not has_aliases and str(fact.spec) != codes[row['item_code']]:
                        continue
                    raw.append({'kind': kind, 'item': await material_policy().inventory_item(db, kind, fact.spec),
                        'to': fact.to_location, '_count_source': [fact.source_model, fact.source_id, fact.source_line_key]})
                selected = next((r for r in raw if r['kind'] == kind
                    and row['item_code'] in {map_row(r, ledger.settings, side)['item_code'] for side in ('from', 'to')}
                    and warehouse(ledger.settings, kind, r['to']) == row['warehouse']), None)
                locs = self.locations_for_warehouse(ledger.settings, kind, row['warehouse'])
                amount = Decimal(str(row['qty']))
                if selected:
                    loc = selected['to']
                elif len(locs) == 1:
                    loc = locs[0]
                elif not locs and amount == 0 and source_key.startswith(MIGRATION_KEY_PREFIX):
                    continue  # 搬迁盘点留下的零数量占位行。
                else:
                    raise LedgerError(f"盘点单 {row['name']} 的仓库 {row['warehouse']} 没有唯一库位对照，结存 {amount}")
                model, source_id, line = selected.get('_count_source', ['erpnext_inventory', move_number(row['name']), row['detail_name']]) if selected else ('erpnext_inventory', move_number(row['name']), row['detail_name'])
                if kind == 'material':
                    amount, _unit = await self.material_quantity(db, row['item_code'], amount, codes, units, ledger)
                    if amount is None:
                        continue  # 单位换不过去的盘点行不进合计
                output.append(LedgerMove(move_date=date.fromisoformat(str(row['posting_date'])[:10]),
                    spec=batch_label(row.get('batch_no'), row['item_code']) if kind in ledger.settings.get('cycle_origins', {}) else codes[row['item_code']], from_location='stocktake', to_location=loc,
                    quantity=Decimal(0), qty_after=amount, source_model=model,
                    source_id=int(source_id), source_line_key=str(line), batch_no=row.get('batch_no'),
                    posting_order=tuple(str(row.get(key) or '') for key in ('posting_time', 'creation', 'name', 'detail_name'))))
            # 原生会删去不改变数量的盘点行。共同读口补全关联形状，数仍查同一时刻的原生结存。
            active = {str(row.get('bizhub_source_key') or '').split(':')[3] for row in details
                      if len(str(row.get('bizhub_source_key') or '').split(':')) > 3}
            represented = {(move.source_model, move.source_id, move.source_line_key) for move in output}
            snapshots = {}
            for source in active:
                for fact in identities.get(source, ()):
                    if fact.key in represented or not self.wants_label(batch_item_key, str(fact.spec), wanted):
                        continue
                    item = await material_policy().inventory_item(db, kind, fact.spec, read_only=True)
                    if item is None:
                        continue
                    code = map_row({'kind': kind, 'item': item}, ledger.settings)['item_code']
                    if has_aliases and code not in codes:
                        continue
                    if fact.move_date not in snapshots:
                        snapshots[fact.move_date] = {(row['item_code'], row.get('batch_no') or '', row['warehouse']): Decimal(str(row['quantity']))
                            for row in await ledger.balances(codes=codes, as_of=fact.move_date)}
                    wh = warehouse(ledger.settings, kind, fact.to_location)
                    value = snapshots[fact.move_date].get((code, '', wh), Decimal(0))
                    output.append(replace(fact, quantity=Decimal(0), qty_after=value))
            return output
        finally:
            await ledger.close()

    async def insert(self, db, document_id, version, lines):
        inserted, _cancelled = await self.replace_document(db, document_id, version, lines)
        return inserted

    async def cancel(self, db, move_ids, *, version, reason):
        raise DocumentKernelError('inventory_cancel_requires_document', '库存必须按整张单据一次撤账')

    async def attach(self, db, move_ids, *, document_id, version):
        raise DocumentKernelError('inventory_legacy_readonly', '旧库存流水留作历史，只读不再挂接')

    @staticmethod
    async def document_contexts(db):
        """旧 SQLite 单据头表已封存停用，返回空上下文映射。"""
        _ = db
        return {}

    async def native_source_owners(self, db, contexts):
        return {}

    async def native_source_refs(self, db, contexts):
        """实体适配器只补正式原单引用，不参与库存数量和有效性判断。"""
        return {}

    async def submitted_entry_moves(self, ledger, items, filters):
        """已提交库存凭证的明细，不补历史单号。数量、批次、仓库及消息来源都取凭证。"""
        if not items:
            return []
        kind = self.item_kind
        settings = await ledger.read_warehouse_settings()
        keys = {code: item["identity"].partition(":")[2] for code, item in items.items()}
        child = "`tabStock Entry Detail`"
        fields = ["name", "posting_date", "posting_time", "creation", "stock_entry_type",
                  "bizhub_source", "bizhub_source_key", "remarks", *self.native_stock_ref_fields,
                  f"{child}.name as detail_name",
                  *(f"{child}.{col} as {col}" for col in (
                      "idx", "item_code", "item_name", "qty", "batch_no", "s_warehouse", "t_warehouse"))]
        rows = await ledger.erp.list("Stock Entry", fields=fields, filters=[
            ["company", "=", ledger.config.company], ["docstatus", "=", 1],
            ["items.item_code", "in", list(items)], *filters],
            order_by="posting_date, posting_time, creation, name")
        weights = await self.counted_unit_weights(ledger, keys)
        moves = []
        for row in sorted(rows, key=lambda r: (r["posting_date"], r["posting_time"], r["creation"], r["name"], int(r["idx"]))):
            code = row["item_code"]
            if code not in keys:
                continue
            label = batch_label(row["batch_no"], code)
            origin = self.native_location(settings, kind, label, row["s_warehouse"], None, "from", row["stock_entry_type"])
            target = self.native_location(settings, kind, label, row["t_warehouse"], None, "to", row["stock_entry_type"])
            if origin is None or target is None:
                continue
            amount = Decimal(str(row["qty"]))
            count, weight = self.native_amounts({"kind": kind, "quantity": amount}, {
                "quantity": 1 if kind in settings.get("piece_batch_kinds", ()) else amount},
                amount, settings, weights.get(code))
            moves.append(PostedMove(
                move_id=move_number(row["detail_name"]), item_kind=kind, item_key=keys[code],
                from_location=origin, to_location=target, quantity=count, weight_g=weight,
                move_date=date.fromisoformat(str(row["posting_date"])[:10]),
                refs={"_erpnext_document": row["name"], "_erpnext_source_label": ledger.stock_source_label(row),
                      "_erpnext_source_key": row["bizhub_source_key"], "_erpnext_item_name": row["item_name"],
                      "_erpnext_remarks": native_document_notes(row), "_creation": row["creation"],
                      "_batch_no": row["batch_no"], **{key: row.get(key) for key in self.native_stock_ref_fields}}))
        return moves

    async def native_moves(self, db, item_keys=(), *, as_of=None):
        """原生有效出入库凭证：一次列表读（只读范围里走共用副本），数量、仓库、有效状态取原生，物品身份和关联按来源行号认回本单。"""
        kind = getattr(self, 'table_item_kind', self.item_kind)
        keys = list(item_keys) or await self.inventory_keys(db)
        wanted = self.wanted_keys(keys)
        if not keys:
            return []
        ledger = await self.ledger(db)
        try:
            if not await ledger.reads_native(as_of):
                return []
            batch_item_key = kind in ledger.settings.get('batch_item_key_kinds', ())
            identities, source_messages, business_dates, document_types = {}, {}, {}, {}
            codes, units = await self.item_codes(db, keys, ledger)
            if not codes:
                return []
            await ledger.read_warehouse_settings()
            unit_weights = await self.counted_unit_weights(ledger, codes)
            contexts = await self.document_contexts(db)
            # 认旧来源要把全部单据的行引用翻一遍：和上面“全部单据当前版本”同一个沿用口子（握着写锁、本连接没再写过就沿用）。
            from backend.database import reuse_until_written
            reused = type(self).__name__
            bound = self.has_bound_session(db)
            source_owners = await reuse_until_written(db, ('inventory_native_source_owners', reused),
                                                      lambda: self.native_source_owners(db, contexts)) if bound else {}
            for context in contexts.values():
                head, body = context['head'], context['body']
                label = f'{head.doc_type}:{head.source_kind}:{head.source_ref}'
                identities[source_identity(label)] = (head.id, body)
                business_dates[head.id] = head.business_date
                document_types[head.id] = head.doc_type
                source_messages[head.id] = context['message_id']
            source_refs = await reuse_until_written(db, ('inventory_native_source_refs', reused),
                lambda: self.native_source_refs(db, {doc_id: body for doc_id, body in identities.values()})) if bound else {}
            child = 'tabStock Entry Detail'
            fields = ['name', 'posting_date', 'posting_time', 'stock_entry_type', 'bizhub_source_key', 'bizhub_source',
                      'creation', 'remarks', *self.native_stock_ref_fields]
            fields += [f'`{child}`.{key} as {key}' for key in ('item_code', 'item_name', 'batch_no', 'qty', 's_warehouse', 't_warehouse', 'is_finished_item')]
            fields += [f'`{child}`.name as detail_name', f'`{child}`.idx as detail_idx', f'`{child}`.{LINE_FIELD} as line_key']
            filters = [['company', '=', ledger.config.company], ['docstatus', '=', 1], ['items.item_code', 'in', list(codes)]]
            batches = None
            if batch_item_key and len(keys) <= 200:
                if not bound and len(keys) <= 8:
                    batches = await self._matching_batches(ledger, codes, keys)
                else:
                    batches = [row['name'] for row in await ledger.erp.list('Batch', fields=['name'], filters=[['item', 'in', list(codes)]])
                               if self.wants_label(batch_item_key, batch_label(row['name'], row['name'].partition(':')[0]), wanted)]
                if not batches:
                    return []
                filters.append(['items.batch_no', 'in', batches])
            if as_of:
                filters.append(['posting_date', '<=', str(as_of)])
            output = []
            native_rows = await ledger.erp.list('Stock Entry', fields=fields, filters=filters, order_by='posting_date, posting_time, creation, name')
            native_rows.sort(key=lambda row: (str(row['posting_date']), str(row.get('posting_time') or ''), str(row.get('creation') or ''), row['name'], int(row.get('detail_idx') or 0)))
            lines = {}   # (单据, 行键) → 本单当前版本这一行的库存翻译；原生明细按自带的来源行号认回
            patches = await self.ref_patches(db) if bound else {}
            skipped_warehouses = 0
            for row in native_rows:
                if row.get('item_code') not in codes:
                    continue
                # 切换分配单、换单位单：消耗行是旧货品，产出行就是那一刻的结存落位（来源记为期初）。
                boundary = str(row.get('bizhub_source_key') or '').startswith((NAMESPACE + ':opening-distribution:', NAMESPACE + ':uom-switch:'))
                if boundary and not row.get('is_finished_item'):
                    continue
                label = batch_label(row.get('batch_no'), row['item_code'])
                if not self.wants_label(batch_item_key, label, wanted):
                    continue
                source = str(row.get('bizhub_source_key') or '').split(':')
                identity = source[3] if len(source) > 3 else ''
                document_id, body = identities.get(identity, (None, {}))
                alias_owner = source_owners.get((identity, label))
                if document_id is None and alias_owner is not None:
                    document_id, body = alias_owner, contexts[alias_owner]['body']
                if row.get('line_key') and document_id is not None and document_id not in lines:
                    lines[document_id] = await self.lines_for(db, document_id, body, kind)
                selected, loss_location = self.native_stock_line(ledger.settings, kind, lines.get(document_id, {}),
                                                                 row, row.get('stock_entry_type'))
                # A repack transfer is stored as two rows with one source line.
                # Processing issues have only the input row and must still be read.
                transfer = row.get('stock_entry_type') == 'Repack' and selected and all(
                    warehouse(ledger.settings, kind, selected[side]) for side in ('from', 'to'))
                if transfer and not row.get('is_finished_item'):
                    continue
                values = selected['_move'] if selected else {}
                if values and kind in ledger.settings.get('cycle_origins', {}):
                    values = {**values, 'item_key': label}   # 逐块的轮次只在原生批号上（本单记的是写入前的编号）
                if values and (document_id, str(values.get('line_key') or '')) in patches:
                    values = {**values, 'refs': {**(values.get('refs') or {}), **patches[document_id, str(values['line_key'])]}}
                origin = self.native_location(ledger.settings, kind, label, row.get('s_warehouse'), values.get('from_location'), 'from', row.get('stock_entry_type'))
                target = self.native_location(ledger.settings, kind, label, row.get('t_warehouse'),
                    loss_location or values.get('to_location'), 'to', row.get('stock_entry_type'))
                if origin is None or target is None:
                    skipped_warehouses += 1
                    continue
                amount = Decimal(str(row['qty']))
                if transfer and not boundary:
                    origin = selected['from']   # 产出行没有来源仓：来源是同一张单同一来源行的消耗行
                unit_gap = ''
                if kind == 'material':
                    count, native_unit = await self.material_quantity(db, row['item_code'], amount, codes, units, ledger)
                    if count is None:
                        # 单位换不过去：这行照常给出、数量记 0 不进合计，标明原生数量和还差哪个换算。
                        unit_gap = f'{units[row["item_code"]].display_name}→{native_unit.display_name} 没有换算（ERPNext 货品换算表）'
                        count, native_unit = Decimal(0), units[row['item_code']]
                    weight = None
                elif loss_location:
                    count, weight = Decimal(0), amount
                elif selected:
                    count, weight = self.native_amounts(selected, values, amount, ledger.settings, unit_weights.get(row['item_code']))
                else:
                    count, weight = self.native_amounts({'kind': kind, 'quantity': amount}, {'quantity': 1 if kind in ledger.settings.get('piece_batch_kinds', ()) else amount,
                        'item_key': values.get('item_key') or (label if batch_item_key else codes.get(row['item_code']))}, amount, ledger.settings,
                        unit_weights.get(row['item_code']))
                context = (body.get('document') or {}) if body else {}
                relations = [relation for relation in context.get('relations') or () if relation.get('kind') == 'pairs_with'
                    and (not relation.get('line_key') or relation['line_key'] == values.get('line_key'))]
                pair_ids = sorted({relation['document_id'] for relation in relations})
                key = values.get('item_key') or (label if batch_item_key else codes[row['item_code']])
                output.append(PostedMove(move_id=native_move_number(row.get('bizhub_source_key') or '', row, values), item_kind=self.item_kind,
                    item_key=str(key), from_location=origin, to_location=target, quantity=count,
                    weight_g=weight, move_date=date.fromisoformat(str(row['posting_date'])[:10]),
                    document_id=document_id, party_id=values.get('party_id'), line_key=values.get('line_key') or row.get('line_key') or '',
                    refs={**({'source_wechat_message_id': source_messages[document_id]} if source_messages.get(document_id) else {}), **(values.get('refs') or {}), **source_refs.get((document_id, str(values.get('item_key') or label).partition('@')[0]), {}), **({'unit_id': native_unit.id} if kind == 'material' else {}), **({'_unit_unresolved': unit_gap, '_native_quantity': str(amount)} if unit_gap else {}), '_erpnext_detail_name': row['detail_name'], '_erpnext_source_key': row.get('bizhub_source_key') or '',
                        '_erpnext_source_identity': identity, '_erpnext_source_label': ledger.stock_source_label(row), '_posting_time': row.get('posting_time') or '', '_creation': str(row.get('creation') or ''), '_erpnext_document': row['name'], '_detail_idx': str(row.get('detail_idx') or 0).zfill(6), '_batch_no': row.get('batch_no') or '', '_stock_uom': self.stock_unit(kind, ledger.settings, key), '_native_type': row.get('stock_entry_type') or '', '_processing_settlement_status': (context.get('header') or {}).get('settlement_status'),
                        '_erpnext_remarks': native_document_notes(row), '_erpnext_item_name': row.get('item_name'), '_native_source_alias': alias_owner is not None, '_document_type': document_types.get(document_id), '_source_kind': (context.get('header') or {}).get('source_kind'),
                        **{field: row[field] for field in self.native_stock_ref_fields if row.get(field) is not None},
                        '_pair_document_ids': pair_ids, '_pair_date': business_dates.get(pair_ids[0]) if len(pair_ids) == 1 else None,
                        '_from_batch_no': batch_number(selected, ledger.settings, 'from') if selected else row.get('batch_no'),
                        '_to_batch_no': batch_number(selected, ledger.settings, 'to') if selected else row.get('batch_no')}, sort_key=len(output) + 1))
            if skipped_warehouses:
                logger.warning('原生库存凭证跳过 %d 行未登记仓库', skipped_warehouses)
            output += await self._native_delivery_moves(db, ledger, kind, keys, codes, contexts, source_messages, document_types, source_refs, as_of=as_of, start=len(output), batches=batches)
            return sorted(output, key=lambda move: (move.move_date, move.refs.get('_posting_time', ''), move.sort_key))
        finally:
            await ledger.close()

    async def _native_delivery_moves(self, db, ledger, kind, keys, codes, contexts, source_messages, document_types, source_refs, *, as_of, start, batches=None):
        """出货改记原生发货单（T2）以后：发货单出库就是“出到客户”，退货发货单就是“客户退回”。

        T2 只加这一段最小读法，让库存页三处（已卖、卖给谁、退货认原出库）认发货单；整体读法由 T4 改。
        单据和客户从发货单来源键认（库存写入记的）：``bos:inventory:move:<来源>:<日>:Delivery Note:<客户编号>:<摘要>``。"""
        target = ledger.settings.get('delivery_locations', {}).get(kind)
        if not target:
            return []
        batch_item_key = kind in ledger.settings.get('batch_item_key_kinds', ())
        wanted = self.wanted_keys(keys)
        from backend.modules.platform.operations.public import identity_of
        documents = {source_identity(f"{c['head'].doc_type}:{c['head'].source_kind}:{c['head'].source_ref}"): c['head'].id
                     for c in contexts.values()}
        child = 'tabDelivery Note Item'
        fields = ['name', 'posting_date', 'posting_time', 'creation', 'is_return', 'bizhub_source_key']
        fields += [f'`{child}`.{key} as {key}' for key in ('item_code', 'batch_no', 'qty', 'uom', 'stock_qty', 'warehouse', 'idx')]
        fields += [f'`{child}`.name as detail_name', f'`{child}`.{LINE_FIELD} as line_key']
        filters = [['company', '=', ledger.config.company], ['docstatus', '=', 1], ['items.item_code', 'in', list(codes)]]
        if batches:
            filters.append(["items.batch_no", "in", batches])
        if as_of:
            filters.append(['posting_date', '<=', str(as_of)])
        rows = await ledger.erp.list('Delivery Note', fields=fields, filters=filters, order_by='posting_date, posting_time, creation, name', live=bool(batches))
        for row in rows:
            row['doctype'] = 'Delivery Note'
        if kind in ledger.settings.get('stock_invoice_delivery_kinds', ()):
            invoice_fields = [key.replace('Delivery Note Item', 'Sales Invoice Item') for key in fields
                              if LINE_FIELD not in key]
            invoice_filters = [*filters, ['update_stock', '=', 1],
                               ['Sales Invoice Item', 'delivery_note', 'is', 'not set'],
                               ['Sales Invoice Item', 'dn_detail', 'is', 'not set']]
            rows.extend(dict(row, doctype='Sales Invoice') for row in await ledger.erp.list(
                'Sales Invoice', fields=invoice_fields, filters=invoice_filters))
        output, heads_loaded, lines = [], False, {}
        skipped_warehouses = 0
        for row in rows:
            if row.get('item_code') not in codes:
                continue
            label = batch_label(row.get('batch_no'), row['item_code'])
            if not self.wants_label(batch_item_key, label, wanted):
                continue
            source_key = str(row.get("bizhub_source_key") or "")
            # 整库搬迁的发货单（opening:<老表>:<老行号>）不带单据和客户编号，不按位置拆（老行号不是客户号）
            key_parts = [''] if source_key.startswith(MIGRATION_KEY_PREFIX) else identity_of(source_key).split(':')
            identity = key_parts[3] if len(key_parts) > 3 else ''
            party = key_parts[6] if len(key_parts) > 6 and row.get('is_return') else key_parts[-1]
            document_id = documents.get(identity)
            place = self.locations_for_warehouse(ledger.settings, kind, row['warehouse'])
            if not place:
                skipped_warehouses += 1
                continue
            amount = abs(Decimal(str(row['stock_qty'])))
            selected = None
            if document_id is not None and row.get('line_key'):
                if document_id not in lines:
                    body = contexts[document_id]['body'] if document_id in contexts else {}
                    lines[document_id] = await self.lines_for(db, document_id, body, kind)
                selected = lines[document_id].get(str(row['line_key']))
            count, weight = self.native_amounts(selected, selected['_move'], amount, ledger.settings) if selected else \
                self.native_amounts({'kind': kind, 'quantity': amount}, {'quantity': 1 if kind in ledger.settings.get('piece_batch_kinds', ()) else amount}, amount, ledger.settings)
            origin, destination = (target, place[0]) if row.get('is_return') else (place[0], target)
            key = label if batch_item_key else codes[row['item_code']]
            # 移动身份和逐张读（source_moves）同一算法：内核把两路读到的同一行认成一条，不重复计（退货不超原出货的检查才对）
            values = dict(selected['_move']) if selected else {}
            if values:
                if kind in ledger.settings.get('cycle_origins', {}):
                    values['item_key'] = label
                side, field = ('to', 'to_location') if row.get('is_return') else ('from', 'from_location')
                values[field] = self.native_location(ledger.settings, kind, label, row['warehouse'], values.get(field), side, None)
            identity_detail = {'detail_name': row['detail_name'], 'item_code': row['item_code'],
                               'batch_no': row.get('batch_no'), 'warehouse': row['warehouse']}
            output.append(PostedMove(move_id=native_move_number(row.get('bizhub_source_key') or '', identity_detail, values),
                item_kind=self.item_kind, item_key=str(key),
                from_location=origin, to_location=destination, quantity=count, weight_g=weight,
                move_date=date.fromisoformat(str(row['posting_date'])[:10]), document_id=document_id,
                party_id=int(party) if party.isdigit() else None,
                # 行键和原出货移动同一写法：逐件的用编号，其余按“货品:从>到:日期”。
                line_key=(label.partition('@')[0] if kind in ledger.settings.get('batch_kinds', {})
                          else f'{key}:{origin}>{destination}:{str(row["posting_date"])[:10]}'),
                refs={**({'source_wechat_message_id': source_messages[document_id]} if source_messages.get(document_id) else {}),
                      **(((selected or {}).get('_move') or {}).get('refs') or {}),   # 本单这一行自己记的引用（如退货的原销售单），和出库凭证那一路同一读法
                      **source_refs.get((document_id, str(key).partition('@')[0]), {}),   # 原单引用（如销售行号），和出库凭证那一路同一份
                      '_erpnext_detail_name': row['detail_name'], '_erpnext_source_key': row.get('bizhub_source_key') or '',
                      '_erpnext_source_identity': identity, '_posting_time': row.get('posting_time') or '',
                      '_creation': str(row.get('creation') or ''), '_erpnext_document': row['name'],
                      '_detail_idx': str(row.get('idx') or 0).zfill(6), '_batch_no': row.get('batch_no') or '',
                      '_native_type': row['doctype'], '_document_type': document_types.get(document_id)},
                sort_key=start + len(output) + 1))
        if skipped_warehouses:
            logger.warning('原生发货凭证跳过 %d 行未登记仓库', skipped_warehouses)
        return output

    async def update_move_refs(self, db, document_id, move_id, refs):
        """旧 SQLite 单据关联表已封存停用。"""
        _ = (db, document_id, move_id, refs)
        raise DocumentKernelError('legacy_document_store_retired', '旧 SQLite 单据关联表已封存停用')

    @staticmethod
    async def ref_patches(db, document_ids=None):
        """旧 SQLite 单据关联补丁已封存停用，返回空映射。"""
        _ = (db, document_ids)
        return {}

def inventory_review_source(registry, *, include_recent_closed, cutoff, recent_minutes):
    """事项种类由库存清单登记，发现、说明和状态由原生待办来源提供。"""
    return {}
