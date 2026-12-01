"""交割吨位回写。"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list, record_change
from policies import (
    require_moisture_locked,
    require_official_grade,
    settle_post_guard,
)
from locks import settle_lock_key

router = APIRouter(prefix="/api/settle", tags=["settle"])


class SettleBody(BaseModel):
    code: str = Field(min_length=2, max_length=32)
    lot_id: int
    grade_cert_id: int
    moisture_cut_id: int
    note: str = ""


@router.get("")
def list_settle(user=Depends(current_user)):
    with connect() as conn:
        # 跨表联查扣湿锁：交割吨页据此区分齐套/漂移，禁跳锁行闪绿
        rows = rows_to_list(
            conn.execute(
                "SELECT st.*, l.code lot_code, "
                "COALESCE(mc.status, 'missing') AS moisture_status, "
                "CASE WHEN st.status='posted' AND mc.status='locked' THEN 1 ELSE 0 END AS lock_sound "
                "FROM settle_tonnes st "
                "JOIN ore_lots l ON l.id=st.lot_id "
                "LEFT JOIN moisture_cuts mc ON mc.id=st.moisture_cut_id "
                "ORDER BY st.id DESC"
            ).fetchall()
        )
        for row in rows:
            row["lock_sound"] = bool(row["lock_sound"])
        return rows


@router.post("/post")
def post_settle_tonnes(body: SettleBody, user=Depends(require_roles("assayer", "admin"))):
    """须扣湿已锁且存在正式品位证，否则整笔拒写回滚（BUGFIX-03 修复口径甲）。"""
    # 过账锁检修锁临界区：落败方在临界区外即 409，零正式改，只挂争用键
    with settle_post_guard(body.lot_id) as entered:
        if not entered:
            # 只挂争用键：独立短事务留痕，不触碰吨册/矿批正式账
            with connect() as mark:
                _record_contention(mark, body, user["username"])
            raise HTTPException(409, f"写路径资源被占用：{settle_lock_key(body.lot_id)}")

        with connect() as conn:
            # 胜方挂争用键留痕（同窗随过账事务提交）
            _mark_holder(conn, body, user["username"])
            lot = conn.execute(
                "SELECT * FROM ore_lots WHERE id=?", (body.lot_id,)
            ).fetchone()
            if not lot:
                raise HTTPException(404, "矿批不存在")
            mc = conn.execute(
                "SELECT * FROM moisture_cuts WHERE id=? AND lot_id=?",
                (body.moisture_cut_id, body.lot_id),
            ).fetchone()
            if not mc:
                # 不静默回退到任意扣湿单：缺失即拒，正式册零增
                raise HTTPException(404, "扣湿单不存在或不属于该矿批")
            # 扣湿 locked 门卫恢复：未锁过账整笔拒写，交割吨正式册零增
            require_moisture_locked(conn, body.lot_id, mc["id"])
            cert = conn.execute(
                "SELECT * FROM grade_certs WHERE id=?", (body.grade_cert_id,)
            ).fetchone()
            if not cert or cert["cert_kind"] != "official" or cert["status"] != "active":
                require_official_grade(conn, body.lot_id)
            if conn.execute(
                "SELECT id FROM settle_tonnes WHERE code=?", (body.code,)
            ).fetchone():
                raise HTTPException(409, "交割单号重复")
            dry = lot["gross_tonnes"] * (1 - mc["cut_pct"] / 100.0)
            payable_cu = dry * (cert["cu_grade"] / 100.0)
            cur = conn.execute(
                "INSERT INTO settle_tonnes(code,lot_id,grade_cert_id,moisture_cut_id,dry_tonnes,payable_cu_t,"
                "status,posted_at,posted_by,note) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    body.code,
                    body.lot_id,
                    body.grade_cert_id,
                    body.moisture_cut_id,
                    dry,
                    payable_cu,
                    "posted",
                    time.time(),
                    user["username"],
                    body.note,
                ),
            )
            sid = cur.lastrowid
            conn.execute("UPDATE ore_lots SET status='settling' WHERE id=?", (body.lot_id,))
            record_change(conn, "settle_tonnes", sid, "status", "", "posted", user["username"])
            audit(conn, user["username"], "settle.post", body.code, f"干吨 {dry:.2f}")
            conn.commit()
            return row_to_dict(
                conn.execute("SELECT * FROM settle_tonnes WHERE id=?", (sid,)).fetchone()
            )


def _record_contention(conn, body: SettleBody, holder: str) -> None:
    """争用落败方只挂争用键：lock_events 与审计各留一痕，不写吨位账。"""
    import os as _os

    code = f"LK-{int(time.time() * 1000) % 10_000_000:07d}-{_os.urandom(2).hex()}"
    conn.execute(
        "INSERT INTO lock_events(code,resource_key,holder,action,reason,created_at) "
        "VALUES(?,?,?,?,?,?)",
        (code, settle_lock_key(body.lot_id), holder, "acquire", "过账争用落败挂键", time.time()),
    )
    audit(conn, holder, "settle.lock.contention", body.code, "过账锁检修锁争用落败")
    conn.commit()


def _mark_holder(conn, body: SettleBody, holder: str) -> None:
    """胜方挂争用键：与过账正式写同事务，随成败一体提交或回滚。"""
    import os as _os

    code = f"LK-{int(time.time() * 1000) % 10_000_000:07d}-{_os.urandom(2).hex()}"
    conn.execute(
        "INSERT INTO lock_events(code,resource_key,holder,action,reason,created_at) "
        "VALUES(?,?,?,?,?,?)",
        (code, settle_lock_key(body.lot_id), holder, "acquire", "过账锁检修锁持键", time.time()),
    )