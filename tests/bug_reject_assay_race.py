"""争用失败测（缺陷标题：复检复用跑次埋雷 / 案签：复检无跑次埋雷案）。

钩稽桩线双抢「复检跑次修锁」：并发双请求退同一样品，
恰一胜一败；败方禁伪装放行（正式册零写），争用痕单列。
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

import db as dbmod

dbmod.DB_PATH = ROOT / "data" / "bug_reject_assay_race.db"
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
        json={"code": f"LOT-RACE-{tag}-{ts}", "mine_id": 1, "ore_kind": "铜精矿", "gross_tonnes": 1000},
    ).json()
    sample = client.post(
        "/api/samples",
        headers=h,
        json={"code": f"SMP-RACE-{tag}-{ts}", "lot_id": lot["id"], "weight_kg": 2.0},
    ).json()
    client.post(f"/api/samples/{sample['id']}/seal", headers=h)
    assay = client.post(
        "/api/assays",
        headers=h,
        json={"code": f"ASY-RACE-{tag}-{ts}", "sample_id": sample["id"], "bench_id": 1},
    ).json()
    client.post(f"/api/assays/{assay['id']}/complete", headers=h, json={"cu_pct": 21.5})
    cert = client.post(
        "/api/grades/official",
        headers=h,
        json={"code": f"GC-RACE-{tag}-{ts}", "sample_id": sample["id"], "assay_run_id": assay["id"]},
    ).json()
    return lot["id"], sample["id"], cert["id"]


def duel_bug_reject_assay(h1, h2, sample_id):
    """并发双请求：两个会话同时退同一样品，各自独立连接，返回 [(status, code), ...]。"""
    ts = int(time.time() * 1000)
    codes = [f"RJ-DUEL-A-{ts}", f"RJ-DUEL-B-{ts}"]
    results = []

    def fire(headers, code):
        with TestClient(app) as c:
            r = c.post(
                "/api/rejects",
                headers=headers,
                json={"code": code, "sample_id": sample_id, "reason": "双抢复检跑次修锁", "bench_id": 1},
            )
            results.append((r.status_code, code))

    t1 = threading.Thread(target=fire, args=(h1, codes[0]))
    t2 = threading.Thread(target=fire, args=(h2, codes[1]))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    return results


def test_duel_reject_assay_lock(client):
    """双抢「复检跑次修锁」：恰一胜一败，败方零写正式册，争用痕单列。"""
    h1 = auth(client, "assayer", "assay123")
    h2 = auth(client, "admin", "admin123")
    _, sample_id, cert_id = sealed_sample_with_cert(client, h1, "R1")

    results = duel_bug_reject_assay(h1, h2, sample_id)
    statuses = sorted(s for s, _ in results)
    assert statuses == [200, 409], f"双抢须恰一胜一败：{results}"

    # 败方禁伪装放行：退样行恰一、复检新跑次恰一、且互相对应
    rejs = [x for x in client.get("/api/rejects", headers=h1).json() if x["sample_id"] == sample_id]
    assert len(rejs) == 1, f"败方不得落退样行：{rejs}"
    runs = [
        a
        for a in client.get("/api/assays", headers=h1, params={"sample_id": sample_id}).json()
        if a["code"].startswith("ASY-RE-")
    ]
    assert len(runs) == 1, f"复检新跑次须恰一：{runs}"
    assert runs[0]["code"] == f"ASY-RE-{rejs[0]['code']}"
    assert client.get(f"/api/grades/{cert_id}", headers=h1).json()["status"] == "voided"

    # 争用痕单列：败方留 contend 痕，可独立钩稽
    traces = client.get("/api/audit/contentions", headers=h1).json()
    assert any(t["resource_key"] == f"reject-reassay:{sample_id}" for t in traces), "争用痕未单列"
