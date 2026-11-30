"""历史检索。"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from auth import current_user
from db import connect, rows_to_list

router = APIRouter(prefix="/api/history", tags=["history"])


@router.get("/timeline")
def timeline(limit: int = 50, user=Depends(current_user)):
    limit = max(1, min(limit, 200))
    with connect() as conn:
        audits = rows_to_list(
            conn.execute(
                "SELECT code, actor, action, target, detail, created_at, 'audit' AS kind "
                "FROM audit_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        )
        # BUGFIX-12：影子回执显形为 shadow 阻断事件，正式回执才是 receipt/execute；
        # 失败桥接不得在时间线伪装成已执行
        receipts = rows_to_list(
            conn.execute(
                "SELECT code, executed_by AS actor, "
                "CASE WHEN status='shadow_blocked' THEN 'execute.shadow_blocked' "
                "ELSE 'execute' END AS action, "
                "printf('proposal:%s', proposal_id) AS target, "
                "CASE WHEN status='shadow_blocked' "
                "THEN printf('l1_rpc HTTP 501 阻断：%s', tx_digest) "
                "ELSE tx_digest END AS detail, created_at, "
                "CASE WHEN status='shadow_blocked' THEN 'shadow' ELSE 'receipt' END AS kind "
                "FROM execution_receipts ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        )
        vetoes = rows_to_list(
            conn.execute(
                "SELECT code, guardian AS actor, 'veto' AS action, "
                "printf('proposal:%s', proposal_id) AS target, reason AS detail, created_at, "
                "'veto' AS kind FROM veto_records ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        )
        merged = audits + receipts + vetoes
        merged.sort(key=lambda x: x.get("created_at") or 0, reverse=True)
        return merged[:limit]
