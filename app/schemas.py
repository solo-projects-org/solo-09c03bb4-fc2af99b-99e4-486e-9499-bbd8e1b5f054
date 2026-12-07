"""Pydantic 请求/响应模型。"""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field


class SwapOrderIn(BaseModel):
    order_no: str = Field(..., min_length=1, max_length=64, description="换码单号")
    # {当前站码: 目标站码}，只提交需要换码的站
    target_codes: dict[str, str] = Field(..., min_length=1)
    rewrite_cap: int = Field(..., ge=0, description="本单运单改写笔数上限")
    # 仅当 SWAP_ENABLE_FAULT_INJECTION=true 时生效：在第 N 步旧库提交后、
    # 进度落账前模拟进程崩溃（1 表示第一步之后）
    crash_after_step: Optional[int] = Field(
        default=None, ge=1, description="演示用：第 N 步后模拟中断"
    )


class StepView(BaseModel):
    seq: int
    station_id: int
    from_code: str
    to_code: str
    rewrite_count: int
    kind: str


class SwapOrderOut(BaseModel):
    order_no: str
    status: str
    target_codes: dict[str, str]
    rewrite_cap: int
    planned_total: int
    actual_rewrites: int
    steps_applied: int
    total_steps: int
    free_code: Optional[str]
    plan: list[StepView]
    reject_reason: Optional[str] = None
    resumed: Optional[bool] = None
    message: Optional[str] = None


class LegacyStation(BaseModel):
    station_id: int
    station_code: str
    station_name: str
    waybill_count: int


class LegacyView(BaseModel):
    free_code: Optional[str]
    stations: list[LegacyStation]
    waybills: list[dict]
