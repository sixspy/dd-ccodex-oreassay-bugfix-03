"""红测甲（过账跳扣湿锁埋雷 · 跳锁过账整笔拒写回滚）。

钉死修吨口径甲路径：
- 扣湿单未 locked 时 /api/settle/post 必须整笔拒写并回滚；
- settle_tonnes 正式册零增、ore_lots 状态零改、change_history 零增；
- 不存在扣湿单同样拒写，不得静默回退到任意扣湿单放行。

本文件独立库，禁止复用功能枪（tests/test_*.py）的夹具。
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

dbmod.DB_PATH = ROOT / "data" / "bug_settle_lock_red.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()

from app import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _auth(client, user="assayer", password="assay123"):
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _sealed_chain(client, h, suffix: str) -> dict:
    """开新矿批 → 取样 → 封样 → 化验完成 → 正式品位证，全部合规。"""
    lot = client.post(
        "/api/lots",
        headers=h,
        json={
            "code": f"LOT-RED-{suffix}",
            "mine_id": 1,
            "ore_kind": "铜精矿",
            "gross_tonnes": 2000,
        },
    ).json()
    sample = client.post(
        "/api/samples",
        headers=h,
        json={"code": f"SMP-RED-{suffix}", "lot_id": lot["id"], "weight_kg": 1.8},
    ).json()
    r = client.post(f"/api/samples/{sample['id']}/seal", headers=h)
    assert r.status_code == 200, r.text
    assay = client.post(
        "/api/assays",
        headers=h,
        json={"code": f"ASY-RED-{suffix}", "sample_id": sample["id"], "bench_id": 1},
    ).json()
    r = client.post(
        f"/api/assays/{assay['id']}/complete",
        headers=h,
        json={"cu_pct": 21.4, "fe_pct": 17.0},
    )
    assert r.status_code == 200, r.text
    cert = client.post(
        "/api/grades/official",
        headers=h,
        json={
            "code": f"GC-RED-{suffix}",
            "sample_id": sample["id"],
            "assay_run_id": assay["id"],
        },
    ).json()
    return {"lot_id": lot["id"], "cert_id": cert["id"]}


def _counters(lot_id: int) -> dict:
    with dbmod.connect() as conn:
        return {
            "settle_rows": conn.execute(
                "SELECT COUNT(*) c FROM settle_tonnes WHERE lot_id=?", (lot_id,)
            ).fetchone()["c"],
            "lot_status": conn.execute(
                "SELECT status FROM ore_lots WHERE id=?", (lot_id,)
            ).fetchone()["status"],
            "history_rows": conn.execute(
                "SELECT COUNT(*) c FROM change_history WHERE entity_type='settle_tonnes'"
            ).fetchone()["c"],
            "settle_audit": conn.execute(
                "SELECT COUNT(*) c FROM audit_logs WHERE action='settle.post'"
            ).fetchone()["c"],
        }


def test_unlocked_moisture_post_is_rejected_and_rolled_back(client):
    """失败测甲：未锁仍增正式 post 吨 —— 红于埋雷，绿于修复。"""
    h = _auth(client)
    suffix = f"{int(time.time())}-A"
    chain = _sealed_chain(client, h, suffix)
    lot_id, cert_id = chain["lot_id"], chain["cert_id"]

    mc = client.post(
        "/api/moisture",
        headers=h,
        json={"code": f"MC-RED-{suffix}", "lot_id": lot_id, "cut_pct": 8.2},
    ).json()
    assert mc["status"] == "draft"

    before = _counters(lot_id)
    r = client.post(
        "/api/settle/post",
        headers=h,
        json={
            "code": f"ST-RED-{suffix}",
            "lot_id": lot_id,
            "grade_cert_id": cert_id,
            "moisture_cut_id": mc["id"],
        },
    )
    # 甲路径：跳锁过账整笔拒写
    assert r.status_code == 409, r.text
    after = _counters(lot_id)

    # 正式册零增、零改、零痕
    assert after["settle_rows"] == before["settle_rows"] == 0
    assert after["lot_status"] == before["lot_status"]
    assert after["history_rows"] == before["history_rows"]
    assert after["settle_audit"] == before["settle_audit"]

    # 列表口径同样不得出现这笔跳锁交割
    rows = client.get("/api/settle", headers=h).json()
    assert all(row["code"] != f"ST-RED-{suffix}" for row in rows)


def test_missing_moisture_cut_is_rejected_without_silent_fallback(client):
    """无扣湿单不得回退放行；任意 draft 扣湿单存在时也不得顶替。"""
    h = _auth(client)
    suffix = f"{int(time.time())}-B"
    chain = _sealed_chain(client, h, suffix)
    lot_id, cert_id = chain["lot_id"], chain["cert_id"]

    before = _counters(lot_id)
    r = client.post(
        "/api/settle/post",
        headers=h,
        json={
            "code": f"ST-RED2-{suffix}",
            "lot_id": lot_id,
            "grade_cert_id": cert_id,
            "moisture_cut_id": 999_999,
        },
    )
    assert r.status_code in (404, 409), r.text
    after = _counters(lot_id)
    assert after["settle_rows"] == before["settle_rows"] == 0
    assert after["lot_status"] == before["lot_status"]


def test_locked_moisture_post_still_succeeds(client):
    """门卫恢复后，合规链（扣湿 locked + 正式证）仍可正常过账，避免误杀。"""
    h = _auth(client)
    suffix = f"{int(time.time())}-C"
    chain = _sealed_chain(client, h, suffix)
    lot_id, cert_id = chain["lot_id"], chain["cert_id"]

    mc = client.post(
        "/api/moisture",
        headers=h,
        json={"code": f"MC-RED3-{suffix}", "lot_id": lot_id, "cut_pct": 7.0},
    ).json()
    r = client.post(f"/api/moisture/{mc['id']}/lock", headers=h)
    assert r.status_code == 200, r.text

    r = client.post(
        "/api/settle/post",
        headers=h,
        json={
            "code": f"ST-RED3-{suffix}",
            "lot_id": lot_id,
            "grade_cert_id": cert_id,
            "moisture_cut_id": mc["id"],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "posted"
    assert body["moisture_cut_id"] == mc["id"]
