"""换码单领域服务：接单排程、逐步落库、崩溃对账与续做。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from dataclasses import dataclass

from . import planner, quota
from .config import settings
from .database import app_conn, legacy_conn

# 同一进程内串行化所有换码单操作（部署固定单 worker，见 docker-compose.yml）
_order_lock = threading.RLock()


class OrderNotFound(Exception):
    """单号不存在。"""


class ActiveOrderConflict(Exception):
    """已有未终结的换码单，或单号冲突。"""


class LegacyDiverged(Exception):
    """旧库实际状态与方案的任何前缀都对不上，无法安全续做。"""


class LegacyBusyRetry(Exception):
    """接单检查期间旧库被外部持续提交，重判多轮仍有竞争；请客户端重试。

    抛出时本服务尚未向进度库登记任何单据，因此不会留下执行中的单。
    """


class SimulatedCrash(RuntimeError):
    """测试模式下替代真实进程退出的异常（生产模式直接 os._exit）。"""


# ---------------------------------------------------------------------------
# 故障注入：旧库一步已提交、进度尚未落账的窗口
# ---------------------------------------------------------------------------
def _simulate_crash(order_no: str, seq: int) -> None:  # pragma: no cover - 分支由模式决定
    msg = f"[fault] order={order_no} step={seq} 已提交旧库，进度落账前模拟进程中断"
    if os.environ.get("SWAP_CRASH_MODE", "exit") == "raise":
        raise SimulatedCrash(msg)
    os._exit(88)


# ---------------------------------------------------------------------------
# 旧库快照与方案对账
# ---------------------------------------------------------------------------
def _legacy_snapshot(conn: sqlite3.Connection) -> dict:
    codes = {
        row["station_id"]: row["station_code"]
        for row in conn.execute("SELECT station_id, station_code FROM stations")
    }
    free = conn.execute(
        "SELECT free_code FROM free_code_state WHERE id = 1"
    ).fetchone()[0]
    return {"codes": codes, "free_code": free}


def _initial_snapshot(plan: list[planner.PlanStep], current: dict, free_code: str) -> dict:
    """由方案反推接单时的旧库初始快照（每个站首次出现步骤的 from_code）。"""
    codes = dict(current["codes"])  # 未参与换码的站当前码即初始码
    seen: set[int] = set()
    for step in plan:
        if step.station_id not in seen:
            codes[step.station_id] = step.from_code
            seen.add(step.station_id)
    return {"codes": codes, "free_code": free_code}


def _expected_snapshot(initial: dict, plan: list[planner.PlanStep], k: int) -> dict:
    """把方案前 k 步套到初始快照上，推算第 k 步之后旧库应有的样子。"""
    codes = dict(initial["codes"])
    free = initial["free_code"]
    for step in plan[:k]:
        codes[step.station_id] = step.to_code
        if step.kind == "borrow":
            free = None
        elif step.kind == "return":
            free = step.from_code
    return {"codes": codes, "free_code": free}


def reconcile(conn: sqlite3.Connection, plan: list[planner.PlanStep], free_code: str) -> int:
    """返回旧库状态与方案匹配的最长前缀步数（即已安全提交的步数）。"""
    actual = _legacy_snapshot(conn)
    initial = _initial_snapshot(plan, actual, free_code)
    for k in range(len(plan), -1, -1):
        if _expected_snapshot(initial, plan, k) == actual:
            return k
    raise LegacyDiverged(
        "旧库站码/空闲码状态与该单方案的任何步骤前缀都不一致，需要人工介入"
    )


# ---------------------------------------------------------------------------
# 单步提交（旧库约束：一次只改一个站）
# ---------------------------------------------------------------------------
def _apply_step(conn: sqlite3.Connection, step: planner.PlanStep) -> int:
    """在一个事务内改写一个站的站码及其名下全部运单，返回收影响的运单笔数。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT station_code FROM stations WHERE station_id = ?",
            (step.station_id,),
        ).fetchone()
        if row is None or row["station_code"] != step.from_code:
            raise LegacyDiverged(
                f"第 {step.seq} 步前置条件不满足：站 {step.station_id} "
                f"当前码不是 {step.from_code}"
            )
        occupied = conn.execute(
            "SELECT 1 FROM stations WHERE station_code = ? AND station_id <> ?",
            (step.to_code, step.station_id),
        ).fetchone()
        if occupied:
            raise LegacyDiverged(
                f"第 {step.seq} 步目标码 {step.to_code} 已被其他站占用"
            )

        free = conn.execute(
            "SELECT free_code FROM free_code_state WHERE id = 1"
        ).fetchone()[0]
        if step.kind == "borrow":
            if free != step.to_code:
                raise LegacyDiverged(
                    f"第 {step.seq} 步借码失败：空闲码不是 {step.to_code}"
                )
            conn.execute("UPDATE free_code_state SET free_code = NULL WHERE id = 1")
        elif step.kind == "return":
            if free is not None:
                raise LegacyDiverged("还码时空闲码位不是空的")
            conn.execute(
                "UPDATE free_code_state SET free_code = ? WHERE id = 1",
                (step.from_code,),
            )

        conn.execute(
            "UPDATE stations SET station_code = ? WHERE station_id = ?",
            (step.to_code, step.station_id),
        )
        cur = conn.execute(
            "UPDATE waybills SET station_code = ? WHERE station_id = ?",
            (step.to_code, step.station_id),
        )
        rewritten = cur.rowcount
        conn.execute("COMMIT")
        return rewritten
    except Exception:
        conn.execute("ROLLBACK")
        raise


