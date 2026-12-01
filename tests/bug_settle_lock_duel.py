"""双会话压测 duel_bug_settle_lock（过账跳扣湿锁埋雷 · 过账锁检修锁）。

两个独立登录会话（assayer / admin）对同一矿批并发过账：
- 恰一路 200 落正式册，另一路 409 争用落败；
- 败方零正式改，仅 lock_events / 审计留争用痕；
- 重复多轮，禁止偶发双胜。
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

dbmod.DB_PATH = ROOT / "data" / "duel_bug_settle_lock.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()

from app import app  # noqa: E402

DUEL_NAME = "duel_bug_settle_lock"
CONTENTION_KEY_PREFIX = "过账锁检修锁"


@pytest.fixture(scope="module")
def client():
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _login(client, user, password):
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _ready_lot(client, h, suffix: str) -> dict:
    lot = client.post(
        "/api/lots",
        headers=h,
        json={"code": f"LOT-DUEL-{suffix}", "mine_id": 1, "ore_kind": "铜精矿", "gross_tonnes": 2600},
    ).json()
    sample = client.post(
        "/api/samples",
        headers=h,
        json={"code": f"SMP-DUEL-{suffix}", "lot_id": lot["id"], "weight_kg": 2.2},
    ).json()
    client.post(f"/api/samples/{sample['id']}/seal", headers=h)
    assay = client.post(
        "/api/assays",
        headers=h,
        json={"code": f"ASY-DUEL-{suffix}", "sample_id": sample["id"], "bench_id": 1},
    ).json()
    client.post(
        f"/api/assays/{assay['id']}/complete", headers=h, json={"cu_pct": 21.0, "fe_pct": 16.0}
    )
    cert = client.post(
        "/api/grades/official",
        headers=h,
        json={"code": f"GC-DUEL-{suffix}", "sample_id": sample["id"], "assay_run_id": assay["id"]},
    ).json()
    mc = client.post(
        "/api/moisture",
        headers=h,
        json={"code": f"MC-DUEL-{suffix}", "lot_id": lot["id"], "cut_pct": 8.0},
    ).json()
    client.post(f"/api/moisture/{mc['id']}/lock", headers=h)
    return {"lot_id": lot["id"], "cert_id": cert["id"], "mc_id": mc["id"]}


@pytest.mark.parametrize("round_no", range(3))
def test_duel_bug_settle_lock(client, round_no):
    h_a = _login(client, "assayer", "assay123")
    suffix = f"{int(time.time())}-{round_no}"
    chain = _ready_lot(client, h_a, suffix)
    lot_id = chain["lot_id"]

    barrier = threading.Barrier(2)
    outcomes: list[dict] = []

    def duel(role: str, username: str, password: str, code: str):
        local = TestClient(app)
        hh = _login(local, username, password)
        barrier.wait(timeout=15)
        r = local.post(
            "/api/settle/post",
            headers=hh,
            json={
                "code": code,
                "lot_id": lot_id,
                "grade_cert_id": chain["cert_id"],
                "moisture_cut_id": chain["mc_id"],
            },
        )
        outcomes.append({"role": role, "status": r.status_code})

    t1 = threading.Thread(
        target=duel, args=("assayer", "assayer", "assay123", f"DL-a-{suffix}")
    )
    t2 = threading.Thread(
        target=duel, args=("admin", "admin", "admin123", f"DL-b-{suffix}")
    )
    t1.start()
    t2.start()
    t1.join(timeout=30)
    t2.join(timeout=30)

    assert sorted(o["status"] for o in outcomes) == [200, 409], outcomes

    with dbmod.connect() as conn:
        settle_count = conn.execute(
            "SELECT COUNT(*) c FROM settle_tonnes WHERE lot_id=?", (lot_id,)
        ).fetchone()["c"]
        post_audit = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='settle.post' "
            "AND target IN (?, ?)",
            (f"DL-a-{suffix}", f"DL-b-{suffix}"),
        ).fetchone()["c"]
        contention = conn.execute(
            "SELECT COUNT(*) c FROM lock_events WHERE resource_key=?",
            (f"{CONTENTION_KEY_PREFIX}:lot:{lot_id}",),
        ).fetchone()["c"]

    assert settle_count == 1, "败方零正式改：正式册只许胜方一笔"
    assert post_audit == 1, "正式过账审计只许一条"
    assert contention >= 1, "争用键须挂痕"
