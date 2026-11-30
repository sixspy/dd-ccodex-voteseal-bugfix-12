"""BUGFIX-12 栈后（争用）：空桩失败写互斥，败方禁成功。

两路并发抢同一 queue 的“空桩失败写”：
  - 胜方拿到 execute:{queue_id} 互斥，走完空桩 501 失败路径，落且只落一条影子；
  - 败方必须 409，禁止成功、禁止再落任何回执。
本栈核“双成”假绿：任何情况下同队列并发不得出现两个成功响应。
"""
from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

DB = ROOT / "data" / "test_bugfix12_race.db"
dbmod.DB_PATH = DB
if DB.exists():
    DB.unlink()

from app import app  # noqa: E402

OFFICIAL = "official"
SHADOW = "shadow_blocked"


@pytest.fixture(scope="module")
def client():
    saved_path = dbmod.DB_PATH
    dbmod.DB_PATH = DB
    if DB.exists():
        DB.unlink()
    dbmod.init_db()
    # 夹具对齐：把种子 TL-001 的 ETA 拨到过去（仅测试库），不动业务代码
    with dbmod.connect() as conn:
        conn.execute("UPDATE timelock_queue SET eta_at=0 WHERE id=1")
        conn.commit()
    with TestClient(app) as c:
        yield c
    dbmod.DB_PATH = saved_path


def _token(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def test_concurrent_failed_execution_mutex_loser_cannot_succeed(client):
    """双路并发抢同一空桩失败写：恰好一胜一负，败方禁成功。"""
    token = _token(client)
    headers = {"Authorization": f"Bearer {token}"}

    # 预备 ready 队列（种子 TL-001 / proposal 3）
    r = client.post("/api/timelock/1/mark-ready", headers=headers)
    assert r.status_code == 200, r.text

    with dbmod.connect() as conn:
        off_before = conn.execute(
            "SELECT COUNT(*) c FROM execution_receipts WHERE status=?", (OFFICIAL,)
        ).fetchone()["c"]
        shadow_before = conn.execute(
            "SELECT COUNT(*) c FROM execution_receipts WHERE status=? AND queue_id=1", (SHADOW,)
        ).fetchone()["c"]

    barrier = threading.Barrier(2)
    results = []
    results_lock = threading.Lock()

    def worker(slot):
        h = {"Authorization": f"Bearer {token}"}
        barrier.wait()  # 同时放枪，最大化抢锁重叠
        rr = client.post(
            "/api/execute",
            headers=h,
            json={"code": f"RX-RACE-{slot}-{int(time.time()*1000)}", "queue_id": 1, "note": f"竞态{slot}"},
        )
        with results_lock:
            results.append((slot, rr.status_code))

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(worker, i) for i in (1, 2)]
        for f in futs:
            f.result(timeout=30)

    statuses = sorted(code for _, code in results)
    assert len(results) == 2

    # 胜方 501（空桩失败），败方 409（争用）；禁止双成（两个 2xx）
    success = [c for c in statuses if 200 <= c < 300]
    assert success == [], f"空桩未就绪不得有成功响应：{statuses}"
    assert 501 in statuses, f"必须有一路真实走到空桩 501：{statuses}"
    assert 409 in statuses, f"败方必须被互斥挡回 409：{statuses}"
    assert statuses == [409, 501]

    # 正式回执零增
    with dbmod.connect() as conn:
        off_after = conn.execute(
            "SELECT COUNT(*) c FROM execution_receipts WHERE status=?", (OFFICIAL,)
        ).fetchone()["c"]
        shadow_rows = conn.execute(
            "SELECT code FROM execution_receipts WHERE status=? AND queue_id=1", (SHADOW,)
        ).fetchall()
        q = conn.execute("SELECT status, executed_at FROM timelock_queue WHERE id=1").fetchone()
        p = conn.execute("SELECT status FROM proposals WHERE id=3").fetchone()
        open_locks = conn.execute(
            "SELECT COUNT(*) c FROM resource_locks WHERE resource_key=?", ("execute:1",)
        ).fetchone()["c"]

    assert off_after == off_before, "并发失败后 official 必须零增"
    assert len(shadow_rows) == shadow_before + 1, "胜方只落一条影子，败方不得补落"
    assert q["status"] == "ready" and q["executed_at"] is None
    assert p["status"] == "queued"
    assert open_locks == 0, "失败路径释放后不得残留互斥锁"


def _fresh_ready_queue(client, token, round_idx):
    """每轮新造 passed -> queued -> ready 队列，避免复用上一轮已推进的队列。

    种子提案 2（PROP-PASSED）首轮可能已被他栈消费，这里直接在测试库内
    落一条独立 passed 提案再入队（仅测试夹具数据，不动业务代码）。
    """
    h = {"Authorization": f"Bearer {token}"}
    pid = 1000 + round_idx
    with dbmod.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO proposals(id,code,council_id,snapshot_id,title,body,"
            "calldata_digest,status,author,yes_power,no_power,abstain_power,published_at,"
            "voting_ends_at,created_at,note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, f"PROP-RACE-{round_idx}", 1, 1, "竞态提案", "x", f"cd_race_{round_idx}",
             "passed", "admin", 100, 0, 0, None, None, time.time(), ""),
        )
        conn.commit()
    r = client.post("/api/timelock/enqueue", headers=h,
                    json={"code": f"TL-RACE-{round_idx}-{int(time.time()*1000)}",
                          "proposal_id": pid, "note": f"竞态队列{round_idx}"})
    assert r.status_code == 200, r.text
    qid = r.json()["id"]
    # 夹具对齐：新入队 ETA 尚未到期，测试内拨到过去以便 mark-ready
    with dbmod.connect() as conn:
        conn.execute("UPDATE timelock_queue SET eta_at=0 WHERE id=?", (qid,))
        conn.commit()
    r = client.post(f"/api/timelock/{qid}/mark-ready", headers=h)
    assert r.status_code == 200, r.text
    return qid, pid


def test_repeated_race_never_double_success(client):
    """连压多轮，每一轮都满足：无成功、影子至多 +1、败方 409。"""
    token = _token(client)

    def once(round_idx):
        qid, _ = _fresh_ready_queue(client, token, round_idx)
        barrier = threading.Barrier(2)
        out = []
        lock = threading.Lock()

        def worker(slot):
            h = {"Authorization": f"Bearer {token}"}
            barrier.wait()
            rr = client.post(
                "/api/execute",
                headers=h,
                json={"code": f"RX-RR-{round_idx}-{slot}-{int(time.time()*1000)}",
                      "queue_id": qid, "note": f"连压{round_idx}-{slot}"},
            )
            with lock:
                out.append(rr.status_code)

        with ThreadPoolExecutor(max_workers=2) as pool:
            fs = [pool.submit(worker, s) for s in (1, 2)]
            for f in fs:
                f.result(timeout=30)
        return qid, sorted(out)

    for i in range(3):
        qid, codes = once(i)
        assert not any(200 <= c < 300 for c in codes), f"第{i}轮出现成功：{codes}"
        assert codes == [409, 501], f"第{i}轮必须一负一争用：{codes}"
        # 每轮胜方只落一条影子，败方零落
        with dbmod.connect() as conn:
            n_shadow = conn.execute(
                "SELECT COUNT(*) c FROM execution_receipts WHERE status=? AND queue_id=?",
                (SHADOW, qid),
            ).fetchone()["c"]
            n_official = conn.execute(
                "SELECT COUNT(*) c FROM execution_receipts WHERE status=? AND queue_id=?",
                (OFFICIAL, qid),
            ).fetchone()["c"]
        assert n_shadow == 1 and n_official == 0
