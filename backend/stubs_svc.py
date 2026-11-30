"""外部空桩：一层 RPC 与 Snapshot 预言机。

BUGFIX-12「空桩失败后仍落正式回执」
- l1_rpc 未接通时调用一律 501；是否就绪以审计日志中的 stub.l1_ready 为唯一信号。
- 桥健康端点如实暴露失败证据（501 / 未就绪），禁止把失败桥接呈现成已执行假绿。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from auth import current_user
from db import connect

router = APIRouter(prefix="/api/stubs", tags=["stubs"])

L1_FAIL_HTTP = 501
L1_READY_ACTION = "stub.l1_ready"


def l1_bridge_ready(conn) -> bool:
    """空桩联查：一层桥仅在审计落 stub.l1_ready 后视为就绪。"""
    row = conn.execute(
        "SELECT 1 FROM audit_logs WHERE action=? LIMIT 1", (L1_READY_ACTION,)
    ).fetchone()
    return row is not None


@router.get("")
def list_stubs():
    with connect() as conn:
        ready = l1_bridge_ready(conn)
    return [
        {
            "name": "l1_rpc",
            "title": "一层 RPC 桥",
            "status": "ready" if ready else "stub",
            "note": "已接通主网节点" if ready else "未接通主网节点，调用一律 501",
            # 显式失败证据：未就绪时把 501 摆到台面上，前端不得渲染成成功态
            "fail_evidence": "" if ready else f"HTTP {L1_FAIL_HTTP} l1_rpc 空桩未实现",
            "l1_http": 200 if ready else L1_FAIL_HTTP,
        },
        {
            "name": "snapshot_oracle",
            "title": "链下 Snapshot 预言机",
            "status": "stub",
            "note": "链下空间投票源未实现，调用一律 501",
            "fail_evidence": "HTTP 501 snapshot_oracle 空桩未实现",
            "l1_http": None,
        },
    ]


@router.get("/bridge-health")
def bridge_health(user=Depends(current_user)):
    """桥健康：失败路径如实报 501/未就绪，供空桩页与执行页空桩联查。"""
    with connect() as conn:
        ready = l1_bridge_ready(conn)
        shadow_count = conn.execute(
            "SELECT COUNT(*) c FROM execution_receipts WHERE status='shadow_blocked'"
        ).fetchone()["c"]
        official_count = conn.execute(
            "SELECT COUNT(*) c FROM execution_receipts WHERE status='official'"
        ).fetchone()["c"]
    return {
        "l1_ready": ready,
        "l1_rpc_status": "ready" if ready else "stub",
        "l1_http": 200 if ready else L1_FAIL_HTTP,
        "fail_evidence": "" if ready else f"HTTP {L1_FAIL_HTTP} l1_rpc 空桩未实现，正式回执拒写",
        "shadow_blocked_receipts": shadow_count,
        "official_receipts": official_count,
    }


@router.post("/l1_rpc/call")
def l1_rpc_call():
    # BUGFIX-12：空桩就是空桩，501 失败，不允许任何调用方把它当成功
    raise HTTPException(L1_FAIL_HTTP, "l1_rpc 空桩未实现")


@router.post("/snapshot_oracle/pull")
def snapshot_oracle_pull():
    raise HTTPException(501, "snapshot_oracle 空桩未实现")
