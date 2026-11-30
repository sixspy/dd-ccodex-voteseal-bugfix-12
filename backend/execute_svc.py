"""执行回执。

BUGFIX-12「空桩失败后仍落正式回执」
甲路径（空桩失败）：l1_rpc 未就绪 => HTTP 501，正式回执零增、时锁/提案零改，
                   只落一条 status='shadow_blocked' 的影子回执并配审计，立即 return。
乙路径（桥接就绪）：审计落 stub.l1_ready 后方可落 status='official' 正式回执。
两路严格隔离，禁止第三路；失败路径不得继续往下写正式回执。

并发「空桩失败写互斥」：同一 queue 的并发执行只许一胜一负，败方 409 禁成功。
两道闸：① 单连接 BEGIN IMMEDIATE 以库写锁串行化获锁，后来者读到锁行即 409；
② 影子防接手闸——同一队列一旦落过 shadow_blocked，后续执行一律 409，
不依赖锁释放的尾延迟时序，杜绝双成与双影子。
"""
from __future__ import annotations

import hashlib
import sqlite3
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list
from policies import assert_proposal_status, assert_queue_status
from stubs_svc import L1_FAIL_HTTP, l1_bridge_ready

router = APIRouter(prefix="/api/execute", tags=["execute"])

OFFICIAL = "official"
SHADOW = "shadow_blocked"


class ExecuteIn(BaseModel):
    code: str
    queue_id: int
    note: str = ""


def _unique_code(prefix: str) -> str:
    return f"{prefix}-{int(time.time() * 1000)}-{hashlib.sha1(str(time.time_ns()).encode()).hexdigest()[:6]}"


def _execute_conn():
    """执行连接：给足 busy_timeout，让并发后来者等待写锁而非立即 database is locked。"""
    conn = connect()
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


@router.get("/receipts")
def list_receipts(user=Depends(current_user)):
    with connect() as conn:
        return rows_to_list(
            conn.execute("SELECT * FROM execution_receipts ORDER BY id DESC").fetchall()
        )


@router.post("")
def execute(body: ExecuteIn, user=Depends(require_roles("admin", "delegate"))):
    key = f"execute:{body.queue_id}"
    # 锁持有者按“用户 + 每请求令牌”区分：同一用户的并发请求也是不同持有者
    holder = f"{user['username']}:{uuid.uuid4().hex[:12]}"

    conn = _execute_conn()
    committed = False
    rid = None
    try:
        # BEGIN IMMEDIATE 立即拿库写锁；后来者在此阻塞，直到胜方事务结束
        conn.execute("BEGIN IMMEDIATE")
        owner = conn.execute(
            "SELECT holder FROM resource_locks WHERE resource_key=?", (key,)
        ).fetchone()
        if owner is not None:
            # 后来者拿到写锁时胜方锁行仍在（同一把库写锁串行化），确定性判负
            conn.rollback()
            raise HTTPException(409, "执行争用中")
        conn.execute(
            "INSERT INTO resource_locks(resource_key,holder,reason,created_at) "
            "VALUES(?,?,?,?)",
            (key, holder, "execute", time.time()),
        )

        q = conn.execute(
            "SELECT * FROM timelock_queue WHERE id=?", (body.queue_id,)
        ).fetchone()
        assert_queue_status(q, "ready")
        prop = conn.execute(
            "SELECT * FROM proposals WHERE id=?", (q["proposal_id"],)
        ).fetchone()
        assert_proposal_status(prop, "queued")
        if conn.execute(
            "SELECT 1 FROM execution_receipts WHERE proposal_id=? AND status=?",
            (prop["id"], OFFICIAL),
        ).fetchone():
            raise HTTPException(409, "已有正式执行回执")
        # 防接手闸：该队列若已被一次空桩失败落过影子，后续执行一律按争用挡回，
        # 不依赖锁释放时序，确保同一队列的失败写只发生一次（败方禁成功、禁双影子）
        if conn.execute(
            "SELECT 1 FROM execution_receipts WHERE queue_id=? AND status=?",
            (body.queue_id, SHADOW),
        ).fetchone():
            raise HTTPException(409, "该队列已有空桩失败影子回执，执行争用中")

        now = time.time()

        # ===== 甲路径：一层桥空桩失败 => 拒写正式回执，只留影子，立即 return =====
        if not l1_bridge_ready(conn):
            shadow_code = _unique_code("RX-SHADOW")
            conn.execute(
                "INSERT INTO execution_receipts(code,proposal_id,queue_id,status,"
                "tx_digest,executed_by,created_at,note) VALUES(?,?,?,?,?,?,?,?)",
                (
                    shadow_code,
                    prop["id"],
                    body.queue_id,
                    SHADOW,
                    f"l1_rpc:{L1_FAIL_HTTP}",
                    user["username"],
                    now,
                    body.note or "空桩失败，正式回执拒写",
                ),
            )
            # 跨表账实：影子回执配失败审计，时间线可联查
            audit(
                conn,
                user["username"],
                "execute.shadow_blocked",
                shadow_code,
                f"l1_rpc HTTP {L1_FAIL_HTTP} 空桩未实现，正式回执零增 queue={body.queue_id}",
            )
            # 失败路径：影子+审计+本请求锁清理在同一事务提交，随后 return 501，
            # 不继续写任何 official；防接手闸（shadow 已落库）阻止后续并发重复失败写
            conn.execute(
                "DELETE FROM resource_locks WHERE resource_key=? AND holder=?",
                (key, holder),
            )
            conn.commit()
            committed = True
            raise HTTPException(
                L1_FAIL_HTTP, "l1_rpc 空桩未实现，禁止写正式回执（已落影子回执）"
            )

        # ===== 乙路径：桥接就绪，方可落正式回执 =====
        digest = hashlib.sha256(
            f"{prop['calldata_digest']}:{body.code}:{time.time()}".encode()
        ).hexdigest()[:32]
        cur = conn.execute(
            "INSERT INTO execution_receipts(code,proposal_id,queue_id,status,tx_digest,"
            "executed_by,created_at,note) VALUES(?,?,?,?,?,?,?,?)",
            (
                body.code,
                prop["id"],
                body.queue_id,
                OFFICIAL,
                digest,
                user["username"],
                now,
                body.note,
            ),
        )
        conn.execute(
            "UPDATE timelock_queue SET status='executed', executed_at=? WHERE id=?",
            (now, body.queue_id),
        )
        conn.execute(
            "UPDATE proposals SET status='executed' WHERE id=?", (prop["id"],)
        )
        audit(conn, user["username"], "execute.official", body.code, digest)
        conn.execute(
            "DELETE FROM resource_locks WHERE resource_key=? AND holder=?",
            (key, holder),
        )
        conn.commit()
        committed = True
        rid = cur.lastrowid
    except HTTPException:
        # 业务语义异常（409/501）：已提交的不回滚，仅回滚未提交事务后透传
        if not committed:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
        raise
    except sqlite3.Error as exc:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise HTTPException(409, "执行争用中") from exc
    finally:
        # 未提交的异常路径回滚；已提交路径的锁行已在事务内清理，这里只关连接
        if not committed:
            try:
                conn.rollback()
                conn.execute(
                    "DELETE FROM resource_locks WHERE resource_key=? AND holder=?",
                    (key, holder),
                )
                conn.commit()
            except sqlite3.Error:
                pass
        conn.close()

    with connect() as ro:
        return row_to_dict(
            ro.execute(
                "SELECT * FROM execution_receipts WHERE id=?", (rid,)
            ).fetchone()
        )
