"""红测乙（过账跳扣湿锁埋雷 · 总览假绿）。

钉死口径：
- settle_tonnes 中 status='posted' 但其 moisture_cut 非 locked（或跨表缺失）的行属账实漂移；
- 总览不得把跳锁过账计入齐套口径，须单列漂移并暴露跨表账实联查；
- 交割吨页不得给跳锁行闪绿。

独立库，禁止复用功能枪夹具。埋雷侧未修前本文件见红。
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

dbmod.DB_PATH = ROOT / "data" / "bug_settle_lock_fake.db"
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


def _seed_drift_row(client, h, suffix: str) -> str:
    """经接口制造一笔跳锁过账（埋雷下成功），返回交割单号。"""
    lot = client.post(
        "/api/lots",
        headers=h,
        json={
            "code": f"LOT-FAKE-{suffix}",
            "mine_id": 1,
            "ore_kind": "铜精矿",
            "gross_tonnes": 1500,
        },
    ).json()
    sample = client.post(
        "/api/samples",
        headers=h,
        json={"code": f"SMP-FAKE-{suffix}", "lot_id": lot["id"], "weight_kg": 1.6},
    ).json()
    client.post(f"/api/samples/{sample['id']}/seal", headers=h)
    assay = client.post(
        "/api/assays",
        headers=h,
        json={"code": f"ASY-FAKE-{suffix}", "sample_id": sample["id"], "bench_id": 1},
    ).json()
    client.post(
        f"/api/assays/{assay['id']}/complete",
        headers=h,
        json={"cu_pct": 20.9, "fe_pct": 16.2},
    )
    cert = client.post(
        "/api/grades/official",
        headers=h,
        json={
            "code": f"GC-FAKE-{suffix}",
            "sample_id": sample["id"],
            "assay_run_id": assay["id"],
        },
    ).json()
    mc = client.post(
        "/api/moisture",
        headers=h,
        json={"code": f"MC-FAKE-{suffix}", "lot_id": lot["id"], "cut_pct": 8.8},
    ).json()
    code = f"ST-FAKE-{suffix}"
    r = client.post(
        "/api/settle/post",
        headers=h,
        json={
            "code": code,
            "lot_id": lot["id"],
            "grade_cert_id": cert["id"],
            "moisture_cut_id": mc["id"],
        },
    )
    # 埋雷下跳锁过账成功（200）；修复后此处应为 409，红测随之转为“无漂移可造”
    assert r.status_code in (200, 409), r.text
    return code, r.status_code


def test_dashboard_flags_drift_instead_of_fake_green(client):
    """失败测乙：跳锁过账不得被总览当齐套假绿。"""
    h = _auth(client)
    suffix = f"{int(time.time())}"
    code, post_status = _seed_drift_row(client, h, suffix)

    dash = client.get("/api/dashboard", headers=h).json()

    if post_status == 200:
        # 埋雷态：漂移行确实落库，总览必须联查识别，不得计入齐套
        assert "settle_drift" in dash, "总览缺少跨表账实漂移口径"
        drift_codes = {row["code"] for row in dash["settle_drift"]}
        assert code in drift_codes
        # 齐套口径只统计扣湿 locked 的 posted 行，跳锁行不得混入
        assert dash["settle_posted_sound"] == dash.get("settle_posted", 0) - 1
        assert dash["settle_posted_sound"] >= 0
    else:
        # 修复态：跳锁过账已被拒写，漂移为零
        assert dash.get("settle_drift", []) == []
        assert all(row["code"] != code for row in client.get("/api/settle", headers=h).json())


def test_cross_table_reconcile_endpoint(client):
    """交割班修链：locked 门卫须联查扣湿与吨册跨表账实，禁单函数删 if。"""
    h = _auth(client)
    r = client.get("/api/lots/reconcile/settle-lock", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert "sound" in body and "drift" in body
    for row in body["drift"]:
        # 每条漂移都须带跨表证据：吨册行 + 扣湿状态
        assert "settle_code" in row
        assert "lot_id" in row
        assert "moisture_status" in row
        assert row["moisture_status"] != "locked"


def test_settle_page_does_not_flash_green_for_drift(client):
    """交割吨页：跳锁行不得套 row-ok 闪绿样式（后端给出可信账实标记）。"""
    h = _auth(client)
    rows = client.get("/api/settle", headers=h).json()
    for row in rows:
        if row["status"] != "posted":
            continue
        # 后端须随吨册行回传扣湿锁状态，供页面区分齐套/漂移
        assert "moisture_status" in row, "吨册行缺少扣湿锁跨表字段"
        if row["moisture_status"] != "locked":
            assert row.get("lock_sound") is False
