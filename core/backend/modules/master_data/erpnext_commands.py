"""全量历史站的主档写口：每一处主档写入在要落库的那一刻直接生成 ERPNext 原生动作，收成一批，一次交扩展包现成的
主档写口（``bizhub_erp.master_apply``：取号、带来源键建档、子表行、原生改名合并；改栏用 ``set``，处理经过用 ``comment``）。

所有者 11-27 批“直接拆桥”、总管 11-27 定：不再“整份取主档 → 拼可写内存库 → 老写法跑 → 整库比对 → 翻译 → 写后整份重取”。
- 写原语照旧做判断（读经取数口按条件问 ERPNext，见 ``erpnext_source``），到写的那一步不写 SQL，改调这里对应的方法；
  每个方法的落法搬自 11-25 回放 17 类零差别的那套翻译规则（往来方放哪组、现结、全称叫法行、税号栏／税号叫法行、
  原生改名合并带老编号、单位代码叫法行、产品类词表单据、规格／耗材货品编码、规格家族栏、待确认名称待办）。
- 读口永远读不到本批没交的改动。同一批里新建的档，后面的动作按请求内引用 ``$来源键`` 接着用（补角色、加叫法、填税号
  直接并进建档动作）；本批改过名的档，后面的动作按新名办。
- 写后只回读这一批动到的那几张档（按单据名取），逐条核：建档在、栏值对、子表行加上了／删掉了、改名到了。

没有原生落点的照旧不存（总管 11-27 定）：叫法的来源证据、学习次数、确认人；解析记录；写入意图。叫法改成“有歧义”＝删行，
另记一条评论。规矩上拒收的照旧拒收：删往来方角色、改单位换算系数、改产品族、规格设继任、库位改动。
"""

from __future__ import annotations

from contextvars import ContextVar
from datetime import date
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping

from .contracts import PRODUCT_PURPOSE, is_native_id, native_id
from .public import MasterDataError

if TYPE_CHECKING:
    from .erpnext_source import ErpnextNativeSource
    from .policy import MasterDataPolicy

KEY = "bos:master"
# 主档编号只由原生计数器发（扩展包 master_apply.SERIES）。
SERIES = {
    "business_parties": "bizhub_party_id", "measurement_units": "bizhub_unit_id", "products": "bizhub_products",
    "product_specs": "bizhub_product_specs", "material_items": "bizhub_material_items",
}
_HOLDERS = {
    "business_parties": [{"doctype": "Customer"}, {"doctype": "Supplier"}],
    "measurement_units": [{"doctype": "UOM", "ref_table": "measurement_units"}],
    "products": [{"doctype": "BizHub Vocabulary", "purpose": "product"}, {"doctype": "Item Group"}],
    "product_specs": [{"doctype": "Item", "ref_table": "product_specs"}],
    "material_items": [{"doctype": "Item", "ref_table": "material_items"}],
}
ALIAS_TABLES = {"party": "business_parties", "unit": "measurement_units", "product": "products",
                "spec": "product_specs", "material": "material_items"}
_TAX_TYPES = ("tax_id", "unified_social_credit_code")
MANAGEMENT_REVIEW_ORIGIN = "management_review"

_WRITER: ContextVar["NativeMasterWriter | None"] = ContextVar("master_data_native_writer", default=None)


def native_writer() -> "NativeMasterWriter | None":
    """本次主档写入收原生动作的写口；不在 ``run_standard_write`` 里（只读、演示包）是 None。"""
    return _WRITER.get()


def required_writer() -> "NativeMasterWriter":
    """主档写原语的唯一落点：老库表一行不写，没在原生写口里跑就报错停下。"""
    writer = _WRITER.get()
    if writer is None:
        raise MasterDataError("master_data_erpnext_writer_missing", "主档写入只交 ERPNext 原生写口（经 run_standard_write）")
    return writer


def refuse(what: str) -> MasterDataError:
    return MasterDataError("master_data_erpnext_write_unsupported", what)


