"""BUGFIX-12 栈中（乙路径假绿）：空桩页把失败桥接当成已执行。

埋雷点：stubs 页只展示静态 status=stub，却不交代失败桥接的真实账
（l1_rpc 501、影子回执、正式回执零增），容易把失败误读成“已执行假绿”。
本栈核乙路径：失败桥接只落影子回执、正式零改，且桥状态如实暴露失败证据。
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

DB = ROOT / "data" / "test_bugfix12_fake.db"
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


def _headers(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _counts(client, headers):
    rows = client.get("/api/execute/receipts", headers=headers).json()
    return (
        len([r for r in rows if r["status"] == OFFICIAL]),
        len([r for r in rows if r["status"] == SHADOW]),
    )


def test_bridge_health_reports_failure_not_fake_green(client):
    """桥健康端点必须如实说 l1 未就绪，禁止把失败桥接报成 ready/executed。"""
    headers = _headers(client)
    r = client.get("/api/stubs/bridge-health", headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["l1_ready"] is False
    # l1_rpc 状态不得伪装成 ok/ready/executed
    assert str(body["l1_rpc_status"]).lower() not in {"ok", "ready", "executed", "online"}
    # 必须显式带出 501 失败语义，前端才能显示“失败/阻断”而不是绿
    assert body["l1_http"] == 501


def test_stubs_listing_keeps_stub_state_with_failure_evidence(client):
    """空桩清单仍标 stub，但要附失败证据，不允许出现成功态措辞。"""
    r = client.get("/api/stubs")
    assert r.status_code == 200, r.text
    l1 = next(s for s in r.json() if s["name"] == "l1_rpc")
    assert l1["status"] == "stub"
    assert "501" in str(l1.get("fail_evidence", "")) or "501" in str(l1.get("note", ""))


def test_failed_bridge_writes_only_shadow_and_cross_table_matches(client):
    """乙路径见红点：失败桥接只落影子回执；影子账与审计账跨表对得上。"""
    headers = _headers(client)
    r = client.post("/api/timelock/1/mark-ready", headers=headers)
    assert r.status_code == 200, r.text

    off_before, shadow_before = _counts(client, headers)

    r = client.post(
        "/api/execute",
        headers=headers,
        json={"code": f"RX-FAKE-{int(time.time()*1000)}", "queue_id": 1, "note": "失败桥接"},
    )
    assert r.status_code == 501, r.text

    # 正式零改
    off_after, shadow_after = _counts(client, headers)
    assert off_after == off_before, "失败桥接不得新增 official"
    assert shadow_after == shadow_before + 1, "失败桥接只许新增影子回执"

    # 跨表账实：影子回执在 execution_receipts 落库，且审计有对应失败动作
    with dbmod.connect() as conn:
        shadow = conn.execute(
            "SELECT * FROM execution_receipts WHERE status=? AND queue_id=1 ORDER BY id DESC LIMIT 1",
            (SHADOW,),
        ).fetchone()
        assert shadow is not None, "影子回执必须真实落库，不是页角标"
        audit_row = conn.execute(
            "SELECT 1 FROM audit_logs WHERE action='execute.shadow_blocked' AND target=? LIMIT 1",
            (shadow["code"],),
        ).fetchone()
        assert audit_row is not None, "影子回执必须有跨表审计动作配对"
        # 时锁/提案账实零改
        q = conn.execute("SELECT status, executed_at FROM timelock_queue WHERE id=1").fetchone()
        assert q["status"] == "ready" and q["executed_at"] is None
        p = conn.execute("SELECT status FROM proposals WHERE id=3").fetchone()
        assert p["status"] == "queued"


def test_shadow_receipt_never_renders_as_official_timeline_event(client):
    """时间线里影子事件必须显形为阻断，不得伪装成 execute 成功回执。"""
    headers = _headers(client)
    rows = client.get("/api/history/timeline", headers=headers).json()
    shadow_events = [r for r in rows if r.get("kind") == "shadow"]
    assert shadow_events, "失败桥接必须在时间线留阻断痕"
    for ev in shadow_events:
        assert ev["action"] != "execute", "影子事件不得冒充正式 execute"
        assert "501" in str(ev["detail"]) or "shadow" in str(ev["action"]).lower()
    # 同队列没有任何 official 成功事件混进来
    assert not [r for r in rows if r.get("kind") == "receipt" and r.get("target") == "proposal:3"]
