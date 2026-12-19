"""主档按 ERPNext 单据类型、档名和子表行名取数，按需读取关联单据。

单据、更正和历史答复传来的号码只在入口解析。按档名拿到的记录直接用于查找和写入，
保留客户兼供应商、合并多号和同一规格多货品的关联。对外仍提供现役单据要求的字段。
同一问内复用原生查询，写入后失效。同步业务调用由工作线程交回主事件循环读档。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections import defaultdict
from typing import TYPE_CHECKING, Any, Iterable, Sequence

from .contracts import PRODUCT_PURPOSE, is_native_id, native_id
from .matching import normalize_identity
from .schema import STANDARD_TABLES

if TYPE_CHECKING:
    from .name_types import NameType
    from .policy import MasterDataPolicy


_MASTER_FIELDS = {
    "Customer": "name bizhub_party_id customer_name disabled customer_group tax_id bizhub_cash_settlement creation modified",
    "Supplier": "name bizhub_party_id supplier_name disabled supplier_group tax_id creation modified",
    "Contact": "name bizhub_source_key full_name first_name designation email_id mobile_no creation modified",
    "Item Group": "name bizhub_product_id item_group_name creation modified",
    "Item": "name item_name item_group stock_uom disabled bizhub_spec_family creation modified",
    "UOM": "name bizhub_unit_id uom_name enabled category creation modified",
    "Warehouse": "name warehouse_name is_group disabled",
    "BizHub Vocabulary": "name purpose value_key display_name disabled creation modified",
}
_ALIAS_FIELDS = ("BizHub Alias", "name alias normalized_alias origin confirmed_at creation")
_CHILD_FIELDS = {
    ("Customer", "bizhub_aliases"): _ALIAS_FIELDS,
    ("Supplier", "bizhub_aliases"): _ALIAS_FIELDS,
    ("UOM", "bizhub_aliases"): _ALIAS_FIELDS,
    ("Item", "bizhub_aliases"): _ALIAS_FIELDS,
    ("Item Group", "bizhub_aliases"): _ALIAS_FIELDS,
    ("BizHub Vocabulary", "bizhub_aliases"): _ALIAS_FIELDS,
    ("Customer", "bizhub_master_refs"): ("BizHub Master Ref", "name ref_table ref_id"),
    ("Supplier", "bizhub_master_refs"): ("BizHub Master Ref", "name ref_table ref_id"),
    ("Item", "bizhub_master_refs"): ("BizHub Master Ref", "name ref_table ref_id"),
    ("UOM", "bizhub_master_refs"): ("BizHub Master Ref", "name ref_table ref_id"),
    ("Contact", "links"): ("Dynamic Link", "name link_doctype link_name"),
}
UNIT_LABEL_ORIGINS = ("canonical_code", "display_name")
_PARTIES = ("Customer", "Supplier")
_ITEM_DOMAINS = {"products": "product", "product_specs": "spec", "material_items": "material"}


def _flag(value: object) -> bool:
    return value not in (None, "", 0, "0")


def _status(disabled: object) -> str:
    return "deprecated" if _flag(disabled) else "active"


def _dates(row: dict) -> dict:
    return {"created_at": row.get("creation") or "", "updated_at": row.get("modified") or ""}


def party_number(row: dict) -> int:
    # #3898 无编号的原生往来方也要可认，正式发号只由 master_apply 负责。
    number = int(row.get("bizhub_party_id") or 0)
    return number if number > 0 else native_id("business_parties", row["name"])


def _numbers(row: dict, table: str) -> set[int]:
    return {int(ref["ref_id"]) for ref in row.get("bizhub_master_refs", ())
            if ref.get("ref_table") == table and ref.get("ref_id")}


def _unit_numbers(row: dict) -> list[int]:
    numbers = _numbers(row, "measurement_units")
    if (number := int(row.get("bizhub_unit_id") or 0)) > 0:
        numbers.add(number)
    return sorted(numbers)


def _origin(row: dict, field: str) -> str:
    return next((child.get("alias") or "" for child in row.get("bizhub_aliases", ())
                 if child.get("origin") == field), "")


def item_identity(row: dict, group_product: int | None) -> tuple[set[tuple[str, int]], int | None]:
    """货品组的产品类优先，否则只认货品上唯一的产品类。已有任意映射的货品不补号（#4079、#4083）。"""
    refs = {(ref["ref_table"], int(ref["ref_id"])) for ref in row.get("bizhub_master_refs", ()) if ref.get("ref_id")}
    products = {number for table, number in refs if table == "products"}
    product = group_product or (next(iter(products)) if len(products) == 1 else None)
    if not refs:
        table = "product_specs" if product is not None or row.get("bizhub_spec_family") else "material_items"
        refs.add((table, native_id(table, row["name"])))
    return refs, product


def _vocabulary_domain(purpose: str, policy: MasterDataPolicy) -> str:
    """组类词表（如规格家族）使用统一的 name_group 类型。"""
    return "name_group" if purpose in policy.erpnext_vocabulary_groups else purpose


def vocabulary_entries(vocabulary: dict, policy: MasterDataPolicy):
    """产品类沿用正整数稳定键，其他词条用原生字符串键。"""
    for _, row in sorted(vocabulary.items()):
        purpose, key = str(row.get("purpose") or ""), str(row.get("value_key") or "")
        if purpose == PRODUCT_PURPOSE:
            if key.isdecimal() and int(key) > 0:
                yield PRODUCT_PURPOSE, int(key), row
        else:
            yield _vocabulary_domain(purpose, policy), key, row


def resource_columns(policy: MasterDataPolicy) -> dict[str, list[str]]:
    """现役更正与写后回读按原顺序返回字段，企业扩展列仍由策略提供。"""
    columns = {table.name: [column.name for column in table.columns] for table in STANDARD_TABLES}
    columns["product_specs"] = (
        "id canonical_name product_id width_mm length_mm thickness_mm family_key status successor_spec_id created_at updated_at"
    ).split()
    columns["material_items"] = "id canonical_name default_unit default_unit_id category is_active created_at updated_at".split()
    return {table: [*names, *policy.extension_columns.get(table, ())] for table, names in columns.items()}


class Row(tuple):
    """同 ``sqlite3.Row``：按位置、按栏名都能取，``dict(row)`` 得到栏名到值。"""

    _columns: tuple[str, ...] = ()

    def __new__(cls, columns: Sequence[str], values: Sequence[Any]):
        row = super().__new__(cls, values)
        row._columns = tuple(columns)
        return row

    def __getitem__(self, key):  # type: ignore[override]
        if isinstance(key, str):
            return tuple.__getitem__(self, self._columns.index(key))
        return tuple.__getitem__(self, key)

    def keys(self) -> list[str]:
        return list(self._columns)


def _rows(columns: Sequence[str], dicts: Iterable[dict[str, Any]]) -> list[Row]:
    return [Row(columns, [item.get(column) for column in columns]) for item in dicts]