class NativeMasterWriter:
    """一次主档写入的一批原生动作。方法名对应写原语里那一处物理写。"""

    def __init__(self, source: "ErpnextNativeSource", policy: "MasterDataPolicy"):
        self.source, self.policy = source, policy
        self.actions: list[dict[str, Any]] = []
        self.created: dict[tuple[str, int], dict[str, str]] = {}   # 本批新建的档：(表, 编号) → {单据类型: $引用}
        self.new_parties: dict[int, dict[str, Any]] = {}
        self.vocabulary_made: dict[tuple[str, Any], str] = {}
        self.renamed: dict[tuple[str, str], str] = {}
        self.retired: set[int] = set()   # 本批里已停用的叫法（之后改指也不再挂到新目标上）
        self.numbered_parties: dict[int, int] = {}   # 本批认领了正式编号的原生往来方：按档名给的编号 → 正式编号
        self._next: dict[str, int] = {}
        groups: dict[str, dict[str, str]] = {}
        for doctype, mapping in policy.erpnext_group_roles.items():
            for group, role in mapping.items():
                groups.setdefault(role, {})[doctype] = group
        self.group_roles = groups

    # ------------------------------------------------------------ 一批的收放
    def checkpoint(self) -> int:
        return len(self.actions)

    def rollback(self, mark: int) -> None:
        """撤回这一步收的动作（同老写法的保存点：撞了只跳过这一条）。只撤动作，本批新建登记随之作废。"""
        del self.actions[mark:]
        refs = {action.get("ref") for action in self.actions if action["op"] == "master_insert"}
        self.created = {key: {doctype: ref for doctype, ref in docs.items() if not ref.startswith("$") or ref[1:] in refs}
                        for key, docs in self.created.items()}

    def wrote_since(self, mark: int) -> bool:
        return any(action["op"] != "comment" for action in self.actions[mark:])

    def add(self, action: dict[str, Any]) -> None:
        """本批新建的档（``$引用``）上的改栏、加子表行直接并进建档动作；本批改过名的档按新名办。"""
        name = action.get("name")
        if action["op"] == "master_rename":
            self.renamed[(action["doctype"], name)] = action["new_name"]
        elif (action.get("doctype"), name) in self.renamed:
            action = {**action, "name": self.renamed[(action["doctype"], name)]}
            name = action["name"]
        if action["op"] in ("set", "master_rows") and isinstance(name, str) and name.startswith("$"):
            insert = next((item for item in self.actions
                           if item["op"] == "master_insert" and item.get("ref") == name[1:]), None)
            if insert is None:
                raise refuse(f"请求内引用 {name} 找不到建档动作")
            doc = insert["doc"]
            if action["op"] == "set":
                doc.update(action["values"])
                return
            if action.get("remove"):
                raise refuse("新建的档上删子表行")
            children = doc.setdefault(action["table"], [])
            match = action.get("match") or []
            children.extend(row for row in action["add"]
                            if not any(all(str(child.get(f) or "") == str(row.get(f) or "") for f in match)
                                       for child in children))
            return
        self.actions.append(action)

    def rows(self, doctype: str, name: str, table: str, *, add: Iterable[dict] = (), remove: Iterable[str] = (),
             match: tuple[str, ...] = ("normalized_alias", "origin")) -> None:
        add, remove = list(add), [item for item in remove if item]
        if add or remove:
            self.add({"op": "master_rows", "doctype": doctype, "name": name, "table": table,
                      "add": add, "remove": remove, "match": list(match)})

    def allocate(self, table: str) -> int:
        """新号：按原生计数器接着排（一批里第一次要号时读一次计数器），写口按“应得几号”核。"""
        series = SERIES[table]
        if series not in self._next:
            self._next[series] = int(self.source.counters()[series])
        self._next[series] += 1
        number = self._next[series]
        self.add({"op": "master_allocate", "series": series, "expect": number, "holders": _HOLDERS[table]})
        return number

    # ------------------------------------------------------------ 认档（已有的按条件问 ERPNext，本批新建的用 $引用）
    def docs(self, table: str, ident: int) -> dict[str, Any]:
        found = self.source.document_names(table, int(ident))
        for doctype, ref in self.created.get((table, int(ident)), {}).items():
            if doctype == "Item":
                found["Item"] = [*found.get("Item", []), ref]
            else:
                found.setdefault(doctype, ref)
        return found

    def party_docs(self, party_id: int) -> list[tuple[str, str]]:
        docs = self.docs("business_parties", party_id)
        # 本批里已改过名的档按新名（联系人链接这类写在建档内容里的引用不会被改名动作带过去）。
        return [(doctype, self.renamed.get((doctype, docs[doctype]), docs[doctype]))
                for doctype in ("Customer", "Supplier") if docs.get(doctype)]

    def entity_docs(self, domain: str, entity_id: int) -> list[tuple[str, str]]:
        if domain == "party":
            return self.party_docs(entity_id)
        table = ALIAS_TABLES.get(domain)
        if table is None:
            raise refuse(f"{domain} 的叫法要按词表稳定键挂")
        docs = self.docs(table, entity_id)
        if domain == "unit":
            return [("UOM", docs["UOM"])] if docs.get("UOM") else []
        if domain == "product":
            for doctype in ("BizHub Vocabulary", "Item Group"):
                if docs.get(doctype):
                    return [(doctype, docs[doctype])]
            return []
        return [("Item", name) for name in docs.get("Item", [])]

    def _items(self, table: str, ident: int) -> list[str]:
        names = self.docs(table, ident).get("Item", [])
        if not names:
            raise refuse(f"{table} {ident} 在 ERPNext 上没有对应货品")
        return names

    def alias_row(self, domain: str, text: str, origin: str, normalized: str | None = None,
                  confirmed_at: Any = None) -> dict[str, Any]:
        return {"alias": str(text)[:240], "normalized_alias": normalized or self.policy.normalize_alias(domain, text),
                "origin": origin or "", "confirmed_at": confirmed_at or None}

    def origin_children(self, doctype: str, name: str, origin: str) -> list[str]:
        return [row["name"] for row in self.source.alias_children(doctype, name) if row.get("origin") == origin]

    def origin_rows(self, docs: Iterable[tuple[str, ...]], origin: str, value: str | None,
                    label: str | None, domain: str) -> None:
        """全称、单位代码、显示名这类“专门列”：去掉这一种来源的旧行，值和原生名不同才记一行。"""
        for doctype, name, *known in docs:
            original = known[0] if known else name
            existing = [] if str(name).startswith("$") else self.origin_children(doctype, original, origin)
            wanted = [self.alias_row(domain, value, origin)] if value and value != label else []
            if wanted:
                # 已有同一行（同归一写法、同来源）的留着不动：先删后加会把要留的那一行删掉（写口“已有就不加”）。
                same = {child["name"] for child in self.source.alias_children(doctype, original)
                        if child.get("origin") == origin and child.get("normalized_alias") == wanted[0]["normalized_alias"]}
                if same & set(existing):
                    existing, wanted = [child for child in existing if child not in same], []
            self.rows(doctype, name, "bizhub_aliases", add=wanted, remove=existing)

    # ------------------------------------------------------------ 往来方
    def placement(self, roles: Iterable[str], party_id: int) -> dict[str, dict[str, Any]]:
        """老角色 → 原生客户／供应商和它们的组、现结栏（企业参数口 erpnext_group_roles）。"""
        docs: dict[str, dict[str, Any]] = {}
        for role in sorted(set(roles)):
            if role in ("customer", "supplier"):
                docs.setdefault(role.title(), {})
            elif role == self.policy.erpnext_cash_settlement_role and role:
                docs.setdefault("Customer", {})["bizhub_cash_settlement"] = 1
            elif role in self.group_roles:
                for doctype, group in self.group_roles[role].items():
                    fields = docs.setdefault(doctype, {})
                    field = f"{doctype.lower()}_group"
                    if fields.get(field) not in (None, group):
                        raise refuse(f"往来方 {party_id} 同时要放进两个{doctype}组：{fields[field]}、{group}")
                    fields[field] = group
            else:
                raise refuse(f"往来方角色 {role} 在 ERPNext 上没有对应的客户／供应商设置")
        if not docs:
            raise refuse(f"往来方 {party_id} 没有客户或供应商角色")
        return docs

    def _party_doc(self, doctype: str, party_id: int, canonical: str, legal: str, fields: Mapping[str, Any],
                   tax: str = "") -> str:
        base = doctype.lower()
        doc = {f"{base}_name": canonical, "bizhub_party_id": party_id,
               "bizhub_source_key": f"{KEY}:business_parties:{party_id}:{base}", **fields}
        if doctype == "Customer":
            doc.setdefault("customer_type", "Company")
        if legal and legal != canonical:
            doc["bizhub_aliases"] = [self.alias_row("party", legal, "legal_name")]
        if tax:
            doc["tax_id"] = tax
        ref = f"party{party_id}{base}"
        self.add({"op": "master_insert", "ref": ref, "doctype": doctype, "doc": doc})
        self.created.setdefault(("business_parties", party_id), {})[doctype] = f"${ref}"
        return f"${ref}"

    def numbered(self, party_id: int) -> int:
        """要写进编号栏（客户／供应商的往来方编号、老主档编号子表）的往来方编号。

        没编号的原生客户、供应商在投影里是按档名给的编号（``native_party_id``，#3898），不是正式编号，写不进整数栏：
        第一次要落编号时先按原生计数器发一个正式编号，挂到它现有的客户、供应商档上（和新建往来方同一个取号口）。"""
        party_id = int(party_id)
        if not is_native_id(party_id):
            return party_id
        if party_id not in self.numbered_parties:
            number = self.allocate("business_parties")
            for doctype, name in self.party_docs(party_id):
                self.add({"op": "set", "doctype": doctype, "name": name, "values": {"bizhub_party_id": number}})
            self.numbered_parties[party_id] = number
        return self.numbered_parties[party_id]

    def create_party(self, *, canonical_name: str, legal_name: str, roles: Iterable[str]) -> int:
        roles = [role for role in dict.fromkeys(str(item).strip() for item in roles) if role]
        party_id = self.allocate("business_parties")
        for doctype, fields in self.placement(roles, party_id).items():
            self._party_doc(doctype, party_id, canonical_name, legal_name, fields)
        self.new_parties[party_id] = {"canonical_name": canonical_name, "legal_name": legal_name, "roles": set(roles)}
        return party_id

    def main_tax_id(self, party_id: int) -> str:
        for ident in self.source.party_identifiers(party_id):
            if ident["identifier_type"] == "tax_id" and any(
                    "field" in source for source in self.source.identifier_sources(ident)):
                return str(ident["display_value"])
        return ""

    def ensure_role(self, party_id: int, role_key: str) -> None:
        """补一个角色：改组／现结，或补建另一边的档（主税号、全称照已有那份带过来）；本批新建的直接并进建档。"""
        party_id = int(party_id)
        new = self.new_parties.get(party_id)
        if new is not None:
            held, party = set(new["roles"]), {"canonical_name": new["canonical_name"], "legal_name": new["legal_name"]}
            new["roles"].add(role_key)
        else:
            held = {row[0] for row in self.source.party_role_keys(party_id)}
            party = self.source.entity("business_parties", party_id)
            if party is None:
                raise refuse(f"往来方 {party_id} 在 ERPNext 上找不到")
        docs = dict(self.party_docs(party_id))
        for doctype, fields in self.placement({role_key}, party_id).items():
            group_field = f"{doctype.lower()}_group"
            clash = {role for role in held if self.group_roles.get(role, {}).get(doctype)
                     and self.group_roles[role][doctype] != fields.get(group_field)} if group_field in fields else set()
            if clash:
                raise refuse(f"往来方 {party_id} 已在{doctype}组 {sorted(clash)}，ERPNext 一家只能在一个组里")
            if doctype in docs:
                if fields:
                    self.add({"op": "set", "doctype": doctype, "name": docs[doctype], "values": dict(fields)})
                continue
            legal = party.get("legal_name") or ""
            ref = self._party_doc(doctype, self.numbered(party_id), party["canonical_name"],
                                  legal if legal != party["canonical_name"] else "",
                                  fields, "" if new is not None else self.main_tax_id(party_id))
            # 认领了正式编号的原生往来方：本批后面的动作仍按原来的编号认档，新建的这张也挂到原来的编号下。
            self.created.setdefault(("business_parties", party_id), {}).setdefault(doctype, ref)

    def update_party_names(self, party_id: int, old: Mapping[str, Any], *, canonical_name: str, legal_name: str) -> None:
        """改名、改全称：销售、采购按名字认客户、供应商，原生改名（单据链接随之更新），再改显示名和全称叫法行。"""
        party_id = int(party_id)
        docs: list[tuple[str, ...]] = list(self.party_docs(party_id))
        if canonical_name != old["canonical_name"]:
            renamed = []
            for doctype, name in docs:
                if name != canonical_name:
                    self.add({"op": "master_rename", "doctype": doctype, "name": name, "new_name": canonical_name})
                self.add({"op": "set", "doctype": doctype, "name": canonical_name,
                          "values": {f"{doctype.lower()}_name": canonical_name}})
                renamed.append((doctype, canonical_name, name))
            docs = renamed
        if legal_name != old.get("legal_name") or canonical_name != old["canonical_name"]:
            self.origin_rows(docs, "legal_name", legal_name, canonical_name, "party")

    def merge_party(self, plan: Mapping[str, Any], *, reviewer: str, review_note: str) -> None:
        """往来方合并（总管 11-25 定 E）：原生合并客户、供应商（单据和联系人的链接随之迁到继任那家），被并掉的老编号连同
        它以前并进来的老编号挂进继任那家的老主档编号子表；叫法挪到继任那家；补角色；要记旧名就记成继任的叫法。"""
        source, target = int(plan["source"]["id"]), int(plan["target"]["id"])
        target_name = plan["target"]["canonical_name"]
        target_docs = dict(self.party_docs(target))
        source_docs = self.party_docs(source)
        # 合并按档名办；把已有的正式号连同历史来源一起带过去，不得保存未发号档的临时引用。
        carried = [{"ref_table": "business_parties", "ref_id": ref_id}
                   for ref_id in (source, *self.source.merged_numbers(source)) if not is_native_id(ref_id)]
        main_tax = self.main_tax_id(target)
        brought = set()
        for doctype, name in source_docs:
            kept = target_docs.get(doctype)
            if kept:
                self.add({"op": "master_rename", "doctype": doctype, "name": name, "new_name": kept, "merge": True})
            else:
                # 继任那家原来没有这一边的档：把并掉那家的档改名过去当继任那家的，编号改成继任的。
                kept = target_name
                brought.add(doctype)
                self.add({"op": "master_rename", "doctype": doctype, "name": name, "new_name": kept})
                self.add({"op": "set", "doctype": doctype, "name": kept,
                          "values": {"bizhub_party_id": self.numbered(target), "tax_id": main_tax}})
                self.rows(doctype, kept, "bizhub_aliases",
                          remove=self.origin_children(doctype, name, "tax_id"))
            self.rows(doctype, kept, "bizhub_master_refs", add=carried, match=("ref_table", "ref_id"))
        for doctype, name in target_docs.items():
            if not any(doctype == d for d, _ in source_docs):
                self.rows(doctype, name, "bizhub_master_refs", add=carried, match=("ref_table", "ref_id"))
        # 叫法：挪过去的挂到继任原有的档（并掉那家的档并进去后它自己的叫法行随档没了）。
        moving = {int(move["id"]) for move in plan["alias_moves"] if move["action"] == "move"}
        moved = [self.alias_row("party", alias["alias_name"], alias.get("origin") or "", alias["normalized_alias"],
                                alias.get("confirmed_at"))
                 for alias in self.source.entity_aliases("party", source)
                 if int(alias["id"]) in moving and alias["alias_status"] == "confirmed"]
        if plan["remember_source_as_alias"]:
            moved.append(self.alias_row("party", plan["source"]["canonical_name"], f"party_merge:{source}->{target}"))
        own = {self.policy.normalize_alias("party", target_name)}
        moved = [row for row in moved if row["normalized_alias"] not in own]
        for doctype, name in target_docs.items():
            self.rows(doctype, name, "bizhub_aliases", add=moved, match=("normalized_alias",))
        # 补角色：并过来那一边带着原来的组和设置；ERPNext 一家只能在一个组里，组冲突时留继任那家原来的组。
        held = {row[0] for row in self.source.party_role_keys(target)}
        for role in plan["roles_added"]:
            for doctype, fields in self.placement({role}, target).items():
                if doctype in brought:
                    continue
                group_field = f"{doctype.lower()}_group"
                if group_field in fields and any(self.group_roles.get(r, {}).get(doctype) not in (None, fields[group_field])
                                                 for r in held):
                    continue
                if doctype in target_docs:
                    if fields:
                        self.add({"op": "set", "doctype": doctype, "name": target_docs[doctype], "values": dict(fields)})
                else:
                    party = {"canonical_name": target_name, "legal_name": ""}
                    self._party_doc(doctype, target, party["canonical_name"], "", fields, main_tax)

    # ------------------------------------------------------------ 号码、联系人
    def upsert_identifier(self, party_id: int, identifier_type: str, display: str, normalized: str) -> None:
        party_id = int(party_id)
        if identifier_type in _TAX_TYPES:
            self._tax_id(party_id, display, normalized)
        elif identifier_type == "phone":
            links = [{"link_doctype": doctype, "link_name": name} for doctype, name in self.party_docs(party_id)]
            party = self.new_parties.get(party_id) or self.source.entity("business_parties", party_id) or {}
            self.add({"op": "master_insert", "doctype": "Contact", "doc": {
                "first_name": party.get("canonical_name") or display, "links": links,
                "phone_nos": [{"phone": display, "is_primary_mobile_no": 1}],
                "bizhub_source_key": f"{KEY}:phone:{party_id}:{normalized}"}})
        else:
            raise refuse(f"往来方号码类型 {identifier_type} 在 ERPNext 上没有对应栏")

    def _tax_id(self, party_id: int, display: str, normalized: str) -> None:
        """原生税号栏空着就填；已有别的税号，这个记成税号叫法行（origin=tax_id），不覆盖（和搬迁同一做法）。"""
        current = [row for row in self.source.party_identifiers(party_id)
                   if row["identifier_type"] == "tax_id"] if party_id not in self.new_parties else []
        if any(row["normalized_value"] == normalized for row in current):
            return
        filled = {tuple(source["field"]) for row in current
                  for source in self.source.identifier_sources(row)
                  if "field" in source}
        for doctype, name in self.party_docs(party_id):
            if (doctype, name) in filled:
                self.rows(doctype, name, "bizhub_aliases", add=[self.alias_row("party", display, "tax_id", normalized)])
            else:
                self.add({"op": "set", "doctype": doctype, "name": name, "values": {"tax_id": display}})

    def retire_identifier(self, row: Mapping[str, Any]) -> None:
        for source in self.source.identifier_sources(row):
            if "field" in source:
                doctype, name = source["field"]
                self.add({"op": "set", "doctype": doctype, "name": name, "values": {"tax_id": ""}})
            elif "alias" in source:
                doctype, name, child = source["alias"]
                self.rows(doctype, name, "bizhub_aliases", remove=[child])
            else:
                raise refuse("停用或改归电话：请在 ERPNext 联系人上改")

    def insert_contact(self, party_id: int, name: str, normalized: str, role: str) -> None:
        from backend.kernel.runtime.public import fingerprint as _fingerprint

        links = [{"link_doctype": doctype, "link_name": doc} for doctype, doc in self.party_docs(int(party_id))]
        self.add({"op": "master_insert", "doctype": "Contact", "doc": {
            "first_name": name, "designation": role or None, "links": links,
            "bizhub_source_key": f"{KEY}:business_contacts:{int(party_id)}:{_fingerprint(normalized)}"}})

    def update_contact(self, row: Mapping[str, Any], *, name: str, role: str, status: str) -> None:
        # Contact.links 没有逐关联的停用状态。删行后不能按原身份回读，迁移号还可能转给另一家，
        # 使原预览重送时删错对象。沿用原生写口的拒收规则，不得把停用翻译成物理解绑。
        if status != row["status"]:
            raise refuse("该联系人关联没有可回读的停用状态，已保留原关联")
        contact = self.source.contact_doc(int(row["party_id"]), int(row["id"]))
        if not contact:
            raise refuse("联系人在 ERPNext 上找不到")
        if (name, role) != (row["contact_name"], row.get("contact_role")):
            self.add({"op": "set", "doctype": "Contact", "name": contact, "values": {
                "first_name": name, "designation": role or ""}})

    # ------------------------------------------------------------ 叫法
    def vocabulary_doc(self, domain: str, key: Any, purpose: str | None = None, label: str | None = None) -> str:
        """这个词表值的单据名；还没有就在本批里建（单据名＝用途:稳定键）。"""
        if (domain, key) in self.vocabulary_made:
            return self.vocabulary_made[(domain, key)]
        found = self.source.vocabulary_name(domain, key)
        if found:
            return found
        purpose = purpose or domain
        if domain == "name_group" and purpose not in self.policy.erpnext_vocabulary_groups:
            raise refuse(f"规格家族这类组的用途 {purpose} 没有登记")
        name = f"{purpose}:{key}"
        self.add({"op": "ensure", "doctype": "BizHub Vocabulary", "name": name, "doc": {
            "purpose": purpose, "value_key": str(key), "display_name": str(label or key), "disabled": 0,
            # 来源键栏唯一：后台新建的也填上，免得几张都空着撞约束（搬迁带来的是 opening:…）。
            "bizhub_source_key": f"{KEY}:vocabulary:{name}"}})
        self.vocabulary_made[(domain, key)] = name
        return name

    def record_alias(self, *, domain: str, entity_id: Any, alias_name: str, normalized: str, origin: str,
                     source_scope: str = "", confirmed_at: Any = None) -> int:
        """一个写法记成主档的叫法：目标档叫法子表加一行（往来方两边都加；同一归一写法已有就不再加）。"""
        if isinstance(entity_id, str) or domain not in ALIAS_TABLES:
            # 词表值的叫法：挂在词表单据上；老库的“来源用途”范围不带（单据没有范围栏）。
            name = self.vocabulary_doc(domain, entity_id)
            self.rows("BizHub Vocabulary", name, "bizhub_aliases", match=("normalized_alias",),
                      add=[self.alias_row(domain, alias_name, origin, normalized, confirmed_at)])
            return native_id("BizHub Alias", domain, str(entity_id), normalized)
        if source_scope and domain != "party":
            raise refuse(f"{domain} 带来源范围的叫法：请用原生客户／供应商货品对照")
        docs = self.entity_docs(domain, int(entity_id))
        if not docs:
            raise refuse(f"{domain} {entity_id} 在 ERPNext 上没有能挂叫法的档")
        child = self.alias_row(domain, alias_name, origin, normalized, confirmed_at)
        for doctype, name in docs:
            self.rows(doctype, name, "bizhub_aliases", add=[child], match=("normalized_alias",))
        return native_id("BizHub Alias", domain, str(int(entity_id)), normalized)

    def remove_alias(self, alias: Mapping[str, Any], *, note: str = "") -> None:
        """一条已确认的叫法不再认（停用、删除、改成有歧义）：删它在原生档上的那几行；``note`` 记成目标档评论。"""
        if alias.get("alias_status") != "confirmed":
            return
        self.retired.add(int(alias["id"]))
        by_doc: dict[tuple[str, str], list[str]] = {}
        for doctype, name, child in self.source.alias_locations(alias):
            by_doc.setdefault((doctype, name), []).append(child)
        for (doctype, name), children in by_doc.items():
            self.rows(doctype, name, "bizhub_aliases", remove=children)
            if note:
                self.add({"op": "comment", "doctype": doctype, "name": name, "note": note})

    def move_alias(self, alias: Mapping[str, Any], entity_id: Any) -> None:
        retired = int(alias["id"]) in self.retired
        self.remove_alias(alias)
        if alias.get("alias_status") == "confirmed" and not retired:
            self.record_alias(domain=alias["entity_type"], entity_id=entity_id, alias_name=alias["alias_name"],
                              normalized=alias["normalized_alias"], origin=alias.get("origin") or "",
                              confirmed_at=alias.get("confirmed_at"))

    # ------------------------------------------------------------ 单位、产品类、规格、耗材
    def create_unit(self, *, code: str, display_name: str, dimension: str, factor_to_base: Any) -> int:
        if factor_to_base not in (None, ""):
            raise refuse("新单位带换算系数：换算请在原生单位换算里维护")
        display = str(display_name or code or "").strip()
        if not display:
            raise refuse("新单位没有名称")
        unit_id = self.allocate("measurement_units")
        doc: dict[str, Any] = {"uom_name": display, "enabled": 1, "must_be_whole_number": 0, "bizhub_unit_id": unit_id,
                               "bizhub_source_key": f"{KEY}:measurement_units:{unit_id}",
                               "bizhub_master_refs": [{"ref_table": "measurement_units", "ref_id": unit_id}]}
        if dimension := str(dimension or "").strip():
            self.add({"op": "ensure", "doctype": "UOM Category", "name": dimension, "doc": {"category_name": dimension}})
            doc["category"] = dimension
        code = str(code or "").strip()
        if code and code != display:
            doc["bizhub_aliases"] = [self.alias_row("unit", code, "canonical_code")]
        ref = f"unit{unit_id}"
        self.add({"op": "master_insert", "ref": ref, "doctype": "UOM", "doc": doc})
        self.created[("measurement_units", unit_id)] = {"UOM": f"${ref}"}
        return unit_id

    def update_unit(self, unit_id: int, old: Mapping[str, Any], patch: Mapping[str, Any]) -> None:
        name = self.docs("measurement_units", int(unit_id)).get("UOM")
        if not name:
            raise refuse(f"单位 {unit_id} 在 ERPNext 上找不到")
        new = {**old, **patch}
        if "factor_to_base" in patch and str(patch["factor_to_base"] or "") != str(old.get("factor_to_base") or ""):
            raise refuse("单位换算系数请在原生单位换算里维护")
        values: dict[str, Any] = {}
        if new.get("dimension") != old.get("dimension"):
            if new.get("dimension"):
                self.add({"op": "ensure", "doctype": "UOM Category", "name": new["dimension"],
                          "doc": {"category_name": new["dimension"]}})
            values["category"] = new.get("dimension") or None
        if new.get("status") != old.get("status"):
            values["enabled"] = int(new.get("status") != "deprecated")
        if values:
            self.add({"op": "set", "doctype": "UOM", "name": name, "values": values})
        for origin in ("canonical_code", "display_name"):
            if new.get(origin) != old.get(origin):
                self.origin_rows([("UOM", name)], origin, new.get(origin), name, "unit")

    def create_product(self, *, canonical_name: str, product_family: str, extensions: Mapping[str, Any]) -> int:
        """新产品类＝一张词表单据（用途 product、稳定键＝取到的产品类编号）；产品族等老属性 ERPNext 上没有栏。"""
        if product_family or any(value not in (None, "") for value in (extensions or {}).values()):
            raise refuse("新产品类带产品族或扩展列：要先在企业参数里给这个产品类的产品族")
        product_id = self.allocate("products")
        name = f"{PRODUCT_PURPOSE}:{product_id}"
        self.add({"op": "ensure", "doctype": "BizHub Vocabulary", "name": name, "doc": {
            "purpose": PRODUCT_PURPOSE, "value_key": str(product_id), "display_name": canonical_name, "disabled": 0,
            "bizhub_source_key": f"{KEY}:products:{product_id}"}})
        self.created[("products", product_id)] = {"BizHub Vocabulary": name}
        return product_id

    def update_product(self, product_id: int, old: Mapping[str, Any], patch: Mapping[str, Any]) -> None:
        new = {**old, **patch}
        if str(new.get("product_family") or "") != str(old.get("product_family") or ""):
            raise refuse("改产品族：产品族在企业参数里，改企业参数")
        if set(patch) - {"canonical_name", "product_family", "status"}:
            raise refuse("产品类扩展列在 ERPNext 上没有栏：改企业参数")
        vocabulary = self.docs("products", int(product_id)).get("BizHub Vocabulary")
        if not vocabulary:
            raise refuse(f"产品类 {product_id} 在 ERPNext 上没有词表单据")
        self.add({"op": "set", "doctype": "BizHub Vocabulary", "name": vocabulary, "values": {
            "display_name": new["canonical_name"], "disabled": int(new.get("status") == "deprecated")}})

    def deprecate(self, domain: str, entity_id: int, row: Mapping[str, Any]) -> None:
        if domain == "unit":
            self.update_unit(entity_id, row, {"status": "deprecated"})
        elif domain == "product":
            self.update_product(entity_id, row, {"status": "deprecated"})
        else:
            raise refuse(f"停用 {domain}")

    def unit_name(self, unit_id: Any, fallback: Any) -> str:
        if unit_id not in (None, ""):
            docs = self.docs("measurement_units", int(unit_id))
            if docs.get("UOM"):
                return docs["UOM"]
        return str(fallback or "")

    def create_material(self, *, canonical_name: str, default_unit: str, default_unit_id: Any) -> int:
        """耗材货品编码沿用采购的 BH-M-<编号>；分组按全系统同一份货品分组规则（企业参数），老库的类别代码不往 ERPNext 写。"""
        stock_uom = self.unit_name(default_unit_id, default_unit)
        if not stock_uom:
            raise refuse(f"新耗材 {canonical_name} 没有库存单位")
        material_id = self.allocate("material_items")
        group, tree = self.policy.erpnext_item_group(str(canonical_name), stock_uom)
        self.actions.extend(tree)
        ref = f"material{material_id}"
        self.add({"op": "master_insert", "ref": ref, "doctype": "Item", "doc": {
            "item_code": f"BH-M-{material_id}", "item_name": str(canonical_name)[:140],
            **({"item_group": group} if group else {}), "stock_uom": stock_uom, "is_stock_item": 0,
            "include_item_in_manufacturing": 0, "disabled": 0, "bizhub_source_key": f"{KEY}:material_items:{material_id}",
            "bizhub_master_refs": [{"ref_table": "material_items", "ref_id": material_id}]}})
        self.created[("material_items", material_id)] = {"Item": f"${ref}"}
        return material_id

    def create_spec(self, *, canonical_name: str, product_id: Any) -> int:
        """规格货品编码沿用企业参数给的那一种写法（erpnext_spec_item）；这个货品已经有了（销售早建过）就只挂老编号。"""
        if self.policy.erpnext_spec_item is None:
            raise refuse("全量历史站新建规格：企业没有给规格货品编码规则")
        code, unit, *kind = self.policy.erpnext_spec_item(str(canonical_name))
        product = self.docs("products", int(product_id)) if product_id else {}
        if product_id and not product:
            raise refuse(f"新规格的产品类 {product_id} 在 ERPNext 上找不到")
        # 规格属哪个产品类记在货品自己的老主档编号子表里（和搬迁带来的货品同一做法）：一个原生货品组常装几个产品类，
        # 组上那一栏只在一组只装一类时才填，没填就按企业的货品分组规则（按货品种类）放组。
        group = product.get("Item Group")
        spec_id = self.allocate("product_specs")
        refs = [{"ref_table": "product_specs", "ref_id": spec_id},
                *([{"ref_table": "products", "ref_id": int(product_id)}] if product_id else [])]
        if self.source.item_exists(code):
            self.rows("Item", code, "bizhub_master_refs", add=refs, match=("ref_table", "ref_id"))
            self.created[("product_specs", spec_id)] = {"Item": code}
            return spec_id
        if not group:
            group, tree = self.policy.erpnext_item_group(str(canonical_name), unit, kind=kind[0] if kind else None)
            self.actions.extend(tree)
        ref = f"spec{spec_id}"
        self.add({"op": "master_insert", "ref": ref, "doctype": "Item", "doc": {
            "item_code": code, "item_name": str(canonical_name)[:140], **({"item_group": group} if group else {}),
            "stock_uom": unit, "is_stock_item": 1, "include_item_in_manufacturing": 0, "disabled": 0,
            "bizhub_source_key": f"{KEY}:product_specs:{spec_id}", "bizhub_master_refs": refs}})
        self.created[("product_specs", spec_id)] = {"Item": f"${ref}"}
        return spec_id

    # ------------------------------------------------------------ 词表值和组（规格家族）
    def set_name_value(self, values: Mapping[str, Any], before: Mapping[str, Any] | None) -> None:
        domain, key = values["domain"], values["value_key"]
        import json

        attributes = json.loads(values.get("attributes_json") or "{}")
        purpose = attributes.get("purpose") if domain == "name_group" else domain
        if domain == "name_group" and attributes.get("member_type") != self.policy.erpnext_vocabulary_groups.get(purpose):
            raise refuse(f"组 {key} 的成员类型 ERPNext 上没有对应栏")
        existed = self.source.vocabulary_name(domain, key)
        name = self.vocabulary_doc(domain, key, purpose, values["canonical_name"])
        if existed:
            self.add({"op": "set", "doctype": "BizHub Vocabulary", "name": name, "values": {
                "display_name": values["canonical_name"], "disabled": int(values["status"] == "deprecated")}})
        if "members" not in values:
            return
        old = {int(item[1]) for item in (before or {}).get("members", ()) if item[0] == "spec"}
        new = set()
        for member in values["members"]:
            if member["domain"] != "spec" or not isinstance(member["id"], int):
                raise refuse("组成员只接规格（记在货品“规格家族”栏）")
            new.add(int(member["id"]))
        for spec_id in sorted(old - new):
            for item in self._items("product_specs", spec_id):
                self.add({"op": "set", "doctype": "Item", "name": item, "values": {"bizhub_spec_family": ""}})
        for spec_id in sorted(new - old):
            for item in self._items("product_specs", spec_id):
                current = self.source.item_spec_family(item)
                if current and current != name and self.source.vocabulary_active(current):
                    raise refuse(f"规格 {spec_id} 同时在两个组里：货品上只能记一个规格家族")
                self.add({"op": "set", "doctype": "Item", "name": item, "values": {"bizhub_spec_family": name}})

    # ------------------------------------------------------------ 待确认名称、处理记录
    def propose_candidate(self, row: Mapping[str, Any]) -> int:
        """一条待确认名称＝一张原生待办（来源键按指纹）；同指纹的待办已有（开着或关了）就不再动。"""
        from backend.kernel.runtime.public import (
            alias_candidate_description, alias_candidate_fingerprint, alias_candidate_source_key, todo_key,
        )

        candidate_fingerprint = alias_candidate_fingerprint(row)
        source_key = alias_candidate_source_key(candidate_fingerprint)
        candidate_id = native_id("ToDo", source_key)
        if self.source.candidate_todo(source_key) is not None:
            return candidate_id
        domain, target = row["domain"], None
        if row.get("suggested_entity_id") is not None and domain in ALIAS_TABLES:
            docs = self.entity_docs(domain, int(row["suggested_entity_id"]))
            target = docs[0] if docs else None
        elif row.get("suggested_entity_key"):
            found = self.source.vocabulary_name(domain, row["suggested_entity_key"])
            target = ("BizHub Vocabulary", found) if found else None
        # 所有者 11-25：关这条就是永久驳回，第一行写明（文字在 attention_keys.alias_candidate_description，搬迁共用）。
        doc = {"description": alias_candidate_description(row), "status": "Open", "priority": "Medium",
               "date": date.today().isoformat(),
               "bizhub_todo_key": todo_key("master_data", "alias_candidate_pending", candidate_fingerprint),
               "bizhub_source_key": source_key}
        if target:
            doc.update(reference_type=target[0], reference_name=target[1])
        self.add({"op": "master_insert", "doctype": "ToDo", "doc": doc})
        return candidate_id

    def close_candidate(self, todo: Mapping[str, Any], note: str) -> None:
        """确认或驳回一条待确认名称：关掉它的原生待办（同值班台关待办一个口子，原因记在待办上）。"""
        if todo.get("status") != "Open":
            return
        self.add({"op": "resolve_todo", "key": todo["bizhub_todo_key"], "outcome": "close",
                  "note": str(note or "").strip() or "已处理", "expected": {todo["name"]: str(todo["modified"])}})

    def comment_target(self, domain: str, entity_id: Any) -> tuple[str, str] | None:
        if isinstance(entity_id, str) or domain not in ALIAS_TABLES:
            found = self.vocabulary_made.get((domain, entity_id)) or self.source.vocabulary_name(domain, entity_id)
            return ("BizHub Vocabulary", found) if found else None
        try:
            docs = self.entity_docs(domain, int(entity_id))
        except (MasterDataError, TypeError, ValueError):
            return None
        if not docs and domain == "product":
            group = self.docs("products", int(entity_id)).get("Item Group")
            return ("Item Group", group) if group else None
        return docs[0] if docs else None

    def governance(self, *, domain: str, entity_id: Any, label: str, source_kind: str, source_field: str,
                   reviewer: str, review_note: str) -> None:
        """一次主档处理的经过：记成目标档时间线上的一条评论（改前改后、受影响清单照旧不另存）。"""
        if entity_id is None:
            return
        target = self.comment_target(domain, entity_id)
        if target is None:
            return
        note = f"主档处理（{source_kind}／{source_field}）：{label or ''}"
        if review_note:
            note += f"；{review_note}"
        if reviewer:
            note += f"（{reviewer}）"
        self.add({"op": "comment", "doctype": target[0], "name": target[1], "note": note})


