"""快速额度检查专项测试。

覆盖：
* 互不相交两站对调的形状识别与通用路径回退；
* 额度边界：cap == 准确票数 刚好够用（接受、按准确票数排单），
  cap == 准确票数 - 1 超额早退（退回原因给出已证实下界）；
* 大票数场景下“数到下界即停”，早退扫描量远小于参与站总票数，
  且下界是真实最优总笔数的保守下界；
* 计数与排单同一份快照：计数期间另一连接直接补录，快照内不可见；
* 登记前旧库又有提交 -> 用新数据重判（第二次评估通过并按新票数执行）；
* 每轮复核都发现新提交 -> 409 提示重试，且进度库不留任何单据。
"""
from __future__ import annotations

import os
import sqlite3


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------
def _legacy_path() -> str:
    return os.environ["SWAP_LEGACY_DB"]


def _add_waybills(station_id: int, station_code: str, n: int, prefix: str) -> None:
    """模拟旧库被服务之外直接补录运单（独立连接、直接提交）。"""
    with sqlite3.connect(_legacy_path(), timeout=10) as conn:
        for i in range(n):
            conn.execute(
                "INSERT INTO waybills(waybill_no, station_id, station_code) "
                "VALUES (?, ?, ?)",
                (f"{prefix}-{i:06d}", station_id, station_code),
            )
        conn.commit()


def _legacy(client):
    return client.get("/api/legacy").json()


PAIR_AB = {"A001": "B002", "B002": "A001"}
PAIR_CD = {"C003": "D004", "D004": "C003"}
PAIRS_TWO = {**PAIR_AB, **PAIR_CD}
CYCLE_3 = {"A001": "B002", "B002": "C003", "C003": "A001"}


# ---------------------------------------------------------------------------
# 形状识别与路径选择
# ---------------------------------------------------------------------------
def test_parse_disjoint_pairs_recognizes_shapes():
    from app import quota

    assert quota.parse_disjoint_pairs(PAIR_AB) == [("A001", "B002")]
    assert quota.parse_disjoint_pairs(PAIRS_TWO) == [
        ("A001", "B002"),
        ("C003", "D004"),
    ]
    # 非纯双向两站对调 -> None（回退通用规划器）
    assert quota.parse_disjoint_pairs(CYCLE_3) is None
    assert quota.parse_disjoint_pairs({"A001": "B002"}) is None  # 单向
    assert quota.parse_disjoint_pairs({"A001": "A001"}) is None  # 自环
    assert (
        quota.parse_disjoint_pairs({**PAIR_AB, "C003": "D004"}) is None
    )  # 缺 D->C 闭合


def test_evaluate_dispatch_fast_and_general(client):
    from app import quota

    fast = quota.evaluate(PAIRS_TWO, 50)
    assert fast.ok is True
    assert fast.total == 14  # A(3)*2+B(4)=10；D(1)*2+C(2)=4
    assert len(fast.steps) == 6
    assert fast.count_scope == (1, 2, 3, 4)
    assert fast.early_stopped is False

    general = quota.evaluate(CYCLE_3, 50)
    assert general.ok is True
    assert general.total == 11  # 最小站 C(2) 做枢轴：2*2+3+4
    assert len(general.steps) == 4
    assert general.count_scope is None  # 通用路径全仓计数


