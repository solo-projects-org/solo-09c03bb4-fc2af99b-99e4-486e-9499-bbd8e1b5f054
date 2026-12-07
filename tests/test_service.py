"""关键场景测试。

每个用例使用独立临时库，并把故障注入设为 raise 模式（不杀测试进程），
精确模拟“旧库一步已提交、进度未落账”的中断窗口。
"""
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


def _legacy(client):
    return client.get("/api/legacy").json()


def _counts_by_code(client):
    data = _legacy(client)
    return {s["station_code"]: s["waybill_count"] for s in data["stations"]}


# ---------------------------------------------------------------------------
def test_two_station_swap_happy_path(client):
    """A001(3 单) 与 B002(4 单) 互换：小站 A 改两次，共 3*2+4=10 笔。"""
    resp = client.post(
        "/api/swap-orders",
        json={
            "order_no": "SO-001",
            "target_codes": {"A001": "B002", "B002": "A001"},
            "rewrite_cap": 50,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "COMPLETED"
    assert body["planned_total"] == 10
    assert body["actual_rewrites"] == 10
    assert body["total_steps"] == 3
    kinds = [s["kind"] for s in body["plan"]]
    assert kinds == ["borrow", "shift", "return"]

    legacy = _legacy(client)
    assert legacy["free_code"] == "F000"  # 空闲码原样归还
    codes = {s["station_id"]: s["station_code"] for s in legacy["stations"]}
    assert codes[1] == "B002" and codes[2] == "A001"

    # 运单仍归原站（station_id 不变），且运单上的站码跟随本站
    wb = {w["waybill_no"]: w for w in legacy["waybills"]}
    sample_a = next(w for w in wb.values() if w["station_id"] == 1)
    assert sample_a["station_code"] == "B002"
    # 运单总数不变，归属不变
    assert sum(s["waybill_count"] for s in legacy["stations"]) == 10


def test_rewrite_cap_rejection_leaves_legacy_untouched(client):
    """额度不足：整单退回，旧库与空闲码保持原样。"""
    before = _legacy(client)
    resp = client.post(
        "/api/swap-orders",
        json={
            "order_no": "SO-CAP",
            "target_codes": {"A001": "B002", "B002": "A001"},
            "rewrite_cap": 9,  # 需要 10 笔
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "REJECTED"
    assert "超过本单上限" in body["reject_reason"]
    assert body["actual_rewrites"] == 0
    assert _legacy(client) == before

    # 退回的单不允许续做
    r = client.post("/api/swap-orders/SO-CAP/resume")
    assert r.status_code == 409


def test_crash_after_first_step_then_resume(client):
    """第一步旧库提交后、进度落账前中断：重启续做，实际笔数不重不漏。"""
    resp = client.post(
        "/api/swap-orders",
        json={
            "order_no": "SO-CRASH",
            "target_codes": {"A001": "B002", "B002": "A001"},
            "rewrite_cap": 50,
            "crash_after_step": 1,
        },
    )
    # raise 模式下故障以 500 暴露，模拟进程死亡
    assert resp.status_code == 500

    mid = _legacy(client)
    # 第一步：A001 借空闲码 -> A 站当前挂 F000，空闲码位为空
    codes = {s["station_id"]: s["station_code"] for s in mid["stations"]}
    assert codes[1] == "F000" and codes[2] == "B002"
    assert mid["free_code"] is None
    # A 的运单已同步改到 F000
    assert all(
        w["station_code"] == "F000"
        for w in mid["waybills"]
        if w["station_id"] == 1
    )

    # 进度库尚停在 0 步
    status = client.get("/api/swap-orders/SO-CRASH").json()
    assert status["status"] == "RUNNING"
    assert status["steps_applied"] == 0

    # “重启”后续做
    r = client.post("/api/swap-orders/SO-CRASH/resume")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "COMPLETED"
    assert body["resumed"] is True
    assert body["actual_rewrites"] == 10  # 实际累计：第一步 3 + 后续 4+3
    assert body["steps_applied"] == 3

    legacy = _legacy(client)
    codes = {s["station_id"]: s["station_code"] for s in legacy["stations"]}
    assert codes[1] == "B002" and codes[2] == "A001"
    assert legacy["free_code"] == "F000"
    # 运单归属不变、站码跟随
    for w in legacy["waybills"]:
        assert w["station_code"] == codes[w["station_id"]]


def test_resume_is_idempotent_after_completion(client):
    client.post(
        "/api/swap-orders",
        json={
            "order_no": "SO-IDEM",
            "target_codes": {"A001": "B002", "B002": "A001"},
            "rewrite_cap": 50,
        },
    )
    r = client.post("/api/swap-orders/SO-IDEM/resume")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "COMPLETED"
    assert body["actual_rewrites"] == 10


def test_only_one_active_order(client):
    """先制造一张中断中的单，期间不允许接新单。"""
    client.post(
        "/api/swap-orders",
        json={
            "order_no": "SO-BUSY",
            "target_codes": {"A001": "B002", "B002": "A001"},
            "rewrite_cap": 50,
            "crash_after_step": 1,
        },
    )
    r = client.post(
        "/api/swap-orders",
        json={
            "order_no": "SO-NEW",
            "target_codes": {"C003": "D004", "D004": "C003"},
            "rewrite_cap": 50,
        },
    )
    assert r.status_code == 409
    assert "同一时间只允许一张换码单" in r.json()["detail"]

    # 原单续做完成后，新单可以提交
    done = client.post("/api/swap-orders/SO-BUSY/resume").json()
    assert done["status"] == "COMPLETED"
    r2 = client.post(
        "/api/swap-orders",
        json={
            "order_no": "SO-NEW",
            "target_codes": {"C003": "D004", "D004": "C003"},
            "rewrite_cap": 50,
        },
    )
    assert r2.status_code == 201


def test_three_station_cycle_picks_smallest_pivot(client):
    """3 站循环 A(3)->B->C(2)->A：最小站 C 改两次。

    总笔数 = 2*2 + 3 + 4 = 11，共 4 步。
    """
    resp = client.post(
        "/api/swap-orders",
        json={
            "order_no": "SO-3",
            "target_codes": {"A001": "B002", "B002": "C003", "C003": "A001"},
            "rewrite_cap": 50,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["total_steps"] == 4
    assert body["planned_total"] == 11
    assert body["plan"][0]["station_id"] == 3  # C 站（最小）先借码
    assert [s["kind"] for s in body["plan"]] == ["borrow", "shift", "shift", "return"]

    legacy = _legacy(client)
    codes = {s["station_id"]: s["station_code"] for s in legacy["stations"]}
    assert codes == {1: "B002", 2: "C003", 3: "A001", 4: "D004"}
    assert legacy["free_code"] == "F000"


def test_invalid_mapping_rejected(client):
    # 目标码重复（非置换）
    r = client.post(
        "/api/swap-orders",
        json={
            "order_no": "SO-BAD1",
            "target_codes": {"A001": "C003", "B002": "C003"},
            "rewrite_cap": 999,
        },
    )
    assert r.json()["status"] == "REJECTED"
    assert _legacy(client)["free_code"] == "F000"

    # 目标码不存在
    r2 = client.post(
        "/api/swap-orders",
        json={
            "order_no": "SO-BAD2",
            "target_codes": {"A001": "ZZZ9"},
            "rewrite_cap": 999,
        },
    )
    assert r2.json()["status"] == "REJECTED"


def test_resume_unknown_order_404(client):
    r = client.post("/api/swap-orders/NOPE/resume")
    assert r.status_code == 404


def test_duplicate_order_no_conflict(client):
    payload = {
        "order_no": "SO-DUP",
        "target_codes": {"A001": "B002", "B002": "A001"},
        "rewrite_cap": 50,
    }
    assert client.post("/api/swap-orders", json=payload).status_code == 201
    assert client.post("/api/swap-orders", json=payload).status_code == 409


def test_two_disjoint_cycles_share_one_free_code(client):
    """(A<->B) 与 (C<->D) 两个不相交循环：一个空闲码顺序复用，共 6 步。"""
    resp = client.post(
        "/api/swap-orders",
        json={
            "order_no": "SO-MULTI",
            "target_codes": {
                "A001": "B002", "B002": "A001",
                "C003": "D004", "D004": "C003",
            },
            "rewrite_cap": 50,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "COMPLETED"
    # 每个 2 循环 3 步：A(3)*2+B(4)=10，D(1)*2+C(2)=4
    assert body["total_steps"] == 6
    assert body["planned_total"] == 14
    legacy = _legacy(client)
    assert legacy["free_code"] == "F000"
    codes = {s["station_id"]: s["station_code"] for s in legacy["stations"]}
    assert codes == {1: "B002", 2: "A001", 3: "D004", 4: "C003"}
    for w in legacy["waybills"]:
        assert w["station_code"] == codes[w["station_id"]]


def test_concurrent_submissions_only_one_wins(client):
    """并发提交两张新单：只有一张被接受，另一张收到 409。"""
    import concurrent.futures

    def post(no):
        return client.post(
            "/api/swap-orders",
            json={
                "order_no": no,
                "target_codes": {"A001": "B002", "B002": "A001"},
                "rewrite_cap": 50,
            },
        ).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(post, ["SO-T1", "SO-T2"]))
    assert sorted(statuses) == [201, 409]


def test_no_free_code_rejected(client):
    """有换码需求但旧库没有空闲码：整单退回，旧库不动。"""
    import sqlite3
    from app import config

    with sqlite3.connect(config.settings.legacy_db_path) as conn:
        conn.execute("UPDATE free_code_state SET free_code = NULL WHERE id = 1")
    before = _legacy(client)
    r = client.post(
        "/api/swap-orders",
        json={
            "order_no": "SO-NOFREE",
            "target_codes": {"A001": "B002", "B002": "A001"},
            "rewrite_cap": 999,
        },
    )
    body = r.json()
    assert body["status"] == "REJECTED"
    assert "空闲码" in body["reject_reason"]
    assert _legacy(client) == before
