"""审计查询。"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from auth import current_user
from db import connect, rows_to_list

router = APIRouter(prefix="/api/audit", tags=["audit"])


@router.get("")
def list_audit(limit: int = 100, user=Depends(current_user)):
    limit = max(1, min(limit, 500))
    with connect() as conn:
        return rows_to_list(
            conn.execute(
                "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        )


@router.get("/stub-shadow-reconcile")
def stub_shadow_reconcile(user=Depends(current_user)):
    """BUGFIX-12 空桩联查跨表账实：每条影子回执必须配对一条失败审计。

    账实落库核对：shadow_blocked 回执 LEFT JOIN execute.shadow_blocked 审计，
    缺审计配对即账实不符（matched=False），供验收只看失败路径证据。
    """
    with connect() as conn:
        rows = rows_to_list(
            conn.execute(
                "SELECT r.id AS receipt_id, r.code AS receipt_code, r.proposal_id, "
                "r.queue_id, r.status, r.tx_digest, r.executed_by, r.created_at, "
                "a.code AS audit_code, a.action AS audit_action, "
                "CASE WHEN a.id IS NULL THEN 0 ELSE 1 END AS matched "
                "FROM execution_receipts r LEFT JOIN audit_logs a "
                "ON a.action='execute.shadow_blocked' AND a.target=r.code "
                "WHERE r.status='shadow_blocked' ORDER BY r.id DESC"
            ).fetchall()
        )
        unmatched = [r for r in rows if not r["matched"]]
        return {
            "shadow_total": len(rows),
            "matched_total": len(rows) - len(unmatched),
            "all_matched": not unmatched,
            "rows": rows,
        }
