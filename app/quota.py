"""接单额度的快速检查（只数参与站运单 + 超额早退）。

背景
----
一张换码单通常只涉及几个站，但旧实现接单时用
``SELECT station_id, COUNT(*) ... GROUP BY station_id`` 把**全仓**运单数一遍。
当旧库补录了大量运单、而本单只含几组互不相交的两站对调时，绝大多数计数
与本单额度无关。

本模块针对“若干组互不相交的两站对调”（请求形如
``{"A001": "B002", "B002": "A001", "C003": "D004", "D004": "C003"}``）
提供快路径：

1. 计数查询带 ``WHERE station_id IN (参与站)``，走
   ``idx_waybills_station_id``，只读参与站的运单；
2. 流式逐张数票，每数一张就更新一个**已证实的改写笔数下界**；
3. 一旦该下界已超过 ``rewrite_cap``，说明任何借码站（枢轴）组合都必然超额，
   立即停止数票并返回下界，调用方整单退回、旧库不动；
4. 数完仍未超额时，得到的就是各站准确票数，用同一份快照数据交给
   :mod:`app.planner` 排单，保证“计数与排单同一份快照”。

非纯两站对调的请求（3 站及以上循环、单向映射、自环等）由
``parse_disjoint_pairs(...)`` 返回 ``None``，调用方回退到通用规划路径，
行为与旧版完全一致。

下界的数学依据
~~~~~~~~~~~~~~
对一组两站对调 ``(x, y)``，真实票数为 ``c_x, c_y``。借码枢轴会被改写两次，
两种枢轴选择的总笔数分别为 ``2c_x + c_y`` 与 ``c_x + 2c_y``，最优为

    ``cost(x,y) = c_x + c_y + min(c_x, c_y)``。

流式计数到中途时，已数票数 ``n_x <= c_x``、``n_y <= c_y``（其余票尚未扫到）。
函数 ``cost`` 对两个参数都单调不减，因此

    ``LB = Σ_groups (n_x + n_y + min(n_x, n_y)) <= 真实最优总笔数``。

所以一旦 ``LB > cap``，所有借码站组合的真实总笔数都必然 ``> cap``，
早退判定是充分的；退回时给出的 ``LB`` 是已经逐张证实的下界。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from . import planner
from .database import legacy_conn


# 登记前发现旧库又有提交时，用新快照重判的最大轮数；超过则提示客户端重试。
MAX_REJUDGE_ROUNDS = 3


@dataclass(frozen=True)
class CountResult:
    """流式数票结果。"""

    counts: dict[int, int]
    scanned: int
    lower_bound: int
    early_stopped: bool


@dataclass
class Evaluation:
    """一次快照额度评估的结果（计数与排单共用此快照）。"""

    ok: bool
    # 本次决策所用旧库状态的指纹；登记前在新连接上按同样口径复核
    fingerprint: str = ""
    # 本次决策实际清点的运单站范围（仅作可观测/测试用途）：
    #   None -> 全仓各站（通用路径）；() -> 未数运单（纯映射/空闲码校验）；
    #   非空元组 -> 仅这些参与站 station_id（快路径）
    count_scope: tuple[int, ...] | None = None
    free_code: str | None = None
    reject_reason: str | None = None
    # 超额早退时已证实的改写笔数下界（准确超额时等于准确总笔数）
    lower_bound: int | None = None
    scanned_waybills: int = 0
    early_stopped: bool = False
    total: int | None = None
    steps: list[planner.PlanStep] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 请求形状识别
# ---------------------------------------------------------------------------
def parse_disjoint_pairs(
    target_codes: dict[str, str],
) -> list[tuple[str, str]] | None:
    """识别“若干组互不相交的双向两站对调”。

    映射里每组对调以两个方向条目出现（``{A:B, B:A}``）。这里沿映射走环，
    要求每个连通环恰好长度 2、闭合且环之间不共码；满足时返回
    ``[(code_a, code_b), ...]``（按请求中首次出现顺序）。
    自环、单向/不闭合映射、长度 ≥3 的循环、环间纠缠一律返回 ``None``，
    交由通用规划器处理。
    """
    if not target_codes:
        return None

    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()  # 已归入某个两站对的码

    for start in target_codes:
        if start in seen:
            continue
        cycle: list[str] = []
        cur = start
        while True:
            if cur not in target_codes:
                return None  # 映射指向未作为键提交的码：单向/不闭合
            if cur in cycle:
                break  # 环走完，回到环上已访问的点
            if cur in seen:
                return None  # 新环缠入了已确认的对调组，不是互不相交
            cycle.append(cur)
            cur = target_codes[cur]

        if len(cycle) != 2:
            return None  # 自环（长度 1）或 ≥3 站循环
        # 环的最后一个码必须指回环首，保证是双向闭合对调
        if target_codes[cycle[1]] != cycle[0]:
            return None
        seen.update(cycle)
        pairs.append((cycle[0], cycle[1]))

    return pairs


# ---------------------------------------------------------------------------
# 下界与指纹
# ---------------------------------------------------------------------------
def proven_pair_bound(
    id_pairs: list[tuple[int, int]], counts: dict[int, int]
) -> int:
    """按当前（可能不完整的）计数计算所有对调组的最优组合下界。"""
    total = 0
    for sid_a, sid_b in id_pairs:
        ca = counts.get(sid_a, 0)
        cb = counts.get(sid_b, 0)
        total += ca + cb + min(ca, cb)
    return total


def fingerprint_of(payload: dict) -> str:
    blob = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def legacy_state_fingerprint(conn) -> str:
    """旧库决策相关状态的指纹（快照内与登记前复核用同一口径）。

    以 ``legacy_meta.revision`` 为主标记：该版本号由旧库触发器在
    stations/waybills/free_code_state 的任何提交级写入时递增，
    包括本服务之外的直接补录。因此只要快照之后旧库有过任何提交，
    指纹必然变化；再附带空闲码与全部站码，覆盖触发器之外的状态口径。
    读取只需一行 + 小表，避免为指纹再做一次全量计数。
    """
    rev_row = conn.execute(
        "SELECT revision FROM legacy_meta WHERE id = 1"
    ).fetchone()
    revision = rev_row["revision"] if rev_row is not None else 0
    free = conn.execute(
        "SELECT free_code FROM free_code_state WHERE id = 1"
    ).fetchone()[0]
    stations = [
        (row["station_id"], row["station_code"])
        for row in conn.execute(
            "SELECT station_id, station_code FROM stations ORDER BY station_id"
        )
    ]
    return fingerprint_of(
        {"rev": revision, "free": free, "stations": stations}
    )


# ---------------------------------------------------------------------------
# 流式数票（只数参与站，可超额早退）
# ---------------------------------------------------------------------------
def count_pair_waybills(
    conn,
    id_pairs: list[tuple[int, int]],
    cap: int,
    on_tick=None,
) -> CountResult:
    """流式清点各参与站运单，逐张更新下界，超额即停。

    :param on_tick: 可选回调 ``(counts, scanned, lower_bound)``，每数一张
        调用一次（供测试确定性地模拟“计数期间旧库被直接补录”）。
    """
    scope = tuple(sorted({sid for pair in id_pairs for sid in pair}))
    counts = {sid: 0 for sid in scope}
    scanned = 0
    lower_bound = 0
    early_stopped = False

    if scope:
        placeholders = ",".join("?" for _ in scope)
        cursor = conn.execute(
            "SELECT station_id FROM waybills "
            f"WHERE station_id IN ({placeholders})",
            list(scope),
        )
        for row in cursor:
            sid = row["station_id"]
            counts[sid] = counts.get(sid, 0) + 1
            scanned += 1
            lower_bound = proven_pair_bound(id_pairs, counts)
            if on_tick is not None:
                on_tick(dict(counts), scanned, lower_bound)
            if lower_bound > cap:
                # 已证实任何借码站组合都超额：不再数剩余运单
                early_stopped = True
                break

    return CountResult(
        counts=counts,
        scanned=scanned,
        lower_bound=lower_bound,
        early_stopped=early_stopped,
    )


# ---------------------------------------------------------------------------
# 快照评估
# ---------------------------------------------------------------------------
def _reject(
    reason: str,
    count_scope: tuple[int, ...] | None = None,
    free_code: str | None = None,
    *,
    lower_bound: int | None = None,
    scanned: int = 0,
    early_stopped: bool = False,
) -> Evaluation:
    return Evaluation(
        ok=False,
        count_scope=count_scope,
        free_code=free_code,
        reject_reason=reason,
        lower_bound=lower_bound,
        scanned_waybills=scanned,
        early_stopped=early_stopped,
    )


def _evaluate_pairs(
    conn,
    target_codes: dict[str, str],
    cap: int,
    stations: list[dict],
    free_code: str | None,
    pairs: list[tuple[str, str]],
) -> Evaluation:
    code_to_id = {s["station_code"]: s["station_id"] for s in stations}

    # 输入校验口径与 planner.build_plan 保持一致；这类退回不依赖运单票数
    for src, dst in target_codes.items():
        if src not in code_to_id:
            return _reject(f"当前站码 {src} 在旧库中不存在", (), free_code)
        if dst not in code_to_id:
            return _reject(
                f"目标码 {dst} 不是现有站码（目标码必须来自现有站码集合）",
                (),
                free_code,
            )
    if not free_code:
        return _reject(
            "存在需要互换的站，但旧库当前没有可用的空闲码", (), free_code
        )
    if free_code in code_to_id:
        return _reject(
            f"空闲码 {free_code} 已被货站占用，无法借用", (), free_code
        )

    id_pairs = [(code_to_id[a], code_to_id[b]) for a, b in pairs]
    scope = tuple(sorted({sid for p in id_pairs for sid in p}))

    counted = count_pair_waybills(conn, id_pairs, cap)

    if counted.early_stopped:
        lb = counted.lower_bound
        reason = (
            "额度检查超额早退：本单含 "
            f"{len(pairs)} 组互不相交的两站对调，仅清点参与站运单 "
            f"{counted.scanned} 张即停止数票；按每组借码站选票数较少站的"
            f"最优组合推算，已证实任何借码站组合的总改写笔数下界为 {lb}，"
            f"该下界已超过本单上限 {cap}，整单退回，旧库保持原样"
        )
        return _reject(
            reason,
            scope,
            free_code,
            lower_bound=lb,
            scanned=counted.scanned,
            early_stopped=True,
        )

    # 数票完整结束：counted.lower_bound 即准确的最优总笔数
    total = counted.lower_bound
    counts = {sid: 0 for sid in code_to_id.values()}
    counts.update(counted.counts)

    try:
        steps = planner.build_plan(target_codes, stations, counts, free_code)
    except planner.PlanError as exc:
        return _reject(str(exc), scope, free_code, scanned=counted.scanned)

    planned_total = planner.planned_total(steps)
    if planned_total != total:
        # 下界公式与 planner 的“循环内最小票站做枢轴”规则等价；
        # 若出现不一致，以规划器的准确票数为准再判一次。
        total = planned_total
    if total > cap:
        return _reject(
            f"完整方案需改写 {total} 笔，超过本单上限 {cap}，整单退回",
            scope,
            free_code,
            lower_bound=total,
            scanned=counted.scanned,
        )

    return Evaluation(
        ok=True,
        count_scope=scope,
        free_code=free_code,
        total=total,
        steps=steps,
        scanned_waybills=counted.scanned,
    )


def _evaluate_general(
    conn,
    target_codes: dict[str, str],
    cap: int,
    stations: list[dict],
    free_code: str | None,
) -> Evaluation:
    """通用回退路径：全仓计数 + 现有规划器（行为与旧版一致，但同快照）。"""
    rows = conn.execute(
        "SELECT station_id, COUNT(*) AS n FROM waybills GROUP BY station_id"
    ).fetchall()
    counts = {s["station_id"]: 0 for s in stations}
    for row in rows:
        counts[row["station_id"]] = row["n"]

    try:
        steps = planner.build_plan(target_codes, stations, counts, free_code)
    except planner.PlanError as exc:
        return _reject(str(exc), None, free_code)

    if not steps:
        return _reject("提交的站码均无变化，没有需要互换的站", None, free_code)

    total = planner.planned_total(steps)
    if total > cap:
        return _reject(
            f"完整方案需改写 {total} 笔，超过本单上限 {cap}，整单退回",
            None,
            free_code,
            lower_bound=total,
        )

    return Evaluation(
        ok=True, count_scope=None, free_code=free_code, total=total, steps=steps
    )


def evaluate(target_codes: dict[str, str], cap: int) -> Evaluation:
    """在一个旧库只读快照事务内完成额度检查与排单。

    整个读取（站点、空闲码、运单计数/流式数票）都在同一个
    ``BEGIN`` 事务里，SQLite 保证读到同一份快照；最后按统一口径
    计算快照指纹，再提交只读事务。
    """
    pairs = parse_disjoint_pairs(target_codes)
    with legacy_conn() as conn:
        conn.execute("BEGIN")
        try:
            stations = [
                dict(row)
                for row in conn.execute(
                    "SELECT station_id, station_code, station_name FROM stations"
                )
            ]
            free_code = conn.execute(
                "SELECT free_code FROM free_code_state WHERE id = 1"
            ).fetchone()[0]
            if pairs is not None:
                evaluation = _evaluate_pairs(
                    conn, target_codes, cap, stations, free_code, pairs
                )
            else:
                evaluation = _evaluate_general(
                    conn, target_codes, cap, stations, free_code
                )
            # 快照指纹（变更版本号 + 空闲码 + 站码），供登记前复核
            # “计数快照之后旧库是否又有提交”。
            evaluation.fingerprint = legacy_state_fingerprint(conn)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return evaluation