# ---------------------------------------------------------------- 写后回读（只读这一批动到的几张档）


def _same(want: Any, have: Any) -> bool:
    def flat(value: Any) -> str:
        if value in (None, "", 0, "0", False):
            return ""
        return str(int(value)) if isinstance(value, bool) else str(value)
    return flat(want) == flat(have)


def readback_targets(actions: Iterable[Mapping[str, Any]], created: Mapping[str, str]) -> dict[tuple[str, str], list]:
    """每张动到的档要核的几件事：栏值、子表该有的行、该没了的行；改名的按最后的名字核。"""
    renamed: dict[tuple[str, str], str] = {}
    checks: dict[tuple[str, str], list] = {}

    def final(doctype: str, name: Any) -> str:
        name = created.get(name[1:], name) if isinstance(name, str) and name.startswith("$") else name
        while (doctype, name) in renamed:
            name = renamed[(doctype, name)]
        return str(name)

    for action in actions:
        if action["op"] == "master_rename":
            renamed[(action["doctype"], action["name"])] = action["new_name"]
    def resolved(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        return [{key: created.get(value[1:], value) if isinstance(value, str) and value.startswith("$") else value
                 for key, value in row.items()} for row in rows]

    for action in actions:
        op, doctype = action["op"], action.get("doctype")
        if op == "master_insert":
            ref = action.get("ref") or action["doc"]["bizhub_source_key"]
            name = created.get(ref)
            if not name:
                raise MasterDataError("master_data_erpnext_readback_drift", f"{doctype} {ref} 没建成")
            doc = action["doc"]
            fields = {key: value for key, value in doc.items() if not isinstance(value, (list, dict))
                      and key not in ("item_group", "customer_group", "supplier_group", "territory", "date", "description")}
            tables = {key: value for key, value in doc.items() if isinstance(value, list)}
            checks.setdefault((doctype, final(doctype, name)), []).append(("fields", resolved([fields])[0]))
            for table, rows in tables.items():
                checks[(doctype, final(doctype, name))].append(("rows", table, resolved(rows), None))
        elif op == "set":
            checks.setdefault((doctype, final(doctype, action["name"])), []).append(("fields", action["values"]))
        elif op == "master_rows":
            target = (doctype, final(doctype, action["name"]))
            checks.setdefault(target, []).append(("rows", action["table"], resolved(action["add"]), action.get("match")))
            if action.get("remove"):
                checks[target].append(("removed", action["table"], action["remove"]))
        elif op in ("ensure", "master_rename"):
            name = action["new_name"] if op == "master_rename" else action["name"]
            checks.setdefault((doctype, final(doctype, name)), [])
    return checks


def verify_readback(checks: Mapping[tuple[str, str], list], docs: Mapping[tuple[str, str], Mapping[str, Any] | None]) -> list[str]:
    drift = []
    for (doctype, name), wanted in checks.items():
        doc = docs.get((doctype, name))
        if doc is None:
            drift.append(f"{doctype} {name} 不在")
            continue
        for check in wanted:
            if check[0] == "fields":
                bad = [key for key, value in check[1].items() if key in doc and not _same(value, doc.get(key))]
                if bad:
                    drift.append(f"{doctype} {name} 栏 {','.join(bad)}")
            elif check[0] == "rows":
                _, table, rows, match = check
                children = doc.get(table) or []
                for row in rows:
                    keys = match or [key for key, value in row.items() if not isinstance(value, (list, dict))
                                     and key not in ("confirmed_at",)]
                    if not any(all(_same(row.get(key), child.get(key)) for key in keys) for child in children):
                        drift.append(f"{doctype} {name} {table} 少一行")
                        break
            elif check[0] == "removed":
                left = {child.get("name") for child in doc.get(check[1]) or []} & set(check[2])
                if left:
                    drift.append(f"{doctype} {name} {check[1]} 没删掉")
    return drift


__all__ = ["ALIAS_TABLES", "KEY", "MANAGEMENT_REVIEW_ORIGIN", "NativeMasterWriter", "SERIES", "native_writer",
           "readback_targets", "required_writer", "refuse", "verify_readback"]
