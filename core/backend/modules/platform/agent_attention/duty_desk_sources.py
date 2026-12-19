"""Numbered ERPNext ToDos as a duty-desk source."""

import hashlib


from .attention_policy import attention_rules
from .native_todo_reader import NativeAttentionUnavailable, read_native_attention


def native_duty_event_key(item):
    identity = f"{item['key']}:{item['opened_at']}"
    return "erpnext-todo:" + hashlib.sha256(identity.encode()).hexdigest()


def _rounds(todos):
    """待办按值班台的“一件事”分好：规则登记了同一个原因（``round_cause``）、挂在同一张单据上的几条算一件，
    其余一条一件。每件以最早打开的那条为准（领活、记评论都记在它上面），其余几条的编号一起带上。

    所有者 2026-08-27 原话：“我觉得生长异常 一个炉号就应该是一个事件。”（生长的规则登记了同一个原因，
    同一炉次的几项异常在这里合成一件领；待办本身仍逐项开关。）
    """
    rules = attention_rules()
    rounds = {}
    for todo in sorted(todos, key=lambda item: (item["opened_at"], item["key"])):
        cause = getattr(rules.get(todo["rule_id"]), "round_cause", "")
        row = todo["rows"][0]
        document = (row.get("reference_type"), row.get("reference_name"))
        identity = (todo["module"], todo["kind"], cause, *document) if cause and all(document) else todo["key"]
        rounds.setdefault(identity, []).append(todo)
    return list(rounds.values())


async def _events():
    todos = await read_native_attention()
    events = []
    rules = attention_rules()
    for members in _rounds(todos):
        todo = members[0]
        rule = rules.get(todo["rule_id"])
        hint = rule.duty_case_hint if rule else ""
        event_key = native_duty_event_key(todo)
        fingerprint = todo["opened_at"]
        if todo["state_fingerprint"]:
            fingerprint += "+" + todo["state_fingerprint"]
        if len(members) > 1:
            # 同一件里多出或少了一项，算这件又出了一回（交过结果的重新领）。
            joined = "|".join(f"{item['key']}@{item['opened_at']}" for item in members)
            fingerprint += "+" + hashlib.sha256(joined.encode()).hexdigest()[:16]
        events.append({
            "event_kind": todo["code"] if todo["kind"] == "todo" else "native_attention",
            "event_key": event_key, "object_id": None, "source_id": None, "scope": todo["module"],
            "subject": todo["label"], "status": "active", "occurred_at": todo["opened_at"],
            "fingerprint": fingerprint, "incident_key": event_key,
            "todo_key": todo["key"], "item_key": f"{todo['kind']}:erpnext:{todo['key']}",
            "owner_reply_only": todo["kind"] not in {"anomaly", "todo"} and not hint,
            **({"case_hint": hint, "case_suggestions": list(rule.duty_suggestions), "owner_resolves_todo": bool(rule.duty_resolved),
                **({"standing_hold": rule.duty_standing_hold} if rule.duty_standing_hold else {}),
                "reference_doctype": todo["rows"][0].get("reference_type"),
                "reference_name": todo["rows"][0].get("reference_name")} if hint else {}),
            "round_todo_keys": [item["key"] for item in members],
            "round_item_keys": [f"{item['kind']}:erpnext:{item['key']}" for item in members],
        })
    return events


async def _state(event, *, db, owner_confirmation="", readback=None):
    try:
        todos = await read_native_attention()
    except NativeAttentionUnavailable:
        return "unknown"
    match = next((todo for todo in todos if todo["key"] == event["todo_key"]), None)
    if match is None or native_duty_event_key(match) != event["event_key"]:
        return "resolved"
    rule = attention_rules().get(match["rule_id"])
    if rule and rule.duty_resolved:
        import inspect
        fresh = {**event, "reference_doctype": match["rows"][0].get("reference_type"),
                 "reference_name": match["rows"][0].get("reference_name")}
        kw = {"db": db, "owner_confirmation": owner_confirmation}
        if "readback" in inspect.signature(rule.duty_resolved).parameters:
            kw["readback"] = readback
        return "resolved" if await rule.duty_resolved(fresh, **kw) else "active"
    return "priority_by_user" if match["kind"] == "attention" else "active"


def duty_desk_source(registry, **_kwargs):
    return {"read_events": _events, "read_state": _state}
