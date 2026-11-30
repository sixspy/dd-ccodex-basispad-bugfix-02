"""写路径资源锁。"""
from __future__ import annotations

import sqlite3
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user
from db import connect

router = APIRouter(prefix="/api/locks", tags=["locks"])


class LockBody(BaseModel):
    resource: str
    reason: str = ""
    ttl_sec: int = 120


def acquire_lock(conn, resource: str, holder: str, reason: str = "", ttl_sec: int = 120) -> None:
    """争用段独立（费率符号埋雷案 · 费率符号互斥）。

    原子 upsert 占位，消除旧实现 SELECT-then-INSERT 的检查-执行竞态窗口：
    过期锁先清理，随后单条 INSERT ... ON CONFLICT 决定归属——
    持锁者本人可重入覆盖，他人持锁则由唯一约束冲突转 409。
    """
    now = time.time()
    conn.execute("DELETE FROM write_locks WHERE expires_at < ?", (now,))
    try:
        conn.execute(
            "INSERT INTO write_locks(resource,holder,reason,expires_at) VALUES(?,?,?,?)"
            " ON CONFLICT(resource) DO UPDATE SET"
            " holder=excluded.holder, reason=excluded.reason, expires_at=excluded.expires_at"
            " WHERE write_locks.holder=excluded.holder OR write_locks.expires_at < ?",
            (resource, holder, reason, now + ttl_sec, now),
        )
    except sqlite3.IntegrityError:
        row = conn.execute(
            "SELECT holder FROM write_locks WHERE resource=?", (resource,)
        ).fetchone()
        owner = row["holder"] if row else "unknown"
        raise HTTPException(409, f"资源锁定中: {resource} by {owner}")
    # 兜底：若 WHERE 不匹配则 upsert 为空更新，需复查归属
    row = conn.execute(
        "SELECT holder FROM write_locks WHERE resource=?", (resource,)
    ).fetchone()
    if not row or row["holder"] != holder:
        owner = row["holder"] if row else "unknown"
        raise HTTPException(409, f"资源锁定中: {resource} by {owner}")


def release_lock(conn, resource: str, holder: str) -> None:
    conn.execute("DELETE FROM write_locks WHERE resource=? AND holder=?", (resource, holder))


@router.get("")
def list_locks(user=Depends(current_user)):
    with connect() as conn:
        rows = conn.execute("SELECT * FROM write_locks ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]


@router.post("/acquire")
def api_acquire(body: LockBody, user=Depends(current_user)):
    with connect() as conn:
        acquire_lock(conn, body.resource, user["username"], body.reason, body.ttl_sec)
        conn.commit()
    return {"ok": True, "resource": body.resource, "holder": user["username"]}


@router.post("/release")
def api_release(body: LockBody, user=Depends(current_user)):
    with connect() as conn:
        release_lock(conn, body.resource, user["username"])
        conn.commit()
    return {"ok": True}