_FEW = 5  # 按编号取几档时，不超过这么多就逐个按条件问，多了取这一类一次


class ErpnextNativeSource:
    """在一次主档读写内共享 ERPNext 查询结果。"""

    native = True

    def __init__(self, erp: Any, policy: MasterDataPolicy, loop: asyncio.AbstractEventLoop):
        self._erp = erp
        self._policy = policy
        self._loop = loop
        self._read_cache: tuple[object | None, dict[Any, Any]] = (erp.write_revision, {})
        self._columns = resource_columns(policy)

    @property
    def _memo(self) -> dict[Any, Any]:
        version = self._erp.write_revision
        cache = self._read_cache
        if cache[0] is not version:
            # 迟到的响应只能填回读取开始时持有的那一份。
            self._read_cache = cache = (version, {})
        return cache[1]

    # ------------------------------------------------------------------ 问 ERPNext

    def _wait(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result()

    async def _load(self, doctype: str, filters: list | None) -> dict[str, dict[str, Any]]:
        fields = _MASTER_FIELDS[doctype].split()
        rows = await self._erp.list(doctype, fields=fields, filters=filters or None, order_by="name asc", live=True)
        documents = {row["name"]: row for row in rows}
        children = [(field, child, child_fields) for (parent, field), (child, child_fields) in _CHILD_FIELDS.items()
                    if parent == doctype]
        if not documents or not children:
            return documents
        scope = [] if not filters else [["parent", "in", sorted(documents)]]
        responses = await asyncio.gather(*(
            self._erp.list(child, parent=doctype, fields=["parent", *child_fields.split()],
                           filters=[["parenttype", "=", doctype], ["parentfield", "=", field], *scope],
                           order_by="parent asc, idx asc", live=True)
            for field, child, child_fields in children))
        for (field, _child, _fields), rows in zip(children, responses, strict=True):
            for row in rows:
                if (document := documents.get(row["parent"])) is not None:
                    document.setdefault(field, []).append(row)
        return documents

    def _documents(self, doctype: str, filters: list | None = None) -> dict[str, dict[str, Any]]:
        key = ("documents", doctype, json.dumps(filters, ensure_ascii=False, sort_keys=True))
        memo = self._memo
        if key not in memo:
            memo[key] = self._wait(self._load(doctype, filters))
        return memo[key]

    def _names(self, doctype: str, names: Iterable[str]) -> dict[str, dict[str, Any]]:
        wanted = sorted({name for name in names if name})
        if not wanted:
            return {}
        everything = self._memo.get(("documents", doctype, "null"))
        if everything is not None:
            return {name: everything[name] for name in wanted if name in everything}
        return self._documents(doctype, [["name", "in", wanted]])

    def _parents_with_ref(self, doctype: str, table: str, ref_id: int) -> list[str]:
        """哪几张原生档的老主档编号子表里挂着这个老编号（同一行子表：两个条件一起问子表）。"""
        key = ("ref", doctype, table, int(ref_id))
        memo = self._memo
        if key not in memo:
            rows = self._wait(self._erp.list(
                "BizHub Master Ref", parent=doctype, fields=["parent"],
                filters=[["parenttype", "=", doctype], ["parentfield", "=", "bizhub_master_refs"],
                         ["ref_table", "=", table], ["ref_id", "=", int(ref_id)]], live=True))
            memo[key] = sorted({row["parent"] for row in rows})
        return list(memo[key])

    # 旧单带来的编号只作原生档查找条件，后续通过档名和真实子表定位。

    def _party_documents(self, party_id: int | None = None) -> dict[str, dict[str, dict[str, Any]]]:
        documents: dict[str, dict[str, dict[str, Any]]] = {}
        if party_id is None:
            return {doctype: self._documents(doctype) for doctype in _PARTIES}
        if is_native_id(party_id):
            selected = self._memo.get(("business_parties", party_id))
            if selected:
                return {kind: {name: doc for name, doc in self._names(kind, [selected]).items()
                               if name == selected and party_number(doc) == party_id} for kind in _PARTIES}
            # 没编号的原生客户、供应商（#3898）：编号是按档名给的，只在没编号的那几张里认。
            for doctype in _PARTIES:
                documents[doctype] = {name: row for name, row in self._unnumbered_parties(doctype).items()
                                      if native_id("business_parties", name) == int(party_id)}
            return documents
        for doctype in _PARTIES:
            found = self._documents(doctype, [["bizhub_party_id", "=", int(party_id)]])
            if not found:
                # 并进别家的老编号挂在继任那家的老主档编号子表里。
                found = self._names(doctype, self._parents_with_ref(doctype, "business_parties", party_id))
            documents[doctype] = found
        return documents

    def _unnumbered_parties(self, doctype: str) -> dict[str, dict[str, Any]]:
        """往来方编号栏是空的（原生整数栏空即 0）那几张客户或供应商；这一问已取过整类的就从里面挑。"""
        everything = self._memo.get(("documents", doctype, "null"))
        if everything is not None:
            return {name: row for name, row in everything.items() if int(row.get("bizhub_party_id") or 0) <= 0}
        return self._documents(doctype, [["bizhub_party_id", "<", 1]])

    def _party_docs(self, party_id: int | None = None):
        for doctype, documents in self._party_documents(party_id).items():
            for doc in documents.values():
                yield doctype, doc

    def party_names(self, party_id: int, *, follow_merge: bool = False) -> dict[str, str]:
        """原生客户和供应商可以共用一个往来方号。只有追溯旧单时可以顺着合并关系取继任。"""
        docs = list(self._party_docs(party_id))
        names = {kind: doc["name"] for kind, doc in docs if party_number(doc) == party_id}
        if not names and follow_merge:
            for _, doc in docs:
                if party_id in _numbers(doc, "business_parties") and int(doc.get("bizhub_party_id") or 0) > 0:
                    return self.party_names(party_number(doc))
        return names

    def merged_numbers(self, party_id: int) -> list[int]:
        return sorted({number for _, doc in self._party_docs(party_id) if party_number(doc) == party_id
                       for number in _numbers(doc, "business_parties") if number > 0 and number != party_id})

    def _units(self, number: int | None = None):
        if number is None:
            return self._documents("UOM")
        return self._documents("UOM", [["bizhub_unit_id", "=", number]]) or self._names(
            "UOM", self._parents_with_ref("UOM", "measurement_units", number))

    def _products(self, number: int | None = None):
        filters = [["purpose", "=", PRODUCT_PURPOSE], ["value_key", "=", str(number)]] if number is not None else None
        return ((key, doc) for domain, key, doc in vocabulary_entries(
            self._documents("BizHub Vocabulary", filters), self._policy) if domain == PRODUCT_PURPOSE)

    def _product_groups(self, number: int | None = None):
        filters = [["bizhub_product_id", "=", number]] if number is not None else None
        for doc in self._documents("Item Group", filters).values():
            if (key := int(doc.get("bizhub_product_id") or 0)) > 0:
                yield key, doc

    def _item_names_for_ref(self, table: str, entity_id: int) -> list[str]:
        if is_native_id(entity_id):
            if name := self._memo.get((table, entity_id)):
                return [name]
            # 无老映射的原生货品（#4079/#4083）：高位合成号按档名算得，只在没有老主档编号子表的货品里反查。
            items = self._documents("Item")
            return sorted(
                name for name, row in items.items()
                if not any(ref.get("ref_id") for ref in row.get("bizhub_master_refs", ()))
                and native_id(table, name) == int(entity_id)
            )
        return self._parents_with_ref("Item", table, int(entity_id))

    def document_names(self, table: str, number: int) -> dict[str, Any]:
        """写入目标以原生档名为准。一个规格可用于不同库存单位，原有多张货品都要带回。"""
        if table == "business_parties":
            return self.party_names(number)
        if table == "measurement_units":
            return {"UOM": next(reversed(units))} if (units := self._units(number)) else {}
        if table == "products":
            docs = {"Item Group": row["name"] for key, row in self._product_groups(number) if key == number}
            docs.update({"BizHub Vocabulary": row["name"] for key, row in self._products(number) if key == number})
            return docs
        if table in ("product_specs", "material_items"):
            names = self.native_item_names(_ITEM_DOMAINS[table], number)
            return {"Item": names} if names else {}
        raise LookupError(f"没有这类主档：{table}")

    def _resource(self, table: str, row: dict, **fields: Any) -> dict[str, Any]:
        """只在调用方要求的主档上补齐字段，避免按编号拼装整套关联表。"""
        result = {**fields, **_dates(row)}
        for column in self._columns[table]:
            result.setdefault(column, None)
        return result

    def parties(self, number: int | None = None) -> list[dict[str, Any]]:
        # 共用一个编号时沿用客户显示名，只要一个角色仍启用就能认。
        parties = {}
        merged = {}
        for doctype, doc in self._party_docs(number):
            key = party_number(doc)
            label = doc.get(doctype.lower() + "_name") or doc["name"]
            if key not in parties:
                parties[key] = self._resource("business_parties", doc, id=key, canonical_name=label,
                                              legal_name=_origin(doc, "legal_name") or label,
                                              status=_status(doc.get("disabled")), successor_party_id=None)
            elif not _flag(doc.get("disabled")):
                parties[key]["status"] = "active"
            if int(doc.get("bizhub_party_id") or 0) > 0:
                for old in _numbers(doc, "business_parties"):
                    if old > 0:
                        merged.setdefault(old, (key, doc))
        for old, (key, doc) in merged.items():
            if old not in parties:
                parties[old] = self._resource("business_parties", doc, id=old, status="deprecated",
                                              canonical_name=f"{parties[key]['canonical_name']}#{old}",
                                              legal_name="", successor_party_id=key)
        return [parties[key] for key in sorted(parties)]

    def party_roles(self, number: int | None = None) -> list[dict[str, Any]]:
        roles = set()
        for doctype, row in self._party_docs(number):
            key, role = party_number(row), doctype.lower()
            roles.add((key, role))
            if extra := self._policy.erpnext_group_roles.get(doctype, {}).get(row.get(role + "_group")):
                roles.add((key, extra))
            if doctype == "Customer" and _flag(row.get("bizhub_cash_settlement")) and self._policy.erpnext_cash_settlement_role:
                roles.add((key, self._policy.erpnext_cash_settlement_role))
        return [{"party_id": key, "role_key": role} for key, role in sorted(roles)]

    def units(self, number: int | None = None) -> list[dict[str, Any]]:
        rows = []
        for name, doc in self._units(number).items():
            # 合并后仅最小号参与匹配，其他号仍可查原单。
            for index, key in enumerate(_unit_numbers(doc)):
                rows.append(self._resource(
                    "measurement_units", doc, id=key, canonical_code=_origin(doc, "canonical_code") or name,
                    display_name=_origin(doc, "display_name") or doc.get("uom_name") or name,
                    dimension=doc.get("category") or "", factor_to_base=None,
                    status="active" if index == 0 and _flag(doc.get("enabled", 1)) else "deprecated"))
        return rows

    def products(self, number: int | None = None) -> list[dict[str, Any]]:
        # 一个货品组里可有多个产品类；产品类自己的档是用途为 product 的词条。
        rows = []
        for key, doc in self._products(number):
            attrs = dict(self._policy.erpnext_product_attributes.get(key, {}))
            rows.append(self._resource(
                "products", doc, id=key, canonical_name=doc.get("display_name") or str(doc["value_key"]),
                product_family=attrs.pop("product_family", ""), status=_status(doc.get("disabled")),
                successor_product_id=None, **attrs))
        return rows

    def _items(self, table: str, number: int | None = None, *, names: Iterable[str] | None = None):
        if number is not None:
            names = self._item_names_for_ref(table, number)
        items = self._documents("Item") if names is None else self._names("Item", names)
        groups = (self._documents("Item Group") if names is None else
                  self._names("Item Group", (doc.get("item_group") for doc in items.values())))
        for doc in items.values():
            parent = groups.get(doc.get("item_group"), {})
            key = int(parent.get("bizhub_product_id") or 0)
            refs, product = item_identity(doc, key if key > 0 else None)
            numbers = sorted(value for kind, value in refs if kind == table)
            if numbers:
                yield doc, numbers, product

    def _item_rows(self, table: str, number: int | None = None) -> list[dict[str, Any]]:
        # 原生货品多对多：已合并的次号仅供追溯，同号多档取首个有效代表，家族冲突不猜。
        items = list(self._items(table, number))
        is_spec = table == "product_specs"
        parent_type, field = ("BizHub Vocabulary", "bizhub_spec_family") if is_spec else ("UOM", "stock_uom")
        parents = (self._documents(parent_type) if number is None else
                   self._names(parent_type, (doc.get(field) for doc, _, _ in items)))
        derive = self._policy.erpnext_spec_family_key
        families = defaultdict(set)
        rows = {}
        for doc, numbers, product in items:
            parent = parents.get(doc.get(field))
            active = not _flag(doc.get("disabled"))
            family = derive(parent) if is_spec and derive and parent is not None else ""
            units = _unit_numbers(parent) if not is_spec and parent else []
            for key in numbers:
                if family:
                    families[key].add(family)
                old = rows.get(key)
                if old is not None and (not active or old.get("is_active", old.get("status") == "active")):
                    continue
                kept = key == numbers[0]
                if is_spec:
                    fields = dict(product_id=product, family_key="", status="active" if active and kept else "deprecated",
                                  successor_spec_id=None if kept else numbers[0])
                else:
                    fields = dict(category=doc.get("item_group") or "", default_unit=doc.get("stock_uom") or "",
                                  default_unit_id=units[0] if units else None, is_active=int(active and kept))
                rows[key] = self._resource(table, doc, id=key, canonical_name=doc.get("item_name") or doc["name"], **fields)
        for key, found in families.items():
            if len(found) == 1:
                rows[key]["family_key"] = next(iter(found))
        return [rows[key] for key in sorted(rows)]

    def specs(self) -> list[dict[str, Any]]:
        return self._item_rows("product_specs")

    def materials(self) -> list[dict[str, Any]]:
        return self._item_rows("material_items")

    def table(self, table: str, number: int | None = None) -> list[dict[str, Any]]:
        """按单据约定的资源种类取数，整类查询仍供库存读口使用。"""
        key = ("resources", table, number)
        memo = self._memo
        if key not in memo:
            if table == "business_parties":
                rows = self.parties(number)
            elif table == "measurement_units":
                rows = self.units(number)
            elif table == "products":
                rows = self.products(number)
            elif table in ("product_specs", "material_items"):
                rows = self._item_rows(table, number)
            elif table == "business_contacts":
                rows = self.active_contacts()
            elif table == "business_party_identifiers":
                rows = self.active_identifiers()
            else:
                raise LookupError(f"没有这类主档：{table}")
            memo[key] = rows
        return memo[key]

    def _one_row(self, table: str, entity_id: object) -> dict[str, Any] | None:
        try:
            wanted = int(entity_id)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        return next((row for row in self.table(table, wanted) if row["id"] == wanted), None)

    # 别名以父档和子表行名为准。读时同一叫法只显示一次，移动、撤销时需命中全部原行。
    def _alias_owners(self, domain: str, *, number: int | None = None, names: Iterable[str] | None = None):
        if domain == "party":
            for kind, doc in self._party_docs(number):
                yield kind, doc, party_number(doc)
        elif domain == "unit":
            for doc in self._units(number).values():
                if numbers := _unit_numbers(doc):
                    yield "UOM", doc, numbers[0]
        elif domain in ("spec", "material"):
            for doc, numbers, _ in self._items(_ALIAS_TABLE[domain], number, names=names):
                yield "Item", doc, numbers[0]
        elif domain == PRODUCT_PURPOSE:
            for key, doc in self._product_groups(number):
                yield "Item Group", doc, key
            for key, doc in self._products(number):
                yield "BizHub Vocabulary", doc, key
        else:
            for kind, key, row in vocabulary_entries(self._documents("BizHub Vocabulary"), self._policy):
                if kind == domain:
                    yield "BizHub Vocabulary", row, key

    def _alias_children(self, domain: str, **scope: Any):
        # 全称既参与认名也单独显示；税号和单位代码、显示名只用于专门字段。
        excluded = {"party": ("tax_id",), "unit": UNIT_LABEL_ORIGINS}.get(domain, ())
        for doctype, doc, owner in self._alias_owners(domain, **scope):
            for child in doc.get("bizhub_aliases", ()):
                if child.get("origin") in excluded:
                    continue
                normalized = child.get("normalized_alias") or self._policy.normalize_alias(domain, child.get("alias") or "")
                if normalized:
                    yield doctype, doc["name"], owner, child, normalized

    def _aliases(self, domain: str, **scope: Any) -> list[dict[str, Any]]:
        rows = {}
        for _, _, owner, child, normalized in self._alias_children(domain, **scope):
            if (owner, normalized) in rows:
                continue
            numeric = isinstance(owner, int)
            rows[owner, normalized] = dict(
                id=native_id("BizHub Alias", domain, str(owner), normalized), entity_type=domain,
                entity_id=owner if numeric else None, entity_key=None if numeric else owner,
                alias_name=child.get("alias") or "", normalized_alias=normalized, source_scope="", alias_status="confirmed",
                origin=child.get("origin") or "", confidence=None, confirmed_at=child.get("confirmed_at"),
                created_at=child.get("creation") or "", evidence_json="{}", confirmed_by="")
        return sorted(rows.values(), key=lambda row: row["id"])

    def _domain_aliases(self, domain: str) -> list[dict[str, Any]]:
        memo = self._memo
        key = ("aliases", domain)
        if key not in memo:
            memo[key] = self._aliases(domain)
        return memo[key]

    def aliases(self, entity_type: str, statuses: Iterable[str]) -> list[dict[str, Any]]:
        return list(self._domain_aliases(entity_type)) if "confirmed" in statuses else []

    def alias_locations(self, alias: dict[str, Any]) -> list[tuple[str, str, str]]:
        domain, number = alias["entity_type"], alias.get("entity_id")
        key = number if number is not None else alias["entity_key"]
        return [(kind, name, child["name"])
                for kind, name, owner, child, normalized in self._alias_children(domain, number=number)
                if owner == key and normalized == alias["normalized_alias"]]

    def _linked_contacts(self, party_id: int | None):
        # Dynamic Link 必须同时匹配类型和档名，不能仅按同名客户或供应商串联。
        parties = {(kind, doc["name"]): party_number(doc) for kind, doc in self._party_docs(party_id)}
        if not parties:
            return
        if party_id is None:
            contacts = self._documents("Contact")
        else:
            memo = self._memo
            key = ("party_contacts", party_id)
            if key not in memo:
                links = self._wait(self._erp.list(
                    "Dynamic Link", parent="Contact", fields=["parent"],
                    filters=[["parenttype", "=", "Contact"], ["parentfield", "=", "links"],
                             ["link_doctype", "in", list(_PARTIES)],
                             ["link_name", "in", sorted({name for _, name in parties})]], live=True))
                memo[key] = self._names("Contact", (link["parent"] for link in links))
            contacts = memo[key]
        for name, doc in contacts.items():
            linked = sorted({parties[ref] for link in doc.get("links", ())
                             if (ref := (link.get("link_doctype"), link.get("link_name"))) in parties})
            source = str(doc.get("bizhub_source_key") or "")
            prefix = "opening:business_contacts:"
            suffix = source.removeprefix(prefix)
            opening_id = int(suffix) if source.startswith(prefix) and suffix.isdecimal() else None
            for index, owner in enumerate(linked):
                if party_id is None or owner == party_id:
                    key = (opening_id if index == 0 else None) or native_id("Contact", name, str(owner))
                    yield owner, key, doc

    def party_contacts(self, party_id: int | None) -> list[dict[str, Any]]:
        rows = []
        for owner, key, doc in self._linked_contacts(party_id):
            label = doc.get("full_name") or doc.get("first_name") or doc["name"]
            rows.append(self._resource(
                "business_contacts", doc, id=key, party_id=owner, contact_name=label,
                normalized_name=normalize_identity(label), contact_role=doc.get("designation") or "",
                email_domain=str(doc.get("email_id") or "").partition("@")[2].lower(), source="", status="active"))
        return sorted(rows, key=lambda row: row["id"])

    def active_contacts(self) -> list[dict[str, Any]]:
        return self.party_contacts(None)

    def contact_doc(self, party_id: int, contact_id: int) -> str | None:
        return next((doc["name"] for _, key, doc in self._linked_contacts(party_id) if key == contact_id), None)

    def _identities(self, party_id: int | None):
        for kind, doc in self._party_docs(party_id):
            owner = party_number(doc)
            if party_id is not None and owner != party_id:
                continue
            if tax := doc.get("tax_id"):
                yield owner, "tax_id", tax, {"field": (kind, doc["name"])}
            for child in doc.get("bizhub_aliases", ()):
                if child.get("origin") == "tax_id" and child.get("alias"):
                    yield owner, "tax_id", child["alias"], {"alias": (kind, doc["name"], child["name"])}
        for owner, _, doc in self._linked_contacts(party_id):
            if phone := doc.get("mobile_no"):
                yield owner, "phone", phone, {"contact": doc["name"]}

    def _identifier_rows(self, party_id: int | None):
        for owner, kind, value, location in self._identities(party_id):
            normalize = self._policy.normalize_phone if kind == "phone" else self._policy.normalize_identifier
            if normalized := normalize(value):
                yield owner, kind, value, normalized, location

    def identifier_sources(self, row: dict[str, Any]) -> list[dict[str, Any]]:
        return [location for _, kind, _, normalized, location in self._identifier_rows(int(row["party_id"]))
                if kind == row["identifier_type"] and normalized == row["normalized_value"]]

    def party_identifiers(self, party_id: int | None) -> list[dict[str, Any]]:
        rows = {}
        for owner, kind, value, normalized, _ in self._identifier_rows(party_id):
            key = native_id("identifier", str(owner), kind, normalized)
            rows.setdefault(key, dict(
                id=key, party_id=owner, identifier_type=kind, normalized_value=normalized, display_value=value,
                status="active", evidence_json="{}", source_kind="", source_ref="", evidence_hash="", confirmed_by="",
                confirmed_at=None, created_at="", updated_at=""))
        return [rows[key] for key in sorted(rows)]

    def active_identifiers(self) -> list[dict[str, Any]]:
        return self.party_identifiers(None)

    def ordered_name_group_members(self, name: str) -> list[dict[str, Any]]:
        """货品的规格家族直接指向词表单据名，成员编号仍供更正和写账核对。"""
        items = self._documents("Item", [["bizhub_spec_family", "=", name]])
        return [{"member_type": "spec", "member_id": spec_id, "member_key": None}
                for spec_id in sorted({number for item in items.values() for number in _spec_ids(item)})]

    def active_party_names(self) -> list[dict[str, Any]]:
        return [{"id": row["id"], "canonical_name": row["canonical_name"], "legal_name": row["legal_name"]}
                for row in self.parties() if row["status"] == "active"]

    def active_party_labels_with_role(self, role_key: str) -> list[Row]:
        with_role = {row["party_id"] for row in self.party_roles() if row["role_key"] == role_key}
        return _rows(("canonical_name",), (row for row in self.parties()
                                           if row["status"] == "active" and row["id"] in with_role))

    def party_canonical_name(self, party_id: int) -> Row | None:
        row = self._one_row("business_parties", party_id)
        return None if row is None else Row(("canonical_name",), (row["canonical_name"],))

    def party_role_keys(self, party_id: int) -> list[Row]:
        return _rows(("role_key",), (row for row in self.party_roles(int(party_id))
                                     if row["party_id"] == int(party_id)))

    def active_phone_party_ids(self, phones: set[str]) -> list[Row]:
        return _rows(("party_id",), (row for row in self.active_identifiers()
                                     if row["identifier_type"] == "phone" and row["status"] == "active"
                                     and row["normalized_value"] in phones))

    def active_name_groups(self) -> list[dict[str, Any]]:
        # 同一写法命中多组时，沿用原有的候选优先序。读写关联只按档名，不用排序值找档。
        groups = (row for row in self._name_values() if row["domain"] == "name_group" and row["status"] == "active")
        return sorted(groups, key=lambda row: native_id("BizHub Vocabulary", row["name"]))

    def standard_resource(self, table: str, resource_id: object) -> Row | None:
        row = self._one_row(table, resource_id)
        if row is None:
            return None
        columns = self._columns.get(table) or list(row)
        return Row(columns, [row.get(column) for column in columns])

    def selected_records(
        self,
        doctype: str,
        name: str,
        domains: Iterable[str],
        *,
        product_family: str = "",
    ) -> dict[str, Any]:
        """以已选档名核对，单据要求的编号随记录返回。无历史编号时不要再扫描全类反查。
        多个货品共用同一规格或物料时，仍按同一组原生档核对停用状态、代表名称及家族。
        当货品组未定唯一产品类且货品关联了多个产品类时，先筛在用产品类，再按调用方给定的产品族消歧。
        """
        if doctype not in (*_PARTIES, "Item", "UOM", "BizHub Vocabulary", "Item Group"):
            return {}
        doc = self._names(doctype, [name]).get(name)
        if doc is None:
            return {}
        selected = {}
        product_ids: list[int] = []
        product_candidates: list[dict[str, Any]] = []
        group = ""
        if doctype in _PARTIES:
            selected["party"] = party_number(doc)
        elif doctype == "UOM":
            if numbers := _unit_numbers(doc):
                selected["unit"] = numbers[0]
        elif doctype == "BizHub Vocabulary":
            for domain, key, _ in vocabulary_entries({name: doc}, self._policy):
                if domain == PRODUCT_PURPOSE:
                    selected["product"] = key
        elif doctype == "Item Group":
            if (key := int(doc.get("bizhub_product_id") or 0)) > 0:
                selected["product"] = key
        else:
            group = doc.get("item_group") or ""
            parent = self._names("Item Group", [group]).get(group, {})
            group_product = int(parent.get("bizhub_product_id") or 0)
            refs, product = item_identity(doc, group_product if group_product > 0 else None)
            product_ids = sorted(n for kind, n in refs if kind == "products")
            if product is None and len(product_ids) > 1:
                loaded = self.rows_by_ids("products", product_ids)
                product_candidates = [row for row in loaded if row.get("status") == "active"] or loaded
                if len(product_candidates) == 1:
                    product = int(product_candidates[0]["id"])
                elif product_family:
                    matched = [
                        row for row in product_candidates if str(row.get("product_family") or "") == product_family
                    ]
                    if len(matched) == 1:
                        product = int(matched[0]["id"])
            for table, domain in _ITEM_DOMAINS.items():
                if domain in ("spec", "material") and (numbers := [n for kind, n in refs if kind == table]):
                    selected[domain] = min(numbers)
            if product is not None:
                selected["product"] = product
        records: dict[str, Any] = {}
        for domain in domains:
            if domain == "item" and doctype == "Item":
                records["item"] = {
                    "name": doc["name"],
                    "item_name": doc.get("item_name") or doc["name"],
                    "item_group": group,
                    "status": _status(doc.get("disabled")),
                }
                continue
            if domain == "products" and doctype == "Item":
                if "product" in selected:
                    one = self.entity("products", selected["product"])
                    records["products"] = [one] if one is not None else []
                elif product_candidates:
                    records["products"] = product_candidates
                elif product_ids:
                    records["products"] = self.rows_by_ids("products", product_ids)
                continue
            if domain not in selected:
                continue
            table, number = _ALIAS_TABLE[domain], selected[domain]
            if is_native_id(number) and domain in ("party", "spec", "material"):
                self._memo[table, number] = name
            # 无此键表示货品从未指定这一类；有键但读不到表示关联在核对时失效，不能当成可选项略过。
            records[domain] = self.entity(table, number)
        return records

    def native_item_names(self, domain: str, entity_id: int) -> list[str]:
        """历史编号按子表查。无映射货品还须复核类别，不能把物料当规格（#4079/#4083）。"""
        table = {"spec": "product_specs", "material": "material_items"}.get(domain)
        if not table:
            return []
        return [doc["name"] for doc, numbers, _ in self._items(table, int(entity_id)) if int(entity_id) in numbers]

    def contact_party_status(self, contact_id: int) -> Row | None:
        row = next((row for row in self.active_contacts() if row["id"] == int(contact_id)), None)
        return None if row is None else Row(("party_id", "status"), (row["party_id"], row["status"]))

    def active_contact_email_domains(self, party_id: int) -> list[Row]:
        return _rows(("email_domain",), (row for row in self.active_contacts()
                                         if row["party_id"] == int(party_id) and row["status"] == "active"))

    # ---- 待确认名称＝原生待办（来源键 bos:master:candidate:<指纹>；开着＝待确认，关了＝驳回）

    def rejected_alias_candidate_id(self, domain: str, normalized_text: str, entity_id: int | str) -> Row | None:
        key = _candidate_key(domain, normalized_text, entity_id)
        found = self.candidate_todo(key)
        return Row(("id",), (native_id("ToDo", key),)) if found is not None and found["status"] != "Open" else None

    def _candidate_rows(self) -> list[dict[str, Any]]:
        key = ("candidate_rows",)
        memo = self._memo
        if key not in memo:
            todos = self._wait(self._erp.list("ToDo", fields=_TODO_FIELDS, order_by="creation desc",
                                              filters=[["bizhub_source_key", "like", "bos:master:candidate:%"]], live=True))
            by_type: dict[str, set[str]] = defaultdict(set)
            for todo in todos:
                if todo.get("reference_type") and todo.get("reference_name"):
                    by_type[todo["reference_type"]].add(todo["reference_name"])
            documents = {doctype: self._names(doctype, names) for doctype, names in by_type.items()
                         if doctype in _MASTER_FIELDS}
            memo[key] = [_candidate_row(todo, documents, self._policy) for todo in todos]
        return memo[key]

    def alias_candidates(self, status: str, domain: str | None, limit: int) -> list[dict[str, Any]]:
        rows = [row for row in self._candidate_rows() if row["status"] == status and (not domain or row["domain"] == domain)]
        return rows[:max(1, min(500, int(limit)))]

    def alias_candidate(self, candidate_id: int) -> dict[str, Any] | None:
        return next((row for row in self._candidate_rows() if row["id"] == int(candidate_id)), None)

    def alias_candidate_count(self, status: str, domain: str | None) -> int:
        return len([row for row in self._candidate_rows()
                    if row["status"] == status and (not domain or row["domain"] == domain)])

    def catalog_count(self, table: str) -> int:
        """主档条数（写入意图前后留痕用）：按原生档计数，不为数个数整份取。"""
        def count(doctype: str, filters: list) -> int:
            return len(self._wait(self._erp.list(doctype, fields=["name"], filters=filters, live=True)))

        if table == "business_parties":
            return sum(count(doctype, [["bizhub_party_id", ">", 0]]) for doctype in ("Customer", "Supplier"))
        if table == "business_party_identifiers":
            return (sum(count(doctype, [["tax_id", "is", "set"]]) for doctype in ("Customer", "Supplier"))
                    + count("Contact", [["mobile_no", "is", "set"]]))
        if table in ("material_items", "product_specs"):
            return len(self._wait(self._erp.list(
                "BizHub Master Ref", parent="Item", fields=["parent"],
                filters=[["parenttype", "=", "Item"], ["parentfield", "=", "bizhub_master_refs"], ["ref_table", "=", table]],
                live=True)))
        if table == "measurement_units":
            return count("UOM", [["bizhub_unit_id", ">", 0]])
        return len(self.table(table))

    def active_identifier_party(self, identifier_type: str, normalized_value: str) -> Row | None:
        row = next((row for row in self.active_identifiers()
                    if row["identifier_type"] == identifier_type and row["normalized_value"] == normalized_value), None)
        return None if row is None else Row(("party_id",), (row["party_id"],))

    def write_intent(self, key: str) -> None:
        # 全量历史站不另存写入意图（意图办完的结果就是主档本身）；重交时调用方先认到已建的主档，不再走意图。
        return None

    def party_role(self, party_id: int, role: str) -> Row | None:
        hit = any(row["party_id"] == int(party_id) and row["role_key"] == role
                  for row in self.party_roles(int(party_id)))
        return Row(("1",), (1,)) if hit else None

    def confirmed_unscoped_alias(self, domain: str, normalized_alias: str) -> dict[str, Any] | None:
        row = next((row for row in self._domain_aliases(domain) if row["normalized_alias"] == normalized_alias
                    and row["source_scope"] == "" and row["alias_status"] == "confirmed"), None)
        return None if row is None else {"id": row["id"], "entity_key": row["entity_key"], "evidence_json": row["evidence_json"]}

    def alias_evidence(self, alias_id: int) -> dict[str, Any] | None:
        for domain in (*_ALIAS_TABLE, *self._policy.name_types):
            row = next((row for row in self._domain_aliases(domain) if row["id"] == int(alias_id)), None)
            if row is not None:
                return {"evidence_json": row["evidence_json"]}
        return None

    def _name_values(self) -> list[dict[str, Any]]:
        memo = self._memo
        if "name_values" not in memo:
            values = []
            for domain, key, row in vocabulary_entries(self._documents("BizHub Vocabulary"), self._policy):
                declaration = self._policy.name_types.get(domain)
                if domain == PRODUCT_PURPOSE or declaration is None or declaration.table != "master_data_name_values":
                    continue
                label = row.get("display_name") or key
                attributes = {}
                if domain == "name_group":
                    purpose = row["purpose"]
                    attributes = {"member_type": self._policy.erpnext_vocabulary_groups[purpose], "purpose": purpose}
                values.append(dict(
                    name=row["name"], domain=domain, value_key=key, canonical_name=label,
                    normalized_name=self._policy.normalize_alias(domain, label), owner=declaration.owner,
                    status=_status(row.get("disabled")), attributes_json=json.dumps(attributes, ensure_ascii=False, sort_keys=True)))
            memo["name_values"] = values
        return memo["name_values"]

    def name_catalog_rows(self, domain: str, declaration: NameType) -> list[Row]:
        columns = (declaration.key_column, declaration.label_column, declaration.status_column)
        if declaration.table == "master_data_name_values":
            rows = (row for row in self._name_values() if row["domain"] == domain)
        elif declaration.table == "locations":
            rows = ({"key": name, "display_name": row.get("warehouse_name") or name, "status": _status(row.get("disabled"))}
                    for name, row in self._documents("Warehouse").items() if not _flag(row.get("is_group")))
        else:
            rows = self.table(declaration.table)
        return _rows(columns, rows)

    # ------------------------------------------------------------------ 企业规则要的几问

    def tax_invoices(self, direction: str, legal_name: str) -> list[tuple[int, str]]:
        """补登税号只核对同方向、同全称且未取消的票。证据回执仍用原编号。"""
        key = ("invoices", direction, legal_name)
        memo = self._memo
        if key not in memo:
            filters = [["docstatus", "!=", 2], ["direction", "=", direction]]
            if legal_name:
                filters.append(["party_name", "=", legal_name])
            rows = self._wait(self._erp.list(
                "VAT Invoice", fields=["name", "direction", "party_name", "party_tax_id"],
                filters=filters,
                order_by="name asc", live=True))
            memo[key] = [(native_id("VAT Invoice", row["name"]), row.get("party_tax_id") or "") for row in rows
                         if row.get("direction") == direction and (row.get("party_name") or "") == legal_name]
        return memo[key]

    def entity(self, table: str, entity_id: int) -> dict[str, Any] | None:
        row = self._one_row(table, entity_id)
        return None if row is None else dict(row)

    def rows_by_ids(self, table: str, ids: Iterable[int]) -> list[dict[str, Any]]:
        wanted = sorted({int(value) for value in ids})
        if len(wanted) <= _FEW:   # 几个编号：每个按条件问那一两张原生档
            return [dict(row) for value in wanted if (row := self._one_row(table, value)) is not None]
        chosen = set(wanted)
        return [dict(row) for row in self.table(table) if row.get("id") in chosen]

    def active_products_of(self, product_family: str, crystal_type: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self.products() if row.get("product_family") == product_family
                and row.get("crystal_type") == crystal_type and row["status"] == "active"]

    def active_units_with_code(self, code: str) -> list[dict[str, Any]]:
        return sorted((dict(row) for row in self.units()
                       if row["canonical_code"] == code and row["status"] == "active"), key=lambda row: row["id"])

    def active_spec_ids_in_family(self, family_key: str, product_id: int) -> list[int]:
        return [int(row["id"]) for row in self.specs() if row["family_key"] == family_key
                and row["product_id"] == int(product_id) and row["status"] == "active"]

    def entity_aliases(self, entity_type: str, entity_id: int) -> list[dict[str, Any]]:
        return sorted((dict(row) for row in self._domain_aliases(entity_type) if row["entity_id"] == int(entity_id)),
                      key=lambda row: row["id"])

    def active_name_group_memberships(self, member_type: str) -> list[dict[str, Any]]:
        if member_type != "spec":
            return []
        by_group: dict[str, set[int]] = defaultdict(set)
        for item in self._documents("Item").values():
            if group := item.get("bizhub_spec_family"):
                by_group[group].update(_spec_ids(item))
        return [{"member_id": number, "value_key": group["value_key"], "canonical_name": group["canonical_name"],
                 "attributes": json.loads(group["attributes_json"])}
                for group in self.active_name_groups() for number in sorted(by_group.get(group["name"], ()))]

    def active_parties_with_role(self, role_key: str) -> list[dict[str, Any]]:
        with_role = {row["party_id"] for row in self.party_roles() if row["role_key"] == role_key}
        return [{"id": row["id"], "canonical_name": row["canonical_name"]} for row in self.parties()
                if row["status"] == "active" and row["id"] in with_role]


    # ------------------------------------------------------------------ 写原语查重、认现状

    def aliases_named(self, entity_type: str, normalized: str) -> list[dict[str, Any]]:
        if entity_type in ("spec", "material"):
            rows = self._wait(self._erp.list(
                "BizHub Alias", parent="Item", fields=["parent"],
                filters=[["parenttype", "=", "Item"], ["parentfield", "=", "bizhub_aliases"],
                         ["normalized_alias", "=", normalized]], live=True))
            found = self._aliases(entity_type, names=[row["parent"] for row in rows])
        else:
            found = self._domain_aliases(entity_type)
        return [dict(row) for row in found if row["normalized_alias"] == normalized]

    def alias(self, alias_id: int) -> dict[str, Any] | None:
        for domain in ("party", "unit", "product", *self._policy.name_types, "spec", "material"):
            row = next((row for row in self._domain_aliases(domain) if row["id"] == int(alias_id)), None)
            if row is not None:
                return dict(row)
        return None

    def contact(self, contact_id: int) -> dict[str, Any] | None:
        row = next((row for row in self.active_contacts() if row["id"] == int(contact_id)), None)
        return None if row is None else dict(row)

    def identifier(self, identifier_id: int) -> dict[str, Any] | None:
        row = next((row for row in self.active_identifiers() if row["id"] == int(identifier_id)), None)
        return None if row is None else dict(row)

    def identifier_with_value(self, identifier_type: str, normalized_value: str) -> dict[str, Any] | None:
        row = next((row for row in self.active_identifiers()
                    if row["identifier_type"] == identifier_type and row["normalized_value"] == normalized_value), None)
        return None if row is None else dict(row)

    def name_value(self, domain: str, value_key: str) -> dict[str, Any] | None:
        row = next((row for row in self._name_values()
                    if row["domain"] == domain and row["value_key"] == value_key), None)
        return None if row is None else dict(row)

    def name_value_named(self, domain: str, normalized_name: str, other_than: str) -> bool:
        return any(row["domain"] == domain and row["normalized_name"] == normalized_name and row["value_key"] != other_than
                   for row in self._name_values())

    def proposal_candidate(self, domain: str, normalized_text: str, source_key: str, entity_id: int | str,
                           source_scope: str) -> dict[str, Any] | None:
        found = self.candidate_todo(_candidate_key(domain, normalized_text, entity_id))
        if found is None:
            return None
        return {"suggested_entity_id": entity_id if isinstance(entity_id, int) else None,
                "suggested_entity_key": entity_id if isinstance(entity_id, str) else None, "source_scope": source_scope}

    def canonical_names(self, table: str) -> list[str]:
        if table in ("product_specs", "material_items"):
            # 只取名字：按老主档编号子表认是哪一类货品，不连带取货品组、单位、叫法。
            rows = self._wait(self._erp.list("Item", fields=["name", "item_name"],
                                             filters=[["BizHub Master Ref", "ref_table", "=", table]], live=True))
            return sorted({row.get("item_name") or row["name"] for row in rows})
        return [row["canonical_name"] for row in self.table(table)]

    def standard_state(self, tables: Iterable[str]) -> None:
        # 不为一个预览口令整份取主档：执行时照计划重算一遍、和预览不一致就拒收，这一道还在。
        return None

    # ------------------------------------------------------------------ 原生写口认档用的（见 erpnext_commands）

    def counters(self) -> dict[str, int]:
        found = self._wait(self._erp.read_method("bizhub_erp.master_apply.counters"))
        if not isinstance(found, dict):
            raise LookupError("主档编号计数器没读到")
        return found

    def vocabulary_name(self, domain: str, key: Any) -> str | None:
        if domain == PRODUCT_PURPOSE:
            if not str(key).isdecimal():
                return None
            key = int(key)
        memo = self._memo
        if "vocabulary_names" not in memo:
            memo["vocabulary_names"] = {(kind, value): row["name"] for kind, value, row in
                                        vocabulary_entries(self._documents("BizHub Vocabulary"), self._policy)}
        return memo["vocabulary_names"].get((domain, key))

    def vocabulary_active(self, name: str) -> bool:
        row = self._documents("BizHub Vocabulary").get(name)
        return row is not None and row.get("disabled") in (None, "", 0, "0")

    def alias_children(self, doctype: str, name: str) -> list[dict[str, Any]]:
        """一张原生档的叫法子表行（行名、写法、归一写法、来源）。"""
        return list((self._names(doctype, [name]).get(name) or {}).get("bizhub_aliases", ()))

    def item_exists(self, code: str) -> bool:
        return bool(self._names("Item", [code]))

    def item_spec_family(self, item: str) -> str:
        return str((self._names("Item", [item]).get(item) or {}).get("bizhub_spec_family") or "")

    def candidate_todo(self, source_key: str) -> dict[str, Any] | None:
        """这条待确认名称的原生待办（任何状态）。"""
        rows = self._wait(self._erp.list("ToDo", fields=_TODO_FIELDS, filters=[["bizhub_source_key", "=", source_key]],
                                         live=True))
        return rows[0] if rows else None


_ALIAS_TABLE = {"party": "business_parties", "unit": "measurement_units", "product": "products",
                "spec": "product_specs", "material": "material_items"}
_TODO_FIELDS = ["name", "status", "description", "reference_type", "reference_name", "bizhub_source_key",
                "bizhub_todo_key", "creation", "modified"]


def _candidate_key(domain: str, normalized_text: str, entity: Any) -> str:
    from backend.kernel.runtime.public import alias_candidate_fingerprint, alias_candidate_source_key

    return alias_candidate_source_key(alias_candidate_fingerprint(
        {"domain": domain, "normalized_text": normalized_text,
         "suggested_entity_id": entity if isinstance(entity, int) else None,
         "suggested_entity_key": entity if isinstance(entity, str) else None}))


_CANDIDATE_LINES = {"对象": "raw_text", "建议主档": "suggested_canonical_name", "来源": "source_key"}


def _candidate_row(todo: dict[str, Any], documents: dict[str, dict[str, dict[str, Any]]],
                   policy: MasterDataPolicy) -> dict[str, Any]:
    """一张待确认名称待办 → 统一口径的待确认名称（对象、建议主档、来源从待办正文读，所指主档从待办挂的单据认）。"""
    from html import unescape

    found = {"raw_text": "", "suggested_canonical_name": "", "source_key": ""}
    for line in unescape(str(todo.get("description") or "")).replace("<br>", "\n").replace("</p>", "\n").split("\n"):
        label, separator, value = line.replace("<p>", "").strip().partition("：")
        if separator and label in _CANDIDATE_LINES and not found[_CANDIDATE_LINES[label]]:
            found[_CANDIDATE_LINES[label]] = value.strip()
    doctype, name = todo.get("reference_type") or "", todo.get("reference_name") or ""
    doc = documents.get(doctype, {}).get(name) or {}
    domain, entity_id, entity_key = "", None, None
    if doctype in ("Customer", "Supplier") and doc:
        domain, entity_id = "party", int(doc.get("bizhub_party_id") or 0) or native_id("business_parties", name)
    elif doctype == "UOM" and int(doc.get("bizhub_unit_id") or 0) > 0:
        domain, entity_id = "unit", int(doc["bizhub_unit_id"])
    elif doctype == "Item Group" and int(doc.get("bizhub_product_id") or 0) > 0:
        domain, entity_id = "product", int(doc["bizhub_product_id"])
    elif doctype == "Item":
        refs = sorted((ref.get("ref_table"), int(ref.get("ref_id") or 0)) for ref in doc.get("bizhub_master_refs", ())
                      if ref.get("ref_table") in ("product_specs", "material_items") and ref.get("ref_id"))
        if refs:
            domain, entity_id = ("spec" if refs[0][0] == "product_specs" else "material"), refs[0][1]
    elif doctype == "BizHub Vocabulary" and doc:
        purpose, key = str(doc.get("purpose") or ""), str(doc.get("value_key") or "")
        if purpose == PRODUCT_PURPOSE and key.isdecimal():
            domain, entity_id = "product", int(key)
        else:
            domain, entity_key = _vocabulary_domain(purpose, policy), key
    return {
        "id": native_id("ToDo", str(todo.get("bizhub_source_key") or todo["name"])), "domain": domain,
        "raw_text": found["raw_text"], "normalized_text": normalize_identity(found["raw_text"]),
        "suggested_entity_type": domain, "suggested_entity_id": entity_id, "suggested_entity_key": entity_key,
        "suggested_canonical_name": found["suggested_canonical_name"], "business_role": "", "source_kind": "",
        "source_id": None, "source_key": found["source_key"], "source_scope": "", "agent_name": "", "confidence": None,
        "strong_anchors_json": "[]", "evidence_json": "{}",
        "status": "candidate" if todo.get("status") == "Open" else "rejected", "reviewed_by": "", "reviewed_at": None,
        "review_note": "", "created_at": todo.get("creation"), "updated_at": todo.get("modified"), "_todo": todo,
    }


def _spec_ids(item: dict) -> set[int]:
    """已有其他映射的货品不补规格号。无映射的组员按原生档名认规格。"""
    refs = [ref for ref in item.get("bizhub_master_refs", ()) if ref.get("ref_id")]
    if not refs:
        return {native_id("product_specs", item["name"])}
    return {int(ref["ref_id"]) for ref in refs if ref.get("ref_table") == "product_specs"}


class NoMasterTables:
    """交给读写主档那段程序的“连接”：主档在 ERPNext、经取数口读写，这里什么都不让读写，老库文件也不打开；
    直接写 SQL 的一律报错，要改走取数口（漏改的地方大声报错，不会悄悄读到冻结的老表）。"""

    def execute(self, sql: str, parameters: Iterable[Any] = ()):
        raise sqlite3.OperationalError(f"主档在 ERPNext，没有老库可读写，请改用主档取数口（{sql.split()[0:6]}）")

    def close(self) -> None:
        return None


__all__ = ["ErpnextNativeSource", "NoMasterTables", "Row"]
