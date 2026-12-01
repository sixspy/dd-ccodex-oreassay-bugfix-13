"""缺陷测乙（缺陷标题：复检复用跑次埋雷 / 案签：复检无跑次埋雷案）。

盯死：总览把「无新跑次的复检」当假绿——账实漂移必须上总览对账位，
开放退样缺复检跑次须单列计数，不得混入开放退样总数里装绿。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod

dbmod.DB_PATH = ROOT / "data" / "bug_reject_assay_fake.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()

from app import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def auth(client, user="assayer", password="assay123"):
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


def sealed_sample_with_cert(client, h, tag):
    """造一封样样品 + 完成化验 + 正式品位证，返回 (lot_id, sample_id, cert_id)。"""
    ts = int(time.time() * 1000)
    lot = client.post(
        "/api/lots",
        headers=h,
        json={"code": f"LOT-FAKE-{tag}-{ts}", "mine_id": 1, "ore_kind": "铜精矿", "gross_tonnes": 1000},
    ).json()
    sample = client.post(
        "/api/samples",
        headers=h,
        json={"code": f"SMP-FAKE-{tag}-{ts}", "lot_id": lot["id"], "weight_kg": 2.0},
    ).json()
    client.post(f"/api/samples/{sample['id']}/seal", headers=h)
    assay = client.post(
        "/api/assays",
        headers=h,
        json={"code": f"ASY-FAKE-{tag}-{ts}", "sample_id": sample["id"], "bench_id": 1},
    ).json()
    client.post(f"/api/assays/{assay['id']}/complete", headers=h, json={"cu_pct": 21.5})
    cert = client.post(
        "/api/grades/official",
        headers=h,
        json={"code": f"GC-FAKE-{tag}-{ts}", "sample_id": sample["id"], "assay_run_id": assay["id"]},
    ).json()
    return lot["id"], sample["id"], cert["id"]


def test_dashboard_exposes_missing_reassay_run(client):
    """总览须单列「复检缺跑次」对账位；种子 RJ-001（样5）无跑次，漂移须≥1，不得假绿。"""
    h = auth(client)
    d = client.get("/api/dashboard", headers=h).json()
    assert "rejects_missing_assay_run" in d, "总览缺复检缺跑次对账位"
    assert d["rejects_missing_assay_run"] >= 1, "种子开放退样无跑次，总览不得假绿"


def test_dashboard_not_fake_green_after_reject(client):
    """合规复检：缺跑次计数零增（新跑次已挂账），在检批次 +1。"""
    h = auth(client)
    _, sample_id, _ = sealed_sample_with_cert(client, h, "B1")
    before = client.get("/api/dashboard", headers=h).json()
    rcode = f"RJ-FAKE-{int(time.time() * 1000)}"
    r = client.post(
        "/api/rejects",
        headers=h,
        json={"code": rcode, "sample_id": sample_id, "reason": "总览对账", "bench_id": 1},
    )
    assert r.status_code == 200, r.text
    after = client.get("/api/dashboard", headers=h).json()
    assert after["rejects_missing_assay_run"] == before["rejects_missing_assay_run"], (
        "复检已建新跑次，缺跑次计数不得虚增"
    )
    assert after["assay_running"] == before["assay_running"] + 1, "复检新跑次须上在检批次账"
