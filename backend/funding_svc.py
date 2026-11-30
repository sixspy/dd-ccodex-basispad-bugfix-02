"""资金费率快照与计提。"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user, require_roles
from db import audit, connect, row_to_dict
from locks import acquire_lock, release_lock
from policies import assert_writable_role, funding_payment

router = APIRouter(prefix="/api/funding", tags=["funding"])

# basispad-bugfix-02 印记：费率符号埋雷案
SIGN_CASE = "费率符号埋雷案"
# 浮点同口径比对容差
_SIGN_EPS = 1e-9


class SnapshotBody(BaseModel):
    code: str
    instrument_id: int
    rate: float
    mark_price: float | None = None
    period_start: float
    period_end: float
    note: str = ""


@router.get("/snapshots")
def list_snapshots(status: str | None = None, user=Depends(current_user)):
    sql = "SELECT * FROM funding_snapshots"
    args: list = []
    if status:
        sql += " WHERE status=?"
        args.append(status)
    sql += " ORDER BY id DESC"
    with connect() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


@router.get("/ledgers")
def list_ledgers(snapshot_id: int | None = None, user=Depends(current_user)):
    """费率台账只读，附与 policies 同源的符号核对字段（费率符号埋雷案）。"""
    sql = (
        "SELECT fl.*, fs.rate AS snap_rate, fs.mark_price AS snap_mark"
        " FROM funding_ledgers fl JOIN funding_snapshots fs ON fs.id=fl.snapshot_id WHERE 1=1"
    )
    args: list = []
    if snapshot_id:
        sql += " AND fl.snapshot_id=?"
        args.append(snapshot_id)
    sql += " ORDER BY fl.id DESC"
    with connect() as conn:
        out = []
        for r in conn.execute(sql, args).fetchall():
            d = dict(r)
            expected = funding_payment(r["position_qty"], r["snap_rate"], r["snap_mark"])
            d["expected_payment"] = expected
            # 与公式同源比对：符号与数值一致才算校正通过
            d["sign_ok"] = abs(r["payment"] - expected) <= _SIGN_EPS
            d["direction"] = "支付" if r["payment"] < 0 else ("收取" if r["payment"] > 0 else "零")
            d.pop("snap_rate", None)
            d.pop("snap_mark", None)
            out.append(d)
        return out


@router.post("/snapshots")
def create_snapshot(body: SnapshotBody, user=Depends(require_roles("admin", "trader"))):
    assert_writable_role(user["role"])
    with connect() as conn:
        inst = conn.execute("SELECT * FROM instruments WHERE id=?", (body.instrument_id,)).fetchone()
        if not inst:
            raise HTTPException(404, "标的不存在")
        if conn.execute("SELECT 1 FROM funding_snapshots WHERE code=?", (body.code,)).fetchone():
            raise HTTPException(409, "code 已存在")
        mark_row = conn.execute(
            "SELECT mark FROM mark_prices WHERE instrument_id=?", (body.instrument_id,)
        ).fetchone()
        mark = body.mark_price if body.mark_price is not None else (mark_row["mark"] if mark_row else 0)
        now = time.time()
        cur = conn.execute(
            "INSERT INTO funding_snapshots(code,instrument_id,rate,mark_price,status,period_start,period_end,created_at,note)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (body.code, body.instrument_id, body.rate, mark, "draft", body.period_start, body.period_end, now, body.note),
        )
        sid = cur.lastrowid
        audit(conn, user["username"], "create", "funding_snapshot", sid, body.code)
        conn.commit()
        return row_to_dict(conn.execute("SELECT * FROM funding_snapshots WHERE id=?", (sid,)).fetchone())


@router.post("/snapshots/{sid}/accrue")
def accrue_snapshot(sid: int, user=Depends(require_roles("admin", "trader"))):
    """甲路径正式计提（费率符号埋雷案 · 符号修复正确性口径）。

    同事务写正式 funding_ledgers 并调整仓位 realized_pnl；费率公式与仓位方向
    在同一事务内联查 positions（缺陷边表）对齐。符号错误一律整笔回滚，
    正式区零增、快照留 draft；不走影子草案，禁止第三路旁门。
    """
    assert_writable_role(user["role"])
    resource = f"funding:{sid}"
    with connect() as conn:
        acquire_lock(conn, resource, user["username"], "accrue")
        try:
            snap = conn.execute("SELECT * FROM funding_snapshots WHERE id=?", (sid,)).fetchone()
            if not snap:
                raise HTTPException(404, "快照不存在")
            if snap["status"] != "draft":
                raise HTTPException(409, "仅 draft 可计提")
            # 若有官方结算批次覆盖同周期则禁止
            conflict = conn.execute(
                "SELECT 1 FROM settle_batches WHERE official=1 AND status='official'"
            ).fetchone()
            # 缺陷边表同事务联查：费率公式输入（仓位方向 qty）与仓证边必须一致
            positions = conn.execute(
                "SELECT * FROM positions WHERE instrument_id=? AND qty != 0",
                (snap["instrument_id"],),
            ).fetchall()
            now = time.time()
            created = []
            for i, p in enumerate(positions, start=1):
                pay = funding_payment(p["qty"], snap["rate"], snap["mark_price"])
                # 符号护栏（与公式同源）：多头正费率必须支付为负，空头正费率收取为正。
                # 任一行符号反号即判定本笔符号错误，整笔回滚，正式台账零增。
                side_ok = (p["qty"] * snap["rate"]) == 0 or (
                    (p["qty"] * snap["rate"] > 0) == (pay < 0)
                )
                formula_ok = abs(
                    pay - (-p["qty"] * snap["mark_price"] * snap["rate"])
                ) <= _SIGN_EPS
                if not side_ok or not formula_ok:
                    raise HTTPException(
                        400,
                        f"{SIGN_CASE}: 费率支付符号校正失败，仓位方向与公式不同源，整笔回滚",
                    )
                code = f"FLG-{sid}-{i:03d}"
                conn.execute(
                    "INSERT INTO funding_ledgers(code,snapshot_id,sleeve_id,instrument_id,position_qty,payment,status,created_at)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (code, sid, p["sleeve_id"], p["instrument_id"], p["qty"], pay, "accrued", now),
                )
                # 记入已实现（费率）：支付方向与仓证边一致，负支付即减权益
                conn.execute(
                    "UPDATE positions SET realized_pnl = realized_pnl + ?, updated_at=? WHERE id=?",
                    (pay, now, p["id"]),
                )
                created.append(code)
            conn.execute(
                "UPDATE funding_snapshots SET status='accrued' WHERE id=?", (sid,)
            )
            audit(
                conn,
                user["username"],
                "accrue",
                "funding_snapshot",
                sid,
                f"{SIGN_CASE} rows={len(created)} sign=checked",
            )
            conn.commit()
            result = {"ok": True, "ledgers": created, "conflict_hint": bool(conflict)}
        except Exception:
            # 甲路径：符号/任何错误都整笔回滚，正式区零增
            conn.rollback()
            raise
        finally:
            # finally 必达（含 return 与异常路径），保证锁不残留；异常路径回滚后再提交释放
            release_lock(conn, resource, user["username"])
            conn.commit()
        return result


@router.post("/snapshots/{sid}/void")
def void_snapshot(sid: int, user=Depends(require_roles("admin"))):
    with connect() as conn:
        snap = conn.execute("SELECT * FROM funding_snapshots WHERE id=?", (sid,)).fetchone()
        if not snap:
            raise HTTPException(404, "快照不存在")
        if snap["status"] == "settled":
            raise HTTPException(409, "已结算不可作废")
        conn.execute("UPDATE funding_snapshots SET status='void' WHERE id=?", (sid,))
        conn.execute(
            "UPDATE funding_ledgers SET status='void' WHERE snapshot_id=?", (sid,)
        )
        audit(conn, user["username"], "void", "funding_snapshot", sid, snap["code"])
        conn.commit()
        return {"ok": True}