# ---------------------------------------------------------------------------
# 进度库读写
# ---------------------------------------------------------------------------
@dataclass
class OrderRecord:
    order_no: str
    status: str
    target_mapping: dict
    rewrite_cap: int
    planned_total: int
    actual_rewrites: int
    plan: list[planner.PlanStep]
    free_code: str | None
    reject_reason: str | None
    crash_after_step: int | None


def _load_order(conn: sqlite3.Connection, order_no: str) -> OrderRecord:
    row = conn.execute(
        "SELECT * FROM swap_orders WHERE order_no = ?", (order_no,)
    ).fetchone()
    if row is None:
        raise OrderNotFound(f"换码单 {order_no} 不存在")
    plan = [planner.PlanStep(**item) for item in json.loads(row["plan"] or "[]")]
    return OrderRecord(
        order_no=row["order_no"],
        status=row["status"],
        target_mapping=json.loads(row["target_mapping"]),
        rewrite_cap=row["rewrite_cap"],
        planned_total=row["planned_total"],
        actual_rewrites=row["actual_rewrites"],
        plan=plan,
        free_code=row["free_code"],
        reject_reason=row["reject_reason"],
        crash_after_step=json.loads(row["crash_after_step"])
        if row["crash_after_step"] is not None
        else None,
    )


def _get_progress(conn: sqlite3.Connection, order_no: str) -> tuple[int, list[int]]:
    row = conn.execute(
        "SELECT steps_applied, step_costs FROM swap_progress WHERE order_no = ?",
        (order_no,),
    ).fetchone()
    if row is None:
        return 0, []
    return row["steps_applied"], json.loads(row["step_costs"])


def _save_progress(
    conn: sqlite3.Connection, order_no: str, k: int, costs: list[int]
) -> None:
    conn.execute(
        """
        INSERT INTO swap_progress(order_no, steps_applied, step_costs)
        VALUES (?, ?, ?)
        ON CONFLICT(order_no) DO UPDATE SET
            steps_applied = excluded.steps_applied,
            step_costs = excluded.step_costs
        """,
        (order_no, k, json.dumps(costs)),
    )
    conn.execute(
        "UPDATE swap_orders SET actual_rewrites = ?, updated_at = datetime('now') "
        "WHERE order_no = ?",
        (sum(costs), order_no),
    )


def _active_order_exists(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        "SELECT order_no FROM swap_orders WHERE status = 'RUNNING' LIMIT 1"
    ).fetchone()
    return row["order_no"] if row else None


# ---------------------------------------------------------------------------
# 续做执行
# ---------------------------------------------------------------------------
def _run_remaining(order: OrderRecord) -> dict:
    """按进度库/旧库对账结果，从下一步一直执行到方案结束。"""
    with app_conn() as ap, legacy_conn() as lg:
        k, costs = _get_progress(ap, order.order_no)
        matched = reconcile(lg, order.plan, order.free_code)
        if matched < k:
            raise LegacyDiverged(
                f"旧库只匹配到第 {matched} 步，但进度库记录了 {k} 步，状态矛盾"
            )
        # 崩溃在“旧库已提交、进度未记”时：补齐那一步的实际笔数
        while len(costs) < matched:
            step = order.plan[len(costs)]
            costs.append(step.rewrite_count)
        k = matched
        _save_progress(ap, order.order_no, k, costs)

        resumed = k > 0
        for step in order.plan[k:]:
            rewritten = _apply_step(lg, step)
            # —— 故障注入窗口：旧库事务已提交，进度还没落账 ——
            if (
                settings.enable_fault_injection
                and order.crash_after_step == step.seq
            ):
                _simulate_crash(order.order_no, step.seq)
            costs.append(rewritten)
            k += 1
            _save_progress(ap, order.order_no, k, costs)

        ap.execute(
            "UPDATE swap_orders SET status = 'COMPLETED', "
            "actual_rewrites = ?, updated_at = datetime('now') WHERE order_no = ?",
            (sum(costs), order.order_no),
        )
        return {
            "steps_applied": k,
            "costs": list(costs),
            "actual_rewrites": sum(costs),
            "resumed": resumed,
        }


