"""审计日志只读。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from auth import current_user
from db import connect, rows_to_list

router = APIRouter(prefix="/api/audit", tags=["audit"])


@router.get("")
def list_audit(
    user=Depends(current_user),
    action: str | None = Query(None),
    limit: int = Query(200, le=500),
):
    with connect() as conn:
        q = "SELECT * FROM audit_logs WHERE 1=1"
        args: list = []
        if action:
            q += " AND action LIKE ?"
            args.append(f"%{action}%")
        q += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return rows_to_list(conn.execute(q, args).fetchall())


@router.get("/settle-lock")
def settle_lock_audit(user=Depends(current_user)):
    """过账锁检审计卷：争用留痕与正式过账同窗可溯，跳锁拒写不进正式口径。"""
    with connect() as conn:
        contention = rows_to_list(
            conn.execute(
                "SELECT code, actor, action, target, detail, created_at FROM audit_logs "
                "WHERE action='settle.lock.contention' ORDER BY id DESC"
            ).fetchall()
        )
        posted = rows_to_list(
            conn.execute(
                "SELECT a.code, a.actor, a.action, a.target, a.detail, a.created_at, "
                "st.moisture_cut_id, mc.status moisture_status "
                "FROM audit_logs a "
                "JOIN settle_tonnes st ON st.code = a.target AND a.action='settle.post' "
                "JOIN moisture_cuts mc ON mc.id = st.moisture_cut_id "
                "ORDER BY a.id DESC"
            ).fetchall()
        )
        return {
            "contention": contention,
            "posted": posted,
            "posted_sound": sum(1 for r in posted if r["moisture_status"] == "locked"),
        }