# ---------------------------------------------------------------------------
# 额度边界：刚好够用 / 差一笔
# ---------------------------------------------------------------------------
def test_cap_exactly_equal_to_exact_total_is_accepted(client):
    """A=3/B=4 标准对调准确需 10 笔：cap=10 正好够用。"""
    resp = client.post(
        "/api/swap-orders",
        json={"order_no": "SO-BOUND-OK", "target_codes": PAIR_AB, "rewrite_cap": 10},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "COMPLETED"
    assert body["planned_total"] == 10
    assert body["actual_rewrites"] == 10
    assert body["total_steps"] == 3
    # 响应沿用原格式：plan 三步且枢轴为票数较少的 A(3)
    assert [s["kind"] for s in body["plan"]] == ["borrow", "shift", "return"]
    assert body["plan"][0]["station_id"] == 1
    assert body["plan"][0]["rewrite_count"] == 3


def test_cap_one_below_exact_total_rejects_with_proven_bound(client):
    """同样的对调 cap=9：数到最后一张才证实下界 10 > 9，退回且旧库不变。"""
    before = _legacy(client)
    resp = client.post(
        "/api/swap-orders",
        json={"order_no": "SO-BOUND-NO", "target_codes": PAIR_AB, "rewrite_cap": 9},
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "REJECTED"
    assert body["planned_total"] == 0
    assert body["actual_rewrites"] == 0
    reason = body["reject_reason"]
    assert "超过本单上限" in reason
    assert "下界为 10" in reason  # 已证实的准确下界
    assert _legacy(client) == before  # 旧库一个字节不动


def test_boundary_with_extra_supplementary_waybills(client):
    """直接给 D 站补 6 张（D=7），C=2：准确总笔数 = 2*2+7 = 11。

    cap=11 刚好够用并按准确票数排单执行；cap=10 差一笔，
    早退在数完参与站最后一张时给出下界 11。
    """
    _add_waybills(station_id=4, station_code="D004", n=6, prefix="WB-SUP-D")

    ok = client.post(
        "/api/swap-orders",
        json={"order_no": "SO-EDGE-11", "target_codes": PAIR_CD, "rewrite_cap": 11},
    )
    assert ok.status_code == 201, ok.text
    body = ok.json()
    assert body["status"] == "COMPLETED"
    assert body["planned_total"] == 11
    assert body["actual_rewrites"] == 11
    # 枢轴是票数较少的 C(2)：借码/还码各 2 笔，D 的搬站 7 笔
    assert body["plan"][0]["station_id"] == 3
    assert body["plan"][0]["rewrite_count"] == 2
    assert body["plan"][0]["kind"] == "borrow"
    assert body["plan"][1]["station_id"] == 4
    assert body["plan"][1]["rewrite_count"] == 7
    assert body["plan"][1]["kind"] == "shift"
    assert body["plan"][2]["station_id"] == 3
    assert body["plan"][2]["rewrite_count"] == 2
    assert body["plan"][2]["kind"] == "return"

    # 换码结果正确，运单归属不变、站码跟随
    legacy = _legacy(client)
    codes = {s["station_id"]: s["station_code"] for s in legacy["stations"]}
    assert codes == {1: "A001", 2: "B002", 3: "D004", 4: "C003"}
    assert legacy["free_code"] == "F000"
    for w in legacy["waybills"]:
        assert w["station_code"] == codes[w["station_id"]]


def test_early_exit_stops_counting_and_reports_conservative_bound(client):
    """A 站直接补录 500 张（A=503）：cap=50 时数到第 51 张即可证明超额。"""
    from app import quota

    _add_waybills(station_id=1, station_code="A001", n=500, prefix="WB-BIG-A")

    ev = quota.evaluate(PAIR_AB, 50)
    assert ev.ok is False
    assert ev.early_stopped is True
    assert ev.scanned_waybills == 51  # 第 51 张 A 票后 LB=51 > 50，立即停
    assert ev.lower_bound == 51
    # 真实最优总笔数 = 503 + 4 + min(503,4) = 511；早退下界是保守但充分的
    true_optimum = 503 + 4 + min(503, 4)
    assert ev.lower_bound < true_optimum
    assert "下界为 51" in ev.reject_reason
    assert "51 张" in ev.reject_reason

    # 走完整 API：同样早退退回，响应格式不变，旧库不动
    before = _legacy(client)
    resp = client.post(
        "/api/swap-orders",
        json={"order_no": "SO-EARLY-BIG", "target_codes": PAIR_AB, "rewrite_cap": 50},
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "REJECTED"
    assert body["plan"] == [] and body["total_steps"] == 0
    assert "下界为 51" in body["reject_reason"]
    assert _legacy(client) == before


# ---------------------------------------------------------------------------
# 快照一致性：计数期间直接补录
# ---------------------------------------------------------------------------
def test_counting_uses_snapshot_ignores_concurrent_direct_insert(client):
    """数票事务开启后、数到第一张时另一连接直接补录：快照计数不含新票。"""
    from app import database, quota

    path = _legacy_path()

    def on_tick(counts, scanned, lower_bound):
        if scanned == 1:
            # 模拟运维直接往旧库补录一张 A 站运单并提交
            writer = sqlite3.connect(path, timeout=10)
            try:
                writer.execute(
                    "INSERT INTO waybills(waybill_no, station_id, station_code) "
                    "VALUES ('WB-INTERLEAVE-1', 1, 'A001')"
                )
                writer.commit()
            finally:
                writer.close()

    with database.legacy_conn() as lg:
        lg.execute("BEGIN")
        result = quota.count_pair_waybills(
            lg, [(1, 2)], cap=10**9, on_tick=on_tick
        )
        lg.execute("COMMIT")

    # 快照仍是种子票数 A=3/B=4，共数 7 张，未早退
    assert result.counts == {1: 3, 2: 4}
    assert result.scanned == 7
    assert result.early_stopped is False

    # 新连接能看到那张交错补录的票
    with sqlite3.connect(path) as fresh:
        n_a = fresh.execute(
            "SELECT COUNT(*) FROM waybills WHERE station_id = 1"
        ).fetchone()[0]
    assert n_a == 4


# ---------------------------------------------------------------------------
# 登记前旧库又有提交：重判 / 重试
# ---------------------------------------------------------------------------
def test_pre_registration_commit_triggers_rejudge_on_new_data(client, monkeypatch):
    """第一次快照评估后旧库被补录 5 张 A 票；登记前指纹复核发现变化，
    第二轮按新数据重判（A=8/B=4，准确 16 笔）并登记执行，不留旧方案。"""
    import app.quota as quota

    real_evaluate = quota.evaluate
    calls = {"n": 0}

    def patched_evaluate(target_codes, cap):
        ev = real_evaluate(target_codes, cap)
        calls["n"] += 1
        if calls["n"] == 1:
            # 快照已结束、登记尚未开始：直接补录 5 张 A 站运单
            with sqlite3.connect(_legacy_path(), timeout=10) as writer:
                for i in range(5):
                    writer.execute(
                        "INSERT INTO waybills(waybill_no, station_id, station_code) "
                        "VALUES (?, 1, 'A001')",
                        (f"WB-RJ-{i:03d}",),
                    )
                writer.commit()
        return ev

    monkeypatch.setattr(quota, "evaluate", patched_evaluate)

    resp = client.post(
        "/api/swap-orders",
        json={"order_no": "SO-REJUDGE", "target_codes": PAIR_AB, "rewrite_cap": 50},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "COMPLETED"
    assert calls["n"] == 2  # 第一轮旧快照作废，第二轮按新数据通过
    # 新票数 A=8、B=4：枢轴为较少的 B(4)，总笔数 = 4*2 + 8 = 16
    assert body["planned_total"] == 16
    assert body["actual_rewrites"] == 16

    legacy = _legacy(client)
    codes = {s["station_id"]: s["station_code"] for s in legacy["stations"]}
    assert codes[1] == "B002" and codes[2] == "A001"
    a_count = next(s["waybill_count"] for s in legacy["stations"] if s["station_id"] == 1)
    assert a_count == 8  # 原 3 + 补录 5，全部随站换码
    for w in legacy["waybills"]:
        assert w["station_code"] == codes[w["station_id"]]


def test_repeated_pre_registration_commits_returns_409_without_order(
    client, monkeypatch
):
    """每轮快照后旧库都有新提交：3 轮重判仍竞争 -> 409 提示重试，
    进度库中不留下该单号（更没有 RUNNING 单）。"""
    import app.database as database
    import app.quota as quota

    real_evaluate = quota.evaluate
    calls = {"n": 0}

    def patched_evaluate(target_codes, cap):
        ev = real_evaluate(target_codes, cap)
        calls["n"] += 1
        with sqlite3.connect(_legacy_path(), timeout=10) as writer:
            writer.execute(
                "INSERT INTO waybills(waybill_no, station_id, station_code) "
                "VALUES (?, 1, 'A001')",
                (f"WB-RACE-{calls['n']:03d}",),
            )
            writer.commit()
        return ev

    monkeypatch.setattr(quota, "evaluate", patched_evaluate)

    resp = client.post(
        "/api/swap-orders",
        json={"order_no": "SO-RACE", "target_codes": PAIR_AB, "rewrite_cap": 50},
    )
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert "重试" in detail
    assert calls["n"] == 3

    with database.app_conn() as ap:
        row = ap.execute(
            "SELECT COUNT(*) FROM swap_orders WHERE order_no = ?", ("SO-RACE",)
        ).fetchone()
        running = ap.execute(
            "SELECT COUNT(*) FROM swap_orders WHERE status = 'RUNNING'"
        ).fetchone()[0]
    assert row[0] == 0
    assert running == 0
