"""换码方案规划。

旧库约束：
1. 每次只允许修改一个站的站码（连同该站名下全部运单上的站码一起改）；
2. 全库只能借一个当前没有任何站占用的“空闲码”作为中转；
3. 目标码集合必须与当前码集合一致（站内互换），即映射是一个置换。

长度 >= 2 的循环 (s1 -> s2 -> ... -> sk -> s1) 借助空闲码 F 的标准搬运法：

    s1 -> F, sk -> s1, s{k-1} -> sk, ..., s2 -> s3, F -> s2

（即 donor sj 搬入 s(j+1) 腾出的原码，下标模 k）
共 k+1 步；其中 s1 被改写两次，其余站各一次。为把总笔数压到最低，
选循环内运单数最少的站作为 s1（它要改两次）。多个不相交循环复用同一个
空闲码、顺序执行即可。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class PlanStep:
    seq: int
    station_id: int
    from_code: str
    to_code: str
    # 该步预计改写的运单笔数（即该站当前运单数；运单始终归原站，数量不变）
    rewrite_count: int
    # 是否为“借码/还码”步骤，便于排查
    kind: str  # "borrow" | "shift" | "return"

    def to_dict(self) -> dict:
        return asdict(self)


class PlanError(ValueError):
    """方案无法排出（输入非法、无空闲码、超额度等）。"""


def _cycles(mapping: dict[str, str]) -> list[list[str]]:
    """把码到码的置换分解为长度 >= 2 的循环，按循环内最小码排序，保证方案稳定。"""
    remaining = set(mapping)
    cycles: list[list[str]] = []
    while remaining:
        start = min(remaining)
        cycle: list[str] = []
        cur = start
        while cur in remaining:
            remaining.remove(cur)
            cycle.append(cur)
            cur = mapping[cur]
        if cur != start:
            raise PlanError(f"目标码映射不是闭合置换：{start} 最终指向 {cur}")
        if len(cycle) >= 2:
            cycles.append(cycle)
    return cycles


def build_plan(
    target_mapping: dict[str, str],
    stations: list[dict],
    waybill_counts: dict[int, int],
    free_code: str | None,
) -> list[PlanStep]:
    """根据目标码映射排出完整步骤序列。

    :param target_mapping: {当前站码: 目标站码}，只需提交需要换码的站
    :param stations: 旧库全部货站 [{"station_id", "station_code", ...}]
    :param waybill_counts: {station_id: 运单数}
    :param free_code: 旧库当前空闲码；没有非平凡循环时可为 None
    :raises PlanError: 映射不合法或缺少空闲码
    """
    if not target_mapping:
        return []

    code_to_id = {s["station_code"]: s["station_id"] for s in stations}
    # 未提交的站视为目标码不变，补成全量置换
    full_mapping = {code: code for code in code_to_id}
    for src, dst in target_mapping.items():
        if src not in code_to_id:
            raise PlanError(f"当前站码 {src} 在旧库中不存在")
        if dst not in code_to_id:
            raise PlanError(
                f"目标码 {dst} 不是现有站码（目标码必须来自现有站码集合）"
            )
        full_mapping[src] = dst

    targets = list(full_mapping.values())
    if len(set(targets)) != len(targets):
        raise PlanError("目标码出现重复：互换必须是一一对应的置换")

    cycles = _cycles(full_mapping)
    if not cycles:
        return []  # 全部映射到自身，空方案
    if not free_code:
        raise PlanError("存在需要互换的站，但旧库当前没有可用的空闲码")
    if free_code in code_to_id:
        raise PlanError(f"空闲码 {free_code} 已被货站占用，无法借用")

    steps: list[PlanStep] = []
    seq = 1
    for cycle in cycles:
        # 运单数最少的站改两次，降低总笔数
        pivot_code = min(cycle, key=lambda c: waybill_counts[code_to_id[c]])
        ordered = [pivot_code] + [c for c in cycle if c != pivot_code]

        def sid(code: str) -> int:
            return code_to_id[code]

        def cnt(code: str) -> int:
            return waybill_counts[code_to_id[code]]

        # 1) 枢轴站先借空闲码
        steps.append(
            PlanStep(seq, sid(pivot_code), pivot_code, free_code,
                     cnt(pivot_code), "borrow")
        )
        seq += 1
        # 2) 逆序搬站：sk 收 s1 的原码，s{k-1} 收 sk 的原码 ... s2 收 s3 的原码
        #    即 donor ordered[j] 搬到 ordered[(j+1) % k] 的原码（正是它的目标码）
        k = len(ordered)
        for j in range(k - 1, 0, -1):
            donor = ordered[j]
            receiver_code = ordered[(j + 1) % k]
            steps.append(
                PlanStep(seq, sid(donor), donor, receiver_code,
                         cnt(donor), "shift")
            )
            seq += 1
        # 3) 枢轴站从空闲码搬到它的目标码（ordered[1] 的原码），空闲码归还
        steps.append(
            PlanStep(seq, sid(pivot_code), free_code, ordered[1],
                     cnt(pivot_code), "return")
        )
        seq += 1
    return steps


def planned_total(steps: list[PlanStep]) -> int:
    return sum(step.rewrite_count for step in steps)
