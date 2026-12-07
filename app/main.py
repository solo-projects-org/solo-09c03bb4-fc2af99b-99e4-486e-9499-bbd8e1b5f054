"""FastAPI 入口：换码单提交、续做、查询，以及旧库只读视图与环境重置。"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException

from . import service
from .database import app_conn, init_db, legacy_conn, reset_and_seed
from .schemas import LegacyStation, LegacyView, SwapOrderIn, SwapOrderOut


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db(seed=True)
    yield


app = FastAPI(
    title="货运站码互换 API",
    version="1.0.0",
    lifespan=lifespan,
    description=(
        "旧货运数仓按站码关联运单。本服务在“一次只改一个站、可借一个空闲码”"
        "的旧库约束下，编排整批站的站码互换，并支持中断后按单号续做。"
    ),
)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/api/swap-orders", response_model=SwapOrderOut, status_code=201)
def submit_order(payload: SwapOrderIn) -> dict:
    """提交一张换码单并同步执行；额度内排不出完整方案则整单退回（旧库不动）。"""
    try:
        return service.create_order(
            payload.order_no,
            payload.target_codes,
            payload.rewrite_cap,
            payload.crash_after_step,
        )
    except service.ActiveOrderConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except service.LegacyDiverged as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except service.LegacyBusyRetry as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except service.SimulatedCrash as exc:  # pragma: no cover - raise 模式下由测试覆盖
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/swap-orders/{order_no}/resume", response_model=SwapOrderOut)
def resume(order_no: str) -> dict:
    """重启后续做：先对账旧库实际状态，再从下一步继续，返回实际累计改写笔数。"""
    try:
        return service.resume_order(order_no)
    except service.OrderNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except service.ActiveOrderConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except service.LegacyDiverged as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/swap-orders/{order_no}", response_model=SwapOrderOut)
def order_status(order_no: str) -> dict:
    try:
        return service.get_order(order_no)
    except service.OrderNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/legacy", response_model=LegacyView)
def legacy_view() -> dict:
    """只读查看旧库：空闲码、各站当前码与运单数、运单明细。"""
    with legacy_conn() as conn:
        free = conn.execute(
            "SELECT free_code FROM free_code_state WHERE id = 1"
        ).fetchone()[0]
        stations = []
        for row in conn.execute(
            """
            SELECT s.station_id, s.station_code, s.station_name,
                   COUNT(w.waybill_no) AS waybill_count
            FROM stations s LEFT JOIN waybills w ON w.station_id = s.station_id
            GROUP BY s.station_id ORDER BY s.station_id
            """
        ):
            stations.append(LegacyStation(**dict(row)))
        waybills = [
            dict(row)
            for row in conn.execute(
                "SELECT waybill_no, station_id, station_code FROM waybills "
                "ORDER BY waybill_no"
            )
        ]
    return {"free_code": free, "stations": stations, "waybills": waybills}


@app.post("/api/admin/reseed")
def reseed() -> dict:
    """清空并重建演示数据（便于重复演示；仅建议在演示/测试环境调用）。"""
    with service._order_lock:  # noqa: SLF001 - 与换码流程互斥
        reset_and_seed()
    return {"status": "reseeded"}


@app.get("/api/orders")
def list_orders() -> dict:
    with app_conn() as conn:
        rows = conn.execute(
            "SELECT order_no, status, planned_total, actual_rewrites, "
            "reject_reason FROM swap_orders ORDER BY rowid"
        ).fetchall()
    return {"orders": [dict(r) for r in rows]}
