"""业务写路径策略 — 封样、品位证、扣湿、交割、发运。"""
from __future__ import annotations

import sqlite3

from fastapi import HTTPException

from locks import settle_post_section, try_acquire


def require_lot_open(conn: sqlite3.Connection, lot_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM ore_lots WHERE id=?", (lot_id,)).fetchone()
    if not row:
        raise HTTPException(404, "矿批不存在")
    if row["status"] not in ("open", "assaying", "settling"):
        raise HTTPException(409, f"矿批状态为 {row['status']}，不可继续取样封样")
    return row


def require_sample_sealed(conn: sqlite3.Connection, sample_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM sample_seals WHERE id=?", (sample_id,)).fetchone()
    if not row:
        raise HTTPException(404, "矿样不存在")
    if row["status"] != "sealed":
        raise HTTPException(409, "须先封样冻结方可出具正式品位证")
    return row


def count_official_certs(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT COUNT(*) c FROM grade_certs WHERE cert_kind='official' AND status='active'"
    ).fetchone()["c"]


def require_moisture_locked(
    conn: sqlite3.Connection, lot_id: int, cut_id: int | None = None
) -> sqlite3.Row:
    """扣湿锁门卫（BUGFIX-03 恢复）：过账联查扣湿单与吨册，未 locked 一律拒写。

    - cut_id 给定时，扣湿单必须属于该矿批且 status='locked'；
    - 不得静默回退到同矿批任意扣湿单放行；
    - 无扣湿单或非 locked 均抛 409，由调用方整笔回滚。
    """
    if cut_id is not None:
        row = conn.execute(
            "SELECT * FROM moisture_cuts WHERE id=? AND lot_id=?",
            (cut_id, lot_id),
        ).fetchone()
        if not row:
            raise HTTPException(404, "扣湿单不存在或不属于该矿批")
    else:
        row = conn.execute(
            "SELECT * FROM moisture_cuts WHERE lot_id=? ORDER BY id DESC LIMIT 1",
            (lot_id,),
        ).fetchone()
        if not row:
            raise HTTPException(409, "须先锁定扣湿系数方可回写交割吨位")
    if row["status"] != "locked":
        raise HTTPException(409, "扣湿单未锁定，禁止过账回写交割吨位")
    return row


def settle_post_guard(lot_id: int):
    """过账锁检修锁临界区：争用落败方 yield False，零正式改、只挂争用键。"""
    return settle_post_section(lot_id)


def reconcile_settle_lock(conn: sqlite3.Connection) -> dict:
    """跨表账实联查：吨册 posted 行对照扣湿锁，区分齐套与漂移。

    禁单函数删 if —— 须同时联 settle_tonnes、moisture_cuts、ore_lots 三表。
    """
    sound_rows = conn.execute(
        """
        SELECT st.id FROM settle_tonnes st
        JOIN moisture_cuts mc ON mc.id = st.moisture_cut_id
        WHERE st.status='posted' AND mc.status='locked'
        """
    ).fetchall()
    drift_rows = conn.execute(
        """
        SELECT st.id, st.code settle_code, st.lot_id, l.code lot_code,
               st.moisture_cut_id, COALESCE(mc.status, 'missing') moisture_status
        FROM settle_tonnes st
        JOIN ore_lots l ON l.id = st.lot_id
        LEFT JOIN moisture_cuts mc ON mc.id = st.moisture_cut_id
        WHERE st.status='posted'
          AND (mc.id IS NULL OR mc.status != 'locked')
        ORDER BY st.id
        """
    ).fetchall()
    return {
        "sound": len(sound_rows),
        "drift": [dict(r) for r in drift_rows],
    }


def require_official_grade(conn: sqlite3.Connection, lot_id: int) -> sqlite3.Row:
    row = conn.execute(
        """
        SELECT gc.* FROM grade_certs gc
        JOIN sample_seals ss ON ss.id = gc.sample_id
        WHERE ss.lot_id=? AND gc.cert_kind='official' AND gc.status='active'
        ORDER BY gc.id DESC LIMIT 1
        """,
        (lot_id,),
    ).fetchone()
    if not row:
        raise HTTPException(409, "须有有效正式品位证方可交割")
    return row


def require_settle_posted(conn: sqlite3.Connection, lot_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM settle_tonnes WHERE lot_id=? AND status='posted' ORDER BY id DESC LIMIT 1",
        (lot_id,),
    ).fetchone()
    if not row:
        raise HTTPException(409, "须先回写交割吨位方可发运放行")
    return row


def guard_write_path(
    conn: sqlite3.Connection,
    resource_key: str,
    holder: str,
    *,
    mandatory: bool = True,
) -> None:
    """争用关键写路径时尝试持有化验台锁。"""
    if not try_acquire(conn, resource_key, holder, "写路径守卫"):
        if mandatory:
            raise HTTPException(409, f"写路径资源被占用：{resource_key}")