# ---------------------------------------------------------------------------
# 对外用例
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 接单登记
# ---------------------------------------------------------------------------
def _insert_rejected_record(
    ap: sqlite3.Connection,
    order_no: str,
    target_codes: dict[str, str],
    rewrite_cap: int,
    free_code: str | None,
    reason: str,
) -> None:
    """把整单退回结果落进度库（REJECTED 不参与“同一时间一张 RUNNING”约束）。"""
    ap.execute(
        """
        INSERT INTO swap_orders(order_no, status, target_mapping,
            rewrite_cap, planned_total, plan, free_code, reject_reason)
        VALUES (?, 'REJECTED', ?, ?, 0, '[]', ?, ?)
        """,
        (order_no, json.dumps(target_codes), rewrite_cap, free_code, reason),
    )
    ap.execute(
        "INSERT OR IGNORE INTO swap_progress(order_no) VALUES (?)",
        (order_no,),
    )


def _insert_running_order(
    ap: sqlite3.Connection,
    order_no: str,
    target_codes: dict[str, str],
    rewrite_cap: int,
    crash_after_step: int | None,
    evaluation: quota.Evaluation,
) -> OrderRecord:
    """额度与快照复核通过后，登记 RUNNING 单与空进度，并载回记录。"""
    ap.execute(
        """
        INSERT INTO swap_orders(order_no, status, target_mapping, rewrite_cap,
            planned_total, plan, free_code, crash_after_step)
        VALUES (?, 'RUNNING', ?, ?, ?, ?, ?, ?)
        """,
        (
            order_no,
            json.dumps(target_codes),
            rewrite_cap,
            evaluation.total,
            json.dumps([s.to_dict() for s in evaluation.steps]),
            evaluation.free_code,
            json.dumps(crash_after_step),
        ),
    )
    ap.execute("INSERT INTO swap_progress(order_no) VALUES (?)", (order_no,))
    return _load_order(ap, order_no)


