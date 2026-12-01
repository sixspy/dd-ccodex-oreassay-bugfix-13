"""退样复检。"""
from __future__ import annotations

import os
import sqlite3
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from assays_svc import create_assay_run
from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list, record_change
from locks import release, try_acquire

router = APIRouter(prefix="/api/rejects", tags=["rejects"])

# 并发位「复检跑次修锁」：每个样品的复检写路径一把锁，败方禁伪装放行。
LOCK_REASON = "复检跑次修锁"


class RejectBody(BaseModel):
    code: str = Field(min_length=2, max_length=32)
    sample_id: int
    reason: str
    note: str = ""
    bench_id: int | None = None


def _lock_key(sample_id: int) -> str:
    return f"reject-reassay:{sample_id}"


def _record_contention(conn: sqlite3.Connection, resource_key: str, username: str, detail: str) -> None:
    """争用痕单列：主事务回滚后，独立提交一条 contend 痕与审计，不与业务写同事务。"""
    conn.rollback()
    code = f"LKC-{int(time.time() * 1000) % 10_000_000:07d}-{os.urandom(2).hex()}"
    conn.execute(
        "INSERT INTO lock_events(code,resource_key,holder,action,reason,created_at) "
        "VALUES(?,?,?,?,?,?)",
        (code, resource_key, username, "contend", LOCK_REASON, time.time()),
    )
    audit(conn, username, "reject.contention", resource_key, detail)
    conn.commit()


@router.get("")
def list_rejects(user=Depends(current_user)):
    with connect() as conn:
        return rows_to_list(
            conn.execute(
                "SELECT r.*, s.code sample_code, a.code reassay_code, a.status reassay_status "
                "FROM reject_reasays r "
                "JOIN sample_seals s ON s.id=r.sample_id "
                "LEFT JOIN assay_runs a ON a.id=r.reassay_assay_id "
                "ORDER BY r.id DESC"
            ).fetchall()
        )


@router.post("")
def reject_reassay(body: RejectBody, user=Depends(require_roles("assayer", "admin"))):
    """已封样退样：同窗作废正式证与已挂吨账，并新建复检 ASY 跑次。

    口径甲：复检必新 ASY，禁复用旧跑次；新跑次建不起来则整笔拒写回滚，
    跑次正式册零增。争用走「复检跑次修锁」，败方零写正式册、争用痕单列。
    """
    resource_key = _lock_key(body.sample_id)
    with connect() as conn:
        sample = conn.execute("SELECT * FROM sample_seals WHERE id=?", (body.sample_id,)).fetchone()
        if not sample:
            raise HTTPException(404, "矿样不存在")
        if sample["status"] not in ("sealed", "draft"):
            if sample["status"] == "rejected":
                _record_contention(conn, resource_key, user["username"], f"重复退样 {body.code}")
            raise HTTPException(409, "样品状态不可退样")
        if not try_acquire(conn, resource_key, user["username"], LOCK_REASON):
            _record_contention(conn, resource_key, user["username"], f"锁争用 {body.code}")
            raise HTTPException(409, "复检跑次修锁争用：该样品复检写路径被占用")
        bench_id = body.bench_id
        if bench_id is not None:
            if not conn.execute("SELECT id FROM lab_benches WHERE id=?", (bench_id,)).fetchone():
                # 新跑次无合法化验台：整笔拒写回滚，跑次正式册零增
                raise HTTPException(404, "化验台不存在")
        else:
            prev = conn.execute(
                "SELECT bench_id FROM assay_runs WHERE sample_id=? AND bench_id IS NOT NULL "
                "ORDER BY id DESC LIMIT 1",
                (body.sample_id,),
            ).fetchone()
            bench_id = prev["bench_id"] if prev else None
        cert = conn.execute(
            "SELECT * FROM grade_certs WHERE sample_id=? AND cert_kind='official' AND status='active' "
            "ORDER BY id DESC LIMIT 1",
            (body.sample_id,),
        ).fetchone()
        try:
            voided_id = None
            if cert:
                voided_id = cert["id"]
                conn.execute(
                    "UPDATE grade_certs SET status='voided', cert_kind='voided' WHERE id=?",
                    (cert["id"],),
                )
                record_change(
                    conn,
                    "grade_certs",
                    cert["id"],
                    "status",
                    "active",
                    "voided",
                    user["username"],
                )
                # 吨账 hook 须同窗：作废证上已回写的交割吨同窗作废，联查账实
                tonnes = conn.execute(
                    "SELECT * FROM settle_tonnes WHERE grade_cert_id=? AND status='posted'",
                    (cert["id"],),
                ).fetchall()
                for t in tonnes:
                    conn.execute("UPDATE settle_tonnes SET status='void' WHERE id=?", (t["id"],))
                    record_change(
                        conn, "settle_tonnes", t["id"], "status", "posted", "void", user["username"]
                    )
                if tonnes:
                    audit(
                        conn,
                        user["username"],
                        "settle.void_by_reject",
                        body.code,
                        f"同窗作废 {len(tonnes)} 笔已挂吨账",
                    )
            conn.execute(
                "UPDATE sample_seals SET status='rejected' WHERE id=?",
                (body.sample_id,),
            )
            record_change(
                conn,
                "sample_seals",
                body.sample_id,
                "status",
                sample["status"],
                "rejected",
                user["username"],
            )
            # 复检必调化验服务新建 ASY 跑次，禁绑旧跑次
            reassay_code = f"ASY-RE-{body.code}"
            reassay_id = create_assay_run(
                conn,
                code=reassay_code,
                sample_id=body.sample_id,
                bench_id=bench_id,
                operator=user["username"],
                note=f"复检新跑次（退样 {body.code}）",
            )
            audit(conn, user["username"], "assay.start", reassay_code, "退样复检新跑次")
            cur = conn.execute(
                "INSERT INTO reject_reasays(code,sample_id,voided_cert_id,reason,status,opened_at,"
                "opened_by,note,reassay_assay_id) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    body.code,
                    body.sample_id,
                    voided_id,
                    body.reason,
                    "open",
                    time.time(),
                    user["username"],
                    body.note,
                    reassay_id,
                ),
            )
            audit(conn, user["username"], "reject.open", body.code, body.reason)
            release(conn, resource_key, user["username"])
            conn.commit()
        except sqlite3.IntegrityError:
            # 双抢同一样品或编号撞车：整笔回滚，败方零写正式册
            _record_contention(conn, resource_key, user["username"], f"写冲突回滚 {body.code}")
            raise HTTPException(409, "复检跑次修锁争用：整笔回滚")
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower():
                raise
            _record_contention(conn, resource_key, user["username"], f"库锁争用回滚 {body.code}")
            raise HTTPException(409, "复检跑次修锁争用：整笔回滚")
        return row_to_dict(
            conn.execute("SELECT * FROM reject_reasays WHERE id=?", (cur.lastrowid,)).fetchone()
        )
