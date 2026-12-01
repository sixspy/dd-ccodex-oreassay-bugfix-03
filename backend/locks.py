"""化验台资源争用锁 — lock_events 表。"""
from __future__ import annotations

import contextlib
import os
import threading
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list

router = APIRouter(prefix="/api/locks", tags=["locks"])

# 过账锁检修锁：同矿批交割过账写路径的争用键（BUGFIX-03 过账跳扣湿锁埋雷）。
# 争用落败方零正式改，只挂该键留痕，不产生吨位账。
SETTLE_LOCK_PREFIX = "过账锁检修锁"


def settle_lock_key(lot_id: int) -> str:
    return f"{SETTLE_LOCK_PREFIX}:lot:{lot_id}"


# 进程内互斥注册：SQLite 未提交行对其它连接不可见，单靠表查会在并发窗口双胜；
# 故争用键的关键写路径以 threading.Lock 做确定性门卫，lock_events 仍持久留痕。
_KEY_GUARDS: dict[str, threading.Lock] = {}
_GUARDS_GUARD = threading.Lock()


def _key_guard(resource_key: str) -> threading.Lock:
    with _GUARDS_GUARD:
        guard = _KEY_GUARDS.get(resource_key)
        if guard is None:
            guard = threading.Lock()
            _KEY_GUARDS[resource_key] = guard
        return guard


@contextlib.contextmanager
def settle_post_section(lot_id: int):
    """过账锁检修锁临界区：非阻塞互斥，请求结束即释放。

    进程内门卫负责消除 SQLite 未提交窗口的并发双胜；争用事实由调用方
    写 lock_events / 审计持久留痕，落败方在进入临界区前即被挡下、零正式改。
    """
    guard = _key_guard(settle_lock_key(lot_id))
    if not guard.acquire(blocking=False):
        yield False
        return
    try:
        yield True
    finally:
        guard.release()


class LockBody(BaseModel):
    resource_key: str
    reason: str = ""


def _holder(conn, resource_key: str) -> str | None:
    row = conn.execute(
        """
        SELECT holder FROM lock_events
        WHERE resource_key=? AND action='acquire'
        AND id > COALESCE(
          (SELECT MAX(id) FROM lock_events WHERE resource_key=? AND action='release'), 0
        )
        ORDER BY id DESC LIMIT 1
        """,
        (resource_key, resource_key),
    ).fetchone()
    return row["holder"] if row else None


def try_acquire(conn, resource_key: str, holder: str, reason: str = "") -> bool:
    existing = _holder(conn, resource_key)
    if existing and existing != holder:
        return False
    if existing:
        return True
    code = f"LK-{int(time.time() * 1000) % 10_000_000:07d}-{os.urandom(2).hex()}"
    conn.execute(
        "INSERT INTO lock_events(code,resource_key,holder,action,reason,created_at) "
        "VALUES(?,?,?,?,?,?)",
        (code, resource_key, holder, "acquire", reason, time.time()),
    )
    return True


def release(conn, resource_key: str, holder: str | None = None) -> None:
    cur = _holder(conn, resource_key)
    if not cur:
        return
    if holder and cur != holder:
        raise HTTPException(409, "仅持有者方可释放")
    code = f"LKR-{int(time.time() * 1000) % 10_000_000:07d}-{os.urandom(2).hex()}"
    conn.execute(
        "INSERT INTO lock_events(code,resource_key,holder,action,reason,created_at) "
        "VALUES(?,?,?,?,?,?)",
        (code, resource_key, holder or cur, "release", "", time.time()),
    )


@router.get("")
def list_lock_events(user=Depends(current_user)):
    with connect() as conn:
        return rows_to_list(
            conn.execute("SELECT * FROM lock_events ORDER BY id DESC LIMIT 200").fetchall()
        )


@router.get("/active")
def list_active(user=Depends(current_user)):
    with connect() as conn:
        keys = conn.execute(
            "SELECT DISTINCT resource_key FROM lock_events"
        ).fetchall()
        out = []
        for k in keys:
            h = _holder(conn, k["resource_key"])
            if h:
                out.append({"resource_key": k["resource_key"], "holder": h})
        return out


@router.post("/acquire")
def acquire_lock(body: LockBody, user=Depends(require_roles("assayer", "admin"))):
    with connect() as conn:
        ok = try_acquire(conn, body.resource_key, user["username"], body.reason)
        if not ok:
            row = conn.execute(
                """
                SELECT holder FROM lock_events
                WHERE resource_key=? AND action='acquire'
                ORDER BY id DESC LIMIT 1
                """,
                (body.resource_key,),
            ).fetchone()
            raise HTTPException(409, f"化验台占用中：{row['holder'] if row else '未知'}")
        audit(conn, user["username"], "lock.acquire", body.resource_key, body.reason)
        conn.commit()
        return {"ok": True, "resource_key": body.resource_key}


@router.post("/release")
def release_lock(body: LockBody, user=Depends(require_roles("assayer", "admin"))):
    with connect() as conn:
        release(conn, body.resource_key, user["username"])
        audit(conn, user["username"], "lock.release", body.resource_key, body.reason)
        conn.commit()
        return {"ok": True}