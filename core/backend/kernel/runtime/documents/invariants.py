"""写前不变量 I1–I7（纯函数）：把候选移动放进已有台账，看是否新造出矛盾。

- 逐件类别（``unit_tracked``）按日期重放每件物品的位置：
  I1 不在该库位不能移出；I2 不重复入库；I3 不重复出库；I4 出库不绑定更晚的入库。
- 按量类别：I6 每个在库库位的余额不为负，插入回溯日期时校验其后每一天。
- 两类共用：I5 退货对上原单且不超过"已发 − 已退"；I7 回收 + 损耗不超过发出
  （候选移动的 ``refs`` 以 ``returns``/``pairs_with`` 指向原单据）。

只报告候选移动带来的新矛盾：已有台账本身的旧矛盾（历史数据）不拦新单据，
和现行写前校验"只拦正面矛盾"的口径一致。号在台账里完全找不到时不拦出库
（可能入库尚未登记）。库位是否"对方库位"（生产、客户、报废等虚拟库位）由
适配器给出；有过账时刻的逐件单按实际时序，只有日期的单据沿用先入后出。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, time
from decimal import Decimal
from typing import Iterable, Mapping, Sequence

from .contracts import PAIRED_FLOW_KINDS, MoveLine, PostedMove, Violation, _match_move_origins


@dataclass(frozen=True)
class _Step:
    item_key: str
    day: date
    rank: int | time
    seq: tuple[bool, int]
    from_location: str
    to_location: str
    quantity: Decimal
    marker: tuple[str, int]  # ("existing", move_id) | ("candidate", index)
    qty_after: Decimal | None = None  # 盘点行：当天收盘余额重置为盘后数量


def _rank(from_location: str, to_location: str, virtual: frozenset[str]) -> int:
    if from_location in virtual:
        return 0
    if to_location in virtual:
        return 2
    return 1


def _steps(
    existing: Sequence[PostedMove],
    candidate: Sequence[MoveLine],
    virtual: frozenset[str],
    posting_time: str | None = None,
) -> list[_Step]:
    # 同日卖出、退回、再卖时，退货不能按类型提前到首次销售之前。
    # 原生读口已把时刻补零。仅同一时刻的新行排在已提交行之后。
    steps = [
        _Step(
            move.item_key,
            move.move_date or date.min,
            time.fromisoformat(str(move.refs.get("_posting_time") or "00:00:00")) if posting_time else
            (3 if move.qty_after is not None else _rank(move.from_location, move.to_location, virtual)),
            (False, int(move.sort_key or move.move_id or 0)),
            move.from_location,
            move.to_location,
            Decimal(str(move.quantity)),
            ("existing", int(move.move_id)),
            None if move.qty_after is None else Decimal(str(move.qty_after)),
        )
        for move in existing
    ]
    steps.extend(
        _Step(
            line.item_key,
            line.move_date,
            time.fromisoformat(posting_time) if posting_time else _rank(line.from_location, line.to_location, virtual),
            (True, index),
            line.from_location,
            line.to_location,
            Decimal(str(line.quantity)),
            ("candidate", index),
        )
        for index, line in enumerate(candidate)
    )
    return sorted(steps, key=lambda step: (step.item_key, step.day, step.rank, step.seq))


def _unit_breaks(steps: Sequence[_Step], virtual: frozenset[str]) -> dict[tuple[str, int], str]:
    """逐件重放：``{marker: 不变量编号}``，只含与当时位置矛盾的移动。

    号的第一条移动若不是从对方库位进来，视为台账之前就在该库位（找不到入库不拦）；
    其后若再出现从对方库位的入库，那条"先出"的移动就是绑定了未来入库（I4）。
    矛盾的移动不改变位置，免得一处矛盾连带报出其后的正常移动。
    """

    by_key: dict[str, list[_Step]] = defaultdict(list)
    for step in steps:
        by_key[step.item_key].append(step)
    breaks: dict[tuple[str, int], str] = {}
    for key_steps in by_key.values():
        key_steps = [step for step in key_steps if step.qty_after is None]
        position: str | None = None
        assumed: tuple[str, int] | None = None
        for step in key_steps:
            if position is None:
                if step.from_location not in virtual:
                    assumed = step.marker
                position = step.to_location
            elif position == step.from_location:
                position = step.to_location
            elif step.from_location in virtual and assumed is not None:
                breaks[assumed] = "I4"
                assumed = None
                position = step.to_location
            elif position == step.to_location:
                breaks[step.marker] = "I2" if step.from_location in virtual else "I3"
            else:
                breaks[step.marker] = "I1"
    return breaks


_UNIT_CODES = {
    "I1": "not_at_location",
    "I2": "duplicate_inbound",
    "I3": "duplicate_outbound",
    "I4": "future_inbound",
}


def _daily_balances(
    steps: Sequence[_Step], virtual: frozenset[str]
) -> dict[tuple[str, str], list[tuple[date, Decimal]]]:
    deltas: dict[tuple[str, str], dict[date, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    # 盘点行排在当天最后：当天移动之后，余额重置为盘后数量（与读账的盘点锚点同一口径）。
    counts: dict[tuple[str, str], dict[date, Decimal]] = defaultdict(dict)
    for step in steps:
        if step.qty_after is not None:
            counts[(step.item_key, step.to_location)][step.day] = step.qty_after
            deltas[(step.item_key, step.to_location)][step.day] += 0
            continue
        if step.from_location not in virtual:
            deltas[(step.item_key, step.from_location)][step.day] -= step.quantity
        if step.to_location not in virtual:
            deltas[(step.item_key, step.to_location)][step.day] += step.quantity
    balances: dict[tuple[str, str], list[tuple[date, Decimal]]] = {}
    for bucket, by_day in deltas.items():
        running = Decimal("0")
        series = []
        for day in sorted(by_day):
            running += by_day[day]
            if day in counts.get(bucket, {}):
                running = counts[bucket][day]
            series.append((day, running))
        balances[bucket] = series
    return balances


def _balance_at(series: Sequence[tuple[date, Decimal]], day: date) -> Decimal:
    value = Decimal("0")
    for point, balance in series:
        if point > day:
            break
        value = balance
    return value


def _negative_balances(
    existing_steps: Sequence[_Step],
    combined_steps: Sequence[_Step],
    candidate: Sequence[MoveLine],
    virtual: frozenset[str],
    prior_steps: Sequence[_Step] = (),
) -> list[tuple[str, str, date, Decimal]]:
    # ``prior_steps``：更正单据自己的当前有效移动（更正会作废重记）。比较基准要含它们，
    # 否则"减量到低于已发生下游消耗"会被"排除本单后本来就为负"的旧矛盾口径放过。
    # 候选为空（更正把移动全部撤走，如采购更正为运费）或撤走的是别的物品时，
    # 余额下降从旧移动的最早日期开始，起点同样要含 ``prior_steps`` 的日期。
    start_days = [line.move_date for line in candidate] + [step.day for step in prior_steps]
    if not start_days:
        return []
    start = min(start_days)
    before = _daily_balances([*existing_steps, *prior_steps], virtual)
    after = _daily_balances(combined_steps, virtual)
    found = []
    for bucket, series in sorted(after.items()):
        for day, balance in series:
            if day < start or balance >= 0:
                continue
            if balance < _balance_at(before.get(bucket, ()), day):
                found.append((bucket[0], bucket[1], day, balance))
                break
    return found


def _paired_flow_violations(
    existing: Sequence[PostedMove],
    candidate: Sequence[MoveLine],
) -> list[tuple[str, str, str, str]]:
    """I5/I7：同一原单据同一物品，回来的总量不得超过发出的总量。"""

    groups: dict[tuple[str, int, str], list[MoveLine]] = defaultdict(list)
    for line in candidate:
        for ref_kind in PAIRED_FLOW_KINDS:
            target = line.refs.get(ref_kind)
            if target is not None:
                groups[(ref_kind, int(target), line.item_key)].append(line)
    found = []
    for (ref_kind, target, item_key), lines in sorted(groups.items()):
        invariant = PAIRED_FLOW_KINDS[ref_kind]
        sent = [m for m in existing if m.document_id == target and m.item_key == item_key]
        if not sent:
            found.append((invariant, "paired_origin_missing", item_key, f"{ref_kind}→{target}"))
            continue
        back = [
            m for m in existing if m.refs.get(ref_kind) == target and m.item_key == item_key
        ]

        def total(values: Iterable[object]) -> Decimal:
            return sum((Decimal(str(value)) for value in values), Decimal("0"))

        sent_quantity = total(m.quantity for m in sent)
        back_quantity = total(m.quantity for m in back) + total(line.quantity for line in lines)
        exceeded = back_quantity > sent_quantity
        weighed = [*sent, *back, *lines]
        if all(item.weight_g is not None for item in weighed):
            sent_weight = total(m.weight_g for m in sent)
            back_weight = total(m.weight_g for m in back) + total(line.weight_g for line in lines)
            exceeded = exceeded or back_weight > sent_weight
        if exceeded:
            found.append(
                (
                    invariant,
                    "paired_flow_exceeds_origin",
                    item_key,
                    f"{ref_kind}→{target}: {back_quantity} > {sent_quantity}",
                )
            )
    return found


def removal_negative_balances(
    existing: Sequence[PostedMove],
    removing: Sequence[PostedMove],
    *,
    virtual_locations: frozenset[str],
    compensating: Sequence[PostedMove] = (),
) -> list[tuple[str, str, date, Decimal]]:
    """把 ``removing`` 从台账撤走后新出现的负余额（按量类别）。

    与 I6 同一口径：只报告撤走带来的新矛盾——本来就为负的旧余额不因作废被追究，
    但撤走入库让"已发生的下游消耗"变成无源之水时要指出。

    ``compensating`` 是同一更正事务里等量重记的移动（改挂单据、不改库存的正式更正，
    它们已在 ``existing`` 里）：before 基线把它们剔掉、只拼回 ``removing``，等量改挂
    时前后余额逐日一致，不产生新矛盾。
    """

    if not removing:
        return []
    # before = 含本单的完整台账（``existing`` 已排除本单，拼回 ``removing``；补偿移动已在
    # existing 里，剔掉避免双算）；after = 撤走本单（补偿移动留在台账里）。
    removing_ids = {item.move_id for item in removing}
    compensating_ids = {item.move_id for item in compensating}
    before = _daily_balances(
        _steps(
            [move for move in existing if move.move_id not in compensating_ids] + list(removing),
            (), virtual_locations,
        ),
        virtual_locations,
    )
    after = _daily_balances(
        _steps([move for move in existing if move.move_id not in removing_ids], (), virtual_locations),
        virtual_locations,
    )
    found = []
    for bucket, series in sorted(after.items()):
        for day, balance in series:
            if balance >= 0 or balance >= _balance_at(before.get(bucket, ()), day):
                continue
            found.append((bucket[0], bucket[1], day, balance))
            break
    return found


def check_invariants(
    existing: Sequence[PostedMove],
    candidate: Sequence[MoveLine],
    *,
    unit_tracked: bool,
    modes: Mapping[str, str],
    virtual_locations: frozenset[str] = frozenset(),
    prior_moves: Sequence[PostedMove] = (),
    posting_time: str | None = None,
) -> list[Violation]:
    """候选移动放入已有台账后新产生的矛盾（``existing`` 须已排除本单旧版本）。

    ``prior_moves`` 是更正单据当前版本的有效移动：它们属于比较基准，
    逐件移动只在完整签名相同时继承原有矛盾，不豁免新增或改变的移动。
    """

    item_kind = candidate[0].item_kind if candidate else ""
    raw: list[tuple[str, str, str, str]] = []
    if unit_tracked:
        baseline = _unit_breaks(_steps([*existing, *prior_moves], (), virtual_locations, posting_time), virtual_locations)
        combined_steps = _steps(existing, candidate, virtual_locations, posting_time)
        candidate_origins = {("candidate", index): move for index, move in _match_move_origins(prior_moves, candidate).items()}
        combined_steps = [replace(step, seq=(False, int(origin.sort_key or origin.move_id)))
            if (origin := candidate_origins.get(step.marker)) is not None else step for step in combined_steps]
        combined_steps.sort(key=lambda step: (step.item_key, step.day, step.rank, step.seq))
        combined = _unit_breaks(combined_steps, virtual_locations)
        steps_by_marker = {step.marker: step for step in combined_steps}
        for marker, invariant in combined.items():
            origin = candidate_origins.get(marker)
            baseline_marker = ("existing", origin.move_id) if origin is not None else marker
            if baseline.get(baseline_marker) == invariant:
                continue
            step = steps_by_marker[marker]
            where = "候选" if marker[0] == "candidate" else f"已有移动 #{marker[1]}"
            raw.append(
                (
                    invariant,
                    _UNIT_CODES[invariant],
                    step.item_key,
                    f"{where} {step.day.isoformat()} {step.from_location}→{step.to_location}",
                )
            )
    else:
        for item_key, location, day, balance in _negative_balances(
            _steps(existing, (), virtual_locations), _steps(existing, candidate, virtual_locations),
            candidate, virtual_locations,
            prior_steps=_steps(prior_moves, (), virtual_locations),
        ):
            raw.append(("I6", "negative_balance", item_key, f"{location} {day.isoformat()} = {balance}"))
    raw.extend(_paired_flow_violations(existing, candidate))
    return [
        Violation(
            invariant=invariant,
            code=code,
            item_kind=item_kind,
            item_key=item_key,
            detail=detail,
            mode=str(modes.get(invariant) or "block"),
        )
        for invariant, code, item_key, detail in raw
    ]
