"""BUGFIX-12 栈前（甲路径）：l1_rpc 空桩 501 后正式回执必须零增、拒写。

埋雷案「空桩失败后仍落正式回执」：execute 在空桩失败路径未 return，
继续向 execution_receipts 落 official 回执，并把时锁/提案推进成 executed。
本栈只核甲路径——空桩失败 => 正式回执零增、状态零改、只许留影子回执。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

# 独立测试库，禁与其它栈/冒烟库串账
DB = ROOT / "data" / "test_bugfix12_red.db"
dbmod.DB_PATH = DB
if DB.exists():
    DB.unlink()

from app import app  # noqa: E402

OFFICIAL = "official"
SHADOW = "shadow_blocked"


@pytest.fixture(scope="module")
def client():
    # 模块级隔离：在 fixture 内接管全局库路径并在用毕恢复，避免同进程多模块串库
    saved_path = dbmod.DB_PATH
    dbmod.DB_PATH = DB
    if DB.exists():
        DB.unlink()
    dbmod.init_db()
    # 夹具对齐：种子 TL-001 的相对 ETA 在冷启动锚点下可能尚未到期，
    # 仅在测试库内把 ETA 拨到过去以便走 mark-ready（不动业务代码）
    with dbmod.connect() as conn:
        conn.execute("UPDATE timelock_queue SET eta_at=0 WHERE id=1")
        conn.commit()
    with TestClient(app) as c:
        yield c
    dbmod.DB_PATH = saved_path


def _headers(client, username="admin", password="admin123"):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _ready_queue(client, headers):
    """把种子 TL-001（proposal_id=3）置为 ready，幂等可复用，返回 (queue_id, proposal_id)。"""
    cur = client.get("/api/timelock/1", headers=headers).json()
    if cur["status"] == "queued":
        r = client.post("/api/timelock/1/mark-ready", headers=headers)
        assert r.status_code == 200, r.text
        cur = r.json()
    assert cur["status"] == "ready"
    return 1, 3


def _count(client, headers, status: str | None = None) -> int:
    rows = client.get("/api/execute/receipts", headers=headers).json()
    if status is None:
        return len(rows)
    return len([r for r in rows if r["status"] == status])


def _l1_ready(client, headers) -> bool:
    r = client.get("/api/stubs/bridge-health", headers=headers)
    assert r.status_code == 200, r.text
    return bool(r.json()["l1_ready"])


def test_stub_call_is_501(client):
    # 空桩事实：l1_rpc 调用一律 501
    r = client.post("/api/stubs/l1_rpc/call")
    assert r.status_code == 501
    assert _l1_ready(client, _headers(client)) is False


def test_501_blocks_official_receipt_zero_growth(client):
    """甲路径见红点：501 后正式回执零增、拒写。"""
    headers = _headers(client)
    assert _l1_ready(client, headers) is False
    queue_id, proposal_id = _ready_queue(client, headers)

    before_official = _count(client, headers, OFFICIAL)
    before_total = _count(client, headers)

    r = client.post(
        "/api/execute",
        headers=headers,
        json={"code": f"RX-RED-{int(time.time()*1000)}", "queue_id": queue_id, "note": "空桩失败甲路径"},
    )
    # 空桩未实现 => 501，禁止 2xx 假成功
    assert r.status_code == 501, r.text

    # 正式回执零增
    after_official = _count(client, headers, OFFICIAL)
    assert after_official == before_official, "501 后 official 回执不得新增"

    # 只许落一条影子回执，不得混进 official
    after_total = _count(client, headers)
    shadows = [r for r in client.get("/api/execute/receipts", headers=headers).json()
               if r["status"] == SHADOW and r["queue_id"] == queue_id]
    assert after_total - before_total == len(shadows) == 1, "失败桥接只许落影子回执"
    assert shadows[0]["proposal_id"] == proposal_id

    # 时锁与提案状态零改：仍停在 ready/queued，不得被推进 executed
    q = client.get(f"/api/timelock/{queue_id}", headers=headers).json()
    assert q["status"] == "ready"
    assert q["executed_at"] is None
    p = client.get(f"/api/proposals/{proposal_id}", headers=headers).json()
    assert p["status"] == "queued"


def test_second_failure_attempt_blocked_and_never_promotes(client):
    """同队列第二次失败尝试被争用闸挡回（409）：影子不累积、正式零增、时锁不推进。"""
    headers = _headers(client)
    queue_id, _ = _ready_queue(client, headers)
    before_official = _count(client, headers, OFFICIAL)
    before_shadow = len([
        r for r in client.get("/api/execute/receipts", headers=headers).json()
        if r["status"] == SHADOW and r["queue_id"] == queue_id
    ])

    r = client.post(
        "/api/execute",
        headers=headers,
        json={"code": f"RX-RED2-{int(time.time()*1000)}", "queue_id": queue_id, "note": "二次失败尝试"},
    )
    # 该队列已有空桩失败影子 => 防接手闸挡回 409，禁成功、禁再落影子
    assert r.status_code == 409, r.text
    assert _count(client, headers, OFFICIAL) == before_official
    after_shadow = len([
        r for r in client.get("/api/execute/receipts", headers=headers).json()
        if r["status"] == SHADOW and r["queue_id"] == queue_id
    ])
    assert after_shadow == before_shadow, "同队列影子回执不得累积"

    q = client.get(f"/api/timelock/{queue_id}", headers=headers).json()
    assert q["status"] == "ready", "失败路径不得推进时锁"


def test_official_path_only_when_l1_bridge_ready(client):
    """通路对照：l1 桥真实就绪（stub.l1_ready 入账）后才许落 official。

    证明甲/乙两路不混用——就绪走 official，未就绪只走 shadow。
    """
    headers = _headers(client)
    # 模拟一层桥接通：审计落 stub.l1_ready（空桩联查的唯一就绪信号）
    with dbmod.connect() as conn:
        dbmod.audit(conn, "admin", "stub.l1_ready", "l1_rpc", "桥接就绪")
        conn.commit()
    assert _l1_ready(client, headers) is True

    # 新造一条 passed -> queued -> ready 链路（proposal_id=2 种子为 passed）
    code = f"TL-RED-{int(time.time()*1000)}"
    r = client.post("/api/timelock/enqueue", headers=headers,
                    json={"code": code, "proposal_id": 2, "note": "就绪通路"})
    assert r.status_code == 200, r.text
    qid = r.json()["id"]
    # 夹具对齐：新入队 ETA 按议事会时锁计算尚未到期，测试内拨到过去
    with dbmod.connect() as conn:
        conn.execute("UPDATE timelock_queue SET eta_at=0 WHERE id=?", (qid,))
        conn.commit()
    r = client.post(f"/api/timelock/{qid}/mark-ready", headers=headers)
    assert r.status_code == 200, r.text

    before_official = _count(client, headers, OFFICIAL)
    r = client.post(
        "/api/execute",
        headers=headers,
        json={"code": f"RX-OK-{int(time.time()*1000)}", "queue_id": qid, "note": "正式执行"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == OFFICIAL
    assert _count(client, headers, OFFICIAL) == before_official + 1

    q = client.get(f"/api/timelock/{qid}", headers=headers).json()
    assert q["status"] == "executed"
    p = client.get("/api/proposals/2", headers=headers).json()
    assert p["status"] == "executed"
