"""审计日志只读。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from auth import current_user
from db import connect, rows_to_list

router = APIRouter(prefix="/api/audit", tags=["audit"])


@router.get("")
def list_audit(
    user=Depends(current_user),
    action: str | None = Query(None),
    limit: int = Query(200, le=500),
):
    with connect() as conn:
        q = "SELECT * FROM audit_logs WHERE 1=1"
        args: list = []
        if action:
            q += " AND action LIKE ?"
            args.append(f"%{action}%")
        q += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return rows_to_list(conn.execute(q, args).fetchall())


@router.get("/contentions")
def list_contentions(user=Depends(current_user), limit: int = Query(200, le=500)):
    """争用痕单列：复检跑次修锁等写路径的败方 contend 痕，独立钩稽。"""
    with connect() as conn:
        return rows_to_list(
            conn.execute(
                "SELECT * FROM lock_events WHERE action='contend' ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        )