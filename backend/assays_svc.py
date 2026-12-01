"""化验批次。"""
from __future__ import annotations

import sqlite3
import time

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list, record_change

router = APIRouter(prefix="/api/assays", tags=["assays"])

# 复检跑次编号前缀：只准由退样复检同窗新建，化验口禁伪造、禁偷绑旧跑次。
REASSAY_PREFIX = "ASY-RE-"


class AssayBody(BaseModel):
    code: str = Field(min_length=2, max_length=32)
    sample_id: int
    bench_id: int
    note: str = ""


class AssayResultBody(BaseModel):
    cu_pct: float | None = None
    fe_pct: float | None = None
    au_gpt: float | None = None
    s_pct: float | None = None
    note: str = ""


def create_assay_run(
    conn: sqlite3.Connection,
    *,
    code: str,
    sample_id: int,
    bench_id: int | None,
    operator: str,
    note: str = "",
) -> int:
    """新建化验跑次（ASY）唯一入口：常规开炉与退样复检同走本口，禁复用旧跑次。"""
    if conn.execute("SELECT id FROM assay_runs WHERE code=?", (code,)).fetchone():
        raise HTTPException(409, "化验编号重复")
    cur = conn.execute(
        "INSERT INTO assay_runs(code,sample_id,bench_id,status,started_at,operator,note) "
        "VALUES(?,?,?,?,?,?,?)",
        (code, sample_id, bench_id, "running", time.time(), operator, note),
    )
    aid = cur.lastrowid
    record_change(conn, "assay_runs", aid, "status", "", "running", operator)
    return aid


@router.get("")
def list_assays(user=Depends(current_user), sample_id: int | None = Query(None)):
    with connect() as conn:
        q = (
            "SELECT a.*, s.code sample_code, b.name bench_name FROM assay_runs a "
            "JOIN sample_seals s ON s.id=a.sample_id "
            "LEFT JOIN lab_benches b ON b.id=a.bench_id WHERE 1=1"
        )
        args: list = []
        if sample_id:
            q += " AND a.sample_id=?"
            args.append(sample_id)
        q += " ORDER BY a.id DESC"
        return rows_to_list(conn.execute(q, args).fetchall())


@router.get("/{assay_id}")
def get_assay(assay_id: int, user=Depends(current_user)):
    with connect() as conn:
        row = conn.execute("SELECT * FROM assay_runs WHERE id=?", (assay_id,)).fetchone()
        if not row:
            raise HTTPException(404, "化验单不存在")
        return row_to_dict(row)


@router.post("")
def start_assay(body: AssayBody, user=Depends(require_roles("assayer", "admin"))):
    with connect() as conn:
        sample = conn.execute("SELECT * FROM sample_seals WHERE id=?", (body.sample_id,)).fetchone()
        if not sample:
            raise HTTPException(404, "矿样不存在")
        bench = conn.execute("SELECT * FROM lab_benches WHERE id=?", (body.bench_id,)).fetchone()
        if not bench:
            raise HTTPException(404, "化验台不存在")
        # 复检跑次只准退样复检同窗新建：已退样品禁在化验口偷绑，ASY-RE 编号禁伪造
        if sample["status"] == "rejected":
            raise HTTPException(409, "已退样品复检跑次须由退样复检同窗新建，禁化验口偷绑")
        if body.code.startswith(REASSAY_PREFIX):
            raise HTTPException(409, "ASY-RE 复检编号只准由退样复检新建，禁伪造")
        aid = create_assay_run(
            conn,
            code=body.code,
            sample_id=body.sample_id,
            bench_id=body.bench_id,
            operator=user["username"],
            note=body.note,
        )
        audit(conn, user["username"], "assay.start", body.code, bench["name"])
        conn.commit()
        return get_assay(aid, user)


@router.post("/{assay_id}/complete")
def complete_assay(assay_id: int, body: AssayResultBody, user=Depends(require_roles("assayer", "admin"))):
    with connect() as conn:
        row = conn.execute("SELECT * FROM assay_runs WHERE id=?", (assay_id,)).fetchone()
        if not row:
            raise HTTPException(404, "化验单不存在")
        if row["status"] != "running":
            raise HTTPException(409, "仅进行中的化验可完成")
        conn.execute(
            "UPDATE assay_runs SET status='completed', cu_pct=?, fe_pct=?, au_gpt=?, s_pct=?, "
            "finished_at=? WHERE id=?",
            (body.cu_pct, body.fe_pct, body.au_gpt, body.s_pct, time.time(), assay_id),
        )
        record_change(conn, "assay_runs", assay_id, "status", row["status"], "completed", user["username"])
        audit(conn, user["username"], "assay.complete", row["code"], body.note or "录入品位")
        conn.commit()
        return get_assay(assay_id, user)
