"""运行期配置，全部可通过环境变量覆盖。"""
from __future__ import annotations

import os
from dataclasses import dataclass


def _data_dir() -> str:
    path = os.environ.get("SWAP_DATA_DIR", os.path.join(os.getcwd(), "data"))
    os.makedirs(path, exist_ok=True)
    return path


@dataclass(frozen=True)
class Settings:
    legacy_db_path: str = os.environ.get(
        "SWAP_LEGACY_DB", os.path.join(_data_dir(), "legacy_warehouse.db")
    )
    app_db_path: str = os.environ.get(
        "SWAP_APP_DB", os.path.join(_data_dir(), "swap_progress.db")
    )
    # 演示用故障注入开关（生产环境应保持 false）
    enable_fault_injection: bool = os.environ.get(
        "SWAP_ENABLE_FAULT_INJECTION", "false"
    ).lower() == "true"


settings = Settings()
