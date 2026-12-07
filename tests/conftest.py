"""pytest 共享夹具：每个用例独立临时库，故障注入为 raise 模式。"""
from __future__ import annotations

import os
import sys
import tempfile

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    tmp = tempfile.mkdtemp(prefix="swap-test-")
    monkeypatch.setenv("SWAP_DATA_DIR", tmp)
    monkeypatch.setenv("SWAP_LEGACY_DB", os.path.join(tmp, "legacy.db"))
    monkeypatch.setenv("SWAP_APP_DB", os.path.join(tmp, "app.db"))
    monkeypatch.setenv("SWAP_ENABLE_FAULT_INJECTION", "true")
    monkeypatch.setenv("SWAP_CRASH_MODE", "raise")

    # 按依赖顺序重新加载，保证 settings 使用本用例的临时库路径
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]
    from app import database, main

    database.init_db(seed=True)
    with TestClient(main.app) as c:
        yield c
