"""缺陷测甲（缺陷标题：复检复用跑次埋雷 / 案签：复检无跑次埋雷案）。

盯死：退样复检未新建正式 ASY 跑次仍整笔落库，致账实漂移。
口径甲：复检必新 ASY；无新跑次则整笔拒写回滚，跑次正式册零增。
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

dbmod.DB_PATH = ROOT / "data" / "bug_reject_assay_red.db"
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
    """造一封样样品 + 完成化验 + 正式品位证，返回 (lot_id, sample_id, cert_id, assay_id)。"""
    ts = int(time.time() * 1000)
    lot = client.post(
        "/api/lots",
        headers=h,
        json={"code": f"LOT-RED-{tag}-{ts}", "mine_id": 1, "ore_kind": "铜精矿", "gross_tonnes": 1000},
    ).json()
    sample = client.post(
        "/api/samples",
        headers=h,
        json={"code": f"SMP-RED-{tag}-{ts}", "lot_id": lot["id"], "weight_kg": 2.0},
    ).json()
    client.post(f"/api/samples/{sample['id']}/seal", headers=h)
    assay = client.post(
        "/api/assays",
        headers=h,
        json={"code": f"ASY-RED-{tag}-{ts}", "sample_id": sample["id"], "bench_id": 1},
    ).json()
    client.post(f"/api/assays/{assay['id']}/complete", headers=h, json={"cu_pct": 21.5})
    cert = client.post(
        "/api/grades/official",
        headers=h,
        json={"code": f"GC-RED-{tag}-{ts}", "sample_id": sample["id"], "assay_run_id": assay["id"]},
    ).json()
    return lot["id"], sample["id"], cert["id"], assay["id"]


def assay_count(client, h):
    return len(client.get("/api/assays", headers=h).json())


def test_reject_must_create_new_assay_run(client):
    """复检落库必须同窗新建 ASY-RE 跑次；禁复用旧跑次；吨账 hook 同窗作废。"""
    h = auth(client)
    lot_id, sample_id, cert_id, old_assay_id = sealed_sample_with_cert(client, h, "A1")
    # 同窗对账铺垫：锁扣湿并回写交割吨，复检作废证时该笔吨账须同窗作废
    ts = int(time.time() * 1000)
    mc = client.post(
        "/api/moisture", headers=h, json={"code": f"MC-RED-{ts}", "lot_id": lot_id, "cut_pct": 5.0}
    ).json()
    client.post(f"/api/moisture/{mc['id']}/lock", headers=h)
    st = client.post(
        "/api/settle/post",
        headers=h,
        json={"code": f"ST-RED-{ts}", "lot_id": lot_id, "grade_cert_id": cert_id, "moisture_cut_id": mc["id"]},
    ).json()
    assert st["status"] == "posted"

    before = assay_count(client, h)
    rcode = f"RJ-RED-{ts}"
    r = client.post(
        "/api/rejects",
        headers=h,
        json={"code": rcode, "sample_id": sample_id, "reason": "品位复验异议", "bench_id": 1},
    )
    assert r.status_code == 200, r.text

    # 跑次正式册恰好 +1：新复检跑次 ASY-RE-<退样号>，禁复用旧跑次
    runs = client.get("/api/assays", headers=h, params={"sample_id": sample_id}).json()
    reassay = [a for a in runs if a["code"] == f"ASY-RE-{rcode}"]
    assert len(reassay) == 1, "复检未新建 ASY-RE 跑次（reject no new assay_run）"
    assert reassay[0]["status"] == "running"
    assert reassay[0]["id"] != old_assay_id
    assert assay_count(client, h) == before + 1

    # 退样台账须挂新跑次，账实联查可钩稽
    rejs = [x for x in client.get("/api/rejects", headers=h).json() if x["code"] == rcode]
    assert len(rejs) == 1
    assert rejs[0]["reassay_code"] == f"ASY-RE-{rcode}"

    # 同窗对账：证作废、样置退、吨账同窗作废
    assert client.get(f"/api/grades/{cert_id}", headers=h).json()["status"] == "voided"
    assert client.get(f"/api/samples/{sample_id}", headers=h).json()["status"] == "rejected"
    settles = [s for s in client.get("/api/settle", headers=h).json() if s["id"] == st["id"]]
    assert settles[0]["status"] == "void", "吨账 hook 须同窗作废"


def test_reject_without_new_run_rolls_back(client):
    """口径甲：新跑次建不起来（化验台不存在）则整笔拒写回滚，跑次正式册零增。"""
    h = auth(client)
    _, sample_id, cert_id, _ = sealed_sample_with_cert(client, h, "A2")
    before = assay_count(client, h)
    rcode = f"RJ-REDX-{int(time.time() * 1000)}"
    r = client.post(
        "/api/rejects",
        headers=h,
        json={"code": rcode, "sample_id": sample_id, "reason": "复检无合法化验台", "bench_id": 99999},
    )
    assert r.status_code == 404, r.text
    # 整笔回滚：无退样行、证仍有效、样仍封、跑次零增
    assert [x for x in client.get("/api/rejects", headers=h).json() if x["code"] == rcode] == []
    assert client.get(f"/api/grades/{cert_id}", headers=h).json()["status"] == "active"
    assert client.get(f"/api/samples/{sample_id}", headers=h).json()["status"] == "sealed"
    assert assay_count(client, h) == before
