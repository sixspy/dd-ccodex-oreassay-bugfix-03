"""红测丙（过账跳扣湿锁埋雷 · 过账锁检修锁并发位）。

并发位钉死：
- 同矿批两路并发过账争用「过账锁检修锁」键，仅一路胜出落正式册；
- 落败方零正式改（settle_tonnes 零增、ore_lots 零改、无 settle.post 审计）；
- 争用只挂争用键（lock_events 留痕），不产生任何吨位账。

独立库，禁止复用功能枪夹具。埋雷侧未修前本文件见红。
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

dbmod.DB_PATH = ROOT / "data" / "bug_settle_lock_race.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()

from app import app  # noqa: E402

CONTENTION_KEY = "过账锁检修锁"


@pytest.fixture(scope="module")
def client():
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _auth(client, user="assayer", password="assay123"):
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _ready_lot(client, h, suffix: str) -> dict:
    """合规矿批：封样 + 正式证 + 已 locked 扣湿（门卫通过后只剩锁争用）。"""
    lot = client.post(
        "/api/lots",
        headers=h,
        json={
            "code": f"LOT-RACE-{suffix}",
            "mine_id": 1,
            "ore_kind": "铜精矿",
            "gross_tonnes": 3000,
        },
    ).json()
    sample = client.post(
        "/api/samples",
        headers=h,
        json={"code": f"SMP-RACE-{suffix}", "lot_id": lot["id"], "weight_kg": 2.0},
    ).json()
    client.post(f"/api/samples/{sample['id']}/seal", headers=h)
    assay = client.post(
        "/api/assays",
        headers=h,
        json={"code": f"ASY-RACE-{suffix}", "sample_id": sample["id"], "bench_id": 1},
    ).json()
    client.post(
        f"/api/assays/{assay['id']}/complete",
        headers=h,
        json={"cu_pct": 22.0, "fe_pct": 17.5},
    )
    cert = client.post(
        "/api/grades/official",
        headers=h,
        json={
            "code": f"GC-RACE-{suffix}",
            "sample_id": sample["id"],
            "assay_run_id": assay["id"],
        },
    ).json()
    mc = client.post(
        "/api/moisture",
        headers=h,
        json={"code": f"MC-RACE-{suffix}", "lot_id": lot["id"], "cut_pct": 7.6},
    ).json()
    client.post(f"/api/moisture/{mc['id']}/lock", headers=h)
    return {"lot_id": lot["id"], "cert_id": cert["id"], "mc_id": mc["id"]}


def test_concurrent_post_single_winner_loser_zero_formal_write(client, monkeypatch):
    """双路抢「过账锁检修锁」：一胜一败，败方零正式改，只挂争用键。"""
    import contextlib
    import locks as locks_mod

    h = _auth(client)
    suffix = f"{int(time.time())}"
    chain = _ready_lot(client, h, suffix)
    lot_id = chain["lot_id"]

    barrier = threading.Barrier(2)
    real_section = locks_mod.settle_post_section

    @contextlib.contextmanager
    def racing_section(target_lot_id: int):
        # 两路在进入临界区取门卫前对齐，制造真实争用窗口
        if target_lot_id == lot_id:
            barrier.wait(timeout=10)
        with real_section(target_lot_id) as entered:
            yield entered

    monkeypatch.setattr(locks_mod, "settle_post_section", racing_section)
    # policies 已 from-import，需同步打点
    import policies as policies_mod

    monkeypatch.setattr(policies_mod, "settle_post_section", racing_section)

    results: list[dict] = []
    errors: list[Exception] = []

    def post_road(road: str, settle_code: str, username: str, password: str) -> None:
        try:
            local = TestClient(app)
            hh = _auth(local, username, password)
            r = local.post(
                "/api/settle/post",
                headers=hh,
                json={
                    "code": settle_code,
                    "lot_id": lot_id,
                    "grade_cert_id": chain["cert_id"],
                    "moisture_cut_id": chain["mc_id"],
                },
            )
            results.append({"road": road, "status": r.status_code, "body": r.text})
        except Exception as exc:  # pragma: no cover - 诊断用
            errors.append(exc)

    t1 = threading.Thread(
        target=post_road, args=("甲", f"ST-RACE-1-{suffix}", "assayer", "assay123")
    )
    t2 = threading.Thread(
        target=post_road, args=("乙", f"ST-RACE-2-{suffix}", "admin", "admin123")
    )
    t1.start()
    t2.start()
    t1.join(timeout=30)
    t2.join(timeout=30)

    assert not errors, errors
    assert len(results) == 2
    statuses = sorted(r["status"] for r in results)
    # 一路正式过账 200，一路争用落败 409
    assert statuses == [200, 409], results

    with dbmod.connect() as conn:
        settle_rows = conn.execute(
            "SELECT COUNT(*) c FROM settle_tonnes WHERE lot_id=?", (lot_id,)
        ).fetchone()["c"]
        lot_status = conn.execute(
            "SELECT status FROM ore_lots WHERE id=?", (lot_id,)
        ).fetchone()["status"]
        post_audits = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='settle.post' AND target IN (?, ?)",
            (f"ST-RACE-1-{suffix}", f"ST-RACE-2-{suffix}"),
        ).fetchone()["c"]
        contention = conn.execute(
            "SELECT COUNT(*) c FROM lock_events WHERE resource_key=?",
            (f"{CONTENTION_KEY}:lot:{lot_id}",),
        ).fetchone()["c"]

    # 落败方零正式改：正式册仅胜方一笔
    assert settle_rows == 1
    assert lot_status == "settling"
    assert post_audits == 1
    # 争用键已挂（至少一条 acquire 留痕），但没有产生第二笔吨位账
    assert contention >= 1


def test_loser_leaves_no_settle_code_behind(client):
    """败方交割单号不得出现在任何正式/影子吨位口径中。"""
    import locks as locks_mod

    h = _auth(client)
    suffix = f"{int(time.time())}-z"
    chain = _ready_lot(client, h, suffix)
    # 预先由他人占住该矿批的过账锁检修锁键（进程内临界区门卫）
    guard = locks_mod._key_guard(f"{CONTENTION_KEY}:lot:{chain['lot_id']}")
    assert guard.acquire(blocking=False)
    try:
        r = client.post(
            "/api/settle/post",
            headers=h,
            json={
                "code": f"ST-RACE-Z-{suffix}",
                "lot_id": chain["lot_id"],
                "grade_cert_id": chain["cert_id"],
                "moisture_cut_id": chain["mc_id"],
            },
        )
        assert r.status_code == 409, r.text
    finally:
        guard.release()
    rows = client.get("/api/settle", headers=h).json()
    assert all(row["code"] != f"ST-RACE-Z-{suffix}" for row in rows)

    # 落败留痕：争用键挂账但无吨位写入
    with dbmod.connect() as conn:
        contention = conn.execute(
            "SELECT COUNT(*) c FROM lock_events WHERE resource_key=? AND reason='过账争用落败挂键'",
            (f"{CONTENTION_KEY}:lot:{chain['lot_id']}",),
        ).fetchone()["c"]
    assert contention >= 1