def create_order(
    order_no: str,
    target_codes: dict[str, str],
    rewrite_cap: int,
    crash_after_step: int | None = None,
) -> dict:
    if crash_after_step is not None and not settings.enable_fault_injection:
        raise ActiveOrderConflict(
            "故障注入未开启（需设置 SWAP_ENABLE_FAULT_INJECTION=true）"
        )

    order: OrderRecord | None = None
    rejected_view: dict | None = None

    # 注意：_order_lock 只覆盖“守卫 + 快照检查 + 登记”，执行期在锁外进行
    # （与旧版一致）；RUNNING 状态 + 活跃单查询负责阻止新单接入，
    # 这样并发提交测试中落败的请求能在赢家执行期间立即收到 409。
    with _order_lock:
        # 进度库侧守卫：重号 / 已有 RUNNING 单
        with app_conn() as ap:
            existing = ap.execute(
                "SELECT order_no, status FROM swap_orders WHERE order_no = ?",
                (order_no,),
            ).fetchone()
            if existing is not None:
                raise ActiveOrderConflict(f"单号 {order_no} 已存在")
            active = _active_order_exists(ap)
            if active is not None:
                raise ActiveOrderConflict(
                    f"已有换码单 {active} 正在执行，同一时间只允许一张换码单"
                )

        # 快照额度检查：计数与排单共用同一份旧库快照；
        # 纯两站对调走只数参与站的快路径，超额可早退并给出已证实下界。
        # 登记前在旧库上取 BEGIN IMMEDIATE 写锁重算指纹：
        #   * 指纹一致 -> 快照之后旧库没有影响本单决策的提交，当场登记；
        #   * 指纹不一致 -> 期间旧库被直接补录/改写，释放锁后用新快照重判；
        #   * 连续多轮仍竞争 -> 抛 LegacyBusyRetry（409 提示重试），
        #     此时尚未写任何单据，不会留下执行中的单。
        for _round in range(quota.MAX_REJUDGE_ROUNDS):
            evaluation = quota.evaluate(target_codes, rewrite_cap)
            registered = False

            with legacy_conn() as guard:
                guard.execute("BEGIN IMMEDIATE")
                try:
                    current_fp = quota.legacy_state_fingerprint(guard)
                    if current_fp != evaluation.fingerprint:
                        # 快照之后旧库又有提交：本轮判定作废，下一轮按新数据重判
                        guard.execute("COMMIT")
                        continue

                    with app_conn() as ap:
                        if not evaluation.ok:
                            reason = (
                                evaluation.reject_reason
                                or "额度检查未通过，整单退回"
                            )
                            _insert_rejected_record(
                                ap,
                                order_no,
                                target_codes,
                                rewrite_cap,
                                evaluation.free_code,
                                reason,
                            )
                            rejected_view = _rejected_view(
                                order_no, reason, target_codes, rewrite_cap
                            )
                        else:
                            order = _insert_running_order(
                                ap,
                                order_no,
                                target_codes,
                                rewrite_cap,
                                crash_after_step,
                                evaluation,
                            )
                    # 登记完成才释放旧库写锁；执行期每步仍有自己的事务与前置校验
                    guard.execute("COMMIT")
                    registered = True
                except Exception:
                    guard.execute("ROLLBACK")
                    raise

            if registered:
                break
        else:
            raise LegacyBusyRetry(
                f"接单检查期间旧库在连续 {quota.MAX_REJUDGE_ROUNDS} 轮快照"
                "复核中都有新提交，本次未登记任何换码单、不会留下执行中的单，"
                "请稍后重试"
            )

    if rejected_view is not None:
        return rejected_view
    assert order is not None
    result = _run_remaining(order)
    return _order_view(order_no, result=result)


def resume_order(order_no: str) -> dict:
    with _order_lock, app_conn() as ap:
        order = _load_order(ap, order_no)
        if order.status == "COMPLETED":
            k, costs = _get_progress(ap, order_no)
            return _order_view(
                order_no,
                result={
                    "steps_applied": k,
                    "costs": costs,
                    "actual_rewrites": sum(costs),
                    "resumed": False,
                },
                message="换码单已完成，无需续做",
            )
        if order.status == "REJECTED":
            raise ActiveOrderConflict(f"换码单 {order_no} 已被退回：{order.reject_reason}")
    result = _run_remaining(order)
    return _order_view(order_no, result=result)


def get_order(order_no: str) -> dict:
    with app_conn() as ap:
        order = _load_order(ap, order_no)
        k, costs = _get_progress(ap, order_no)
    return _order_view(
        order_no,
        result={
            "steps_applied": k,
            "costs": costs,
            "actual_rewrites": sum(costs),
            "resumed": None,
        },
    )


# ---------------------------------------------------------------------------
# 视图组装
# ---------------------------------------------------------------------------
def _order_view(order_no: str, result: dict | None = None, message: str | None = None) -> dict:
    with app_conn() as ap:
        order = _load_order(ap, order_no)
        k, costs = _get_progress(ap, order_no)
    return {
        "order_no": order.order_no,
        "status": order.status,
        "target_codes": order.target_mapping,
        "rewrite_cap": order.rewrite_cap,
        "planned_total": order.planned_total,
        "actual_rewrites": (result or {}).get(
            "actual_rewrites", order.actual_rewrites
        ),
        "steps_applied": (result or {}).get("steps_applied", k),
        "total_steps": len(order.plan),
        "free_code": order.free_code,
        "plan": [s.to_dict() for s in order.plan],
        "reject_reason": order.reject_reason,
        "resumed": (result or {}).get("resumed"),
        "message": message,
        "step_costs": costs,
    }


def _rejected_view(
    order_no: str, reason: str, target_codes: dict, cap: int
) -> dict:
    return {
        "order_no": order_no,
        "status": "REJECTED",
        "target_codes": target_codes,
        "rewrite_cap": cap,
        "planned_total": 0,
        "actual_rewrites": 0,
        "steps_applied": 0,
        "total_steps": 0,
        "free_code": None,
        "plan": [],
        "reject_reason": reason,
        "resumed": None,
        "message": "额度内排不出完整方案，整单退回，旧库保持原样",
        "step_costs": [],
    }
