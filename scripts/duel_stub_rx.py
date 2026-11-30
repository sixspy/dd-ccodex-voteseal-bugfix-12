"""BUGFIX-12 打压脚本 duel_stub_rx：空桩失败写互斥。

双路并发抢同一 queue 的执行（l1_rpc 空桩 501 场景）：
  - 严禁出现两个成功响应（双成）；
  - 胜方 501 落且只落一条 shadow_blocked，败方 409 零落回执；
  - official 正式回执零增，时锁/提案状态零改，锁不残留。

用法（仓库根目录，依赖已装）：
  python scripts/duel_stub_rx.py [轮数，默认 20]
脚本独立建库，不污染业务数据；退出码非 0 即打压失败。
"""
from __future__ import annotations

import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import db as dbmod  # noqa: E402

DB = ROOT / "data" / "duel_stub_rx.db"
dbmod.DB_PATH = DB
if DB.exists():
    DB.unlink()

from fastapi.testclient import TestClient  # noqa: E402

from app import app  # noqa: E402

OFFICIAL = "official"
SHADOW = "shadow_blocked"


def main(rounds: int = 20) -> int:
    dbmod.init_db()
    failures: list[str] = []
    with TestClient(app) as client:
        token = client.post(
            "/api/auth/login", json={"username": "admin", "password": "admin123"}
        ).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        # 种子 TL-001 / proposal 3，ETA 拨到过去并标 ready
        with dbmod.connect() as conn:
            conn.execute("UPDATE timelock_queue SET eta_at=0 WHERE id=1")
            conn.commit()
        client.post("/api/timelock/1/mark-ready", headers=headers)

        for rnd in range(rounds):
            # 每轮新造独立 ready 队列，避免复用上一轮状态
            pid = 9000 + rnd
            with dbmod.connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO proposals(id,code,council_id,snapshot_id,title,"
                    "body,calldata_digest,status,author,yes_power,no_power,abstain_power,"
                    "published_at,voting_ends_at,created_at,note) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (pid, f"PROP-DUEL-{rnd}", 1, 1, "打压提案", "x", f"cd_duel_{rnd}",
                     "passed", "admin", 100, 0, 0, None, None, time.time(), ""),
                )
                conn.commit()
            eq = client.post(
                "/api/timelock/enqueue",
                headers=headers,
                json={"code": f"TL-DUEL-{rnd}-{time.time_ns()}", "proposal_id": pid},
            )
            qid = eq.json()["id"]
            with dbmod.connect() as conn:
                conn.execute("UPDATE timelock_queue SET eta_at=0 WHERE id=?", (qid,))
                conn.commit()
            client.post(f"/api/timelock/{qid}/mark-ready", headers=headers)

            with dbmod.connect() as conn:
                off_before = conn.execute(
                    "SELECT COUNT(*) c FROM execution_receipts WHERE status=?", (OFFICIAL,)
                ).fetchone()["c"]

            barrier = threading.Barrier(2)
            codes: list[int] = []
            lock = threading.Lock()

            def fire(slot: int):
                h = {"Authorization": f"Bearer {token}"}
                barrier.wait()
                resp = client.post(
                    "/api/execute",
                    headers=h,
                    json={"code": f"RX-DUEL-{rnd}-{slot}-{time.time_ns()}",
                          "queue_id": qid, "note": f"打压{rnd}-{slot}"},
                )
                with lock:
                    codes.append(resp.status_code)

            with ThreadPoolExecutor(max_workers=2) as pool:
                fs = [pool.submit(fire, s) for s in (1, 2)]
                for f in fs:
                    f.result(timeout=30)
            codes.sort()

            with dbmod.connect() as conn:
                off_after = conn.execute(
                    "SELECT COUNT(*) c FROM execution_receipts WHERE status=?", (OFFICIAL,)
                ).fetchone()["c"]
                n_shadow = conn.execute(
                    "SELECT COUNT(*) c FROM execution_receipts WHERE status=? AND queue_id=?",
                    (SHADOW, qid),
                ).fetchone()["c"]
                q = conn.execute(
                    "SELECT status, executed_at FROM timelock_queue WHERE id=?", (qid,)
                ).fetchone()
                open_lock = conn.execute(
                    "SELECT COUNT(*) c FROM resource_locks WHERE resource_key=?",
                    (f"execute:{qid}",),
                ).fetchone()["c"]

            if any(200 <= x < 300 for x in codes):
                failures.append(f"轮{rnd}: 出现成功响应（双成禁）{codes}")
            if codes != [409, 501]:
                failures.append(f"轮{rnd}: 期望[409,501] 实得{codes}")
            if off_after != off_before:
                failures.append(f"轮{rnd}: official 回执零增被破坏 {off_before}->{off_after}")
            if n_shadow != 1:
                failures.append(f"轮{rnd}: 胜方应恰落 1 条影子，实得{n_shadow}")
            if q["status"] != "ready" or q["executed_at"] is not None:
                failures.append(f"轮{rnd}: 时锁被错误推进 {dict(q)}")
            if open_lock != 0:
                failures.append(f"轮{rnd}: 互斥锁残留 {open_lock}")

    print(f"duel_stub_rx 完成 {rounds} 轮，失败 {len(failures)} 项")
    for f in failures:
        print("  -", f)
    return 1 if failures else 0


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    raise SystemExit(main(n))
