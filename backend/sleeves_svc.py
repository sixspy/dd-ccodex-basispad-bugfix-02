"""策略纸面簿。"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user, require_roles
from db import audit, connect, row_to_dict
from models import SLEEVE_STATUSES
from policies import assert_writable_role, funding_payment

router = APIRouter(prefix="/api/sleeves", tags=["sleeves"])

# basispad-bugfix-02 印记：费率符号埋雷案（策略簿侧符号校正汇总，独立复算）
SIGN_CASE = "费率符号埋雷案"
_SIGN_EPS = 1e-9


class SleeveBody(BaseModel):
    code: str
    title: str
    owner: str
    base_equity: float = 100000
    max_gross_exposure: float = 500000
    status: str = "active"
    note: str = ""


class SleevePatch(BaseModel):
    title: str | None = None
    status: str | None = None
    max_gross_exposure: float | None = None
    note: str | None = None


@router.get("")
def list_sleeves(status: str | None = None, user=Depends(current_user)):
    sql = """
        SELECT s.*,
               COALESCE(f.actual_total, 0.0) AS funding_payment_total,
               COALESCE(f.expected_total, 0.0) AS funding_expected_total,
               COALESCE(f.actual_total, 0.0) - COALESCE(f.expected_total, 0.0) AS funding_equity_drift
        FROM sleeves s
        LEFT JOIN (
            SELECT fl.sleeve_id AS sid,
                   SUM(fl.payment) AS actual_total,
                   SUM(-fl.position_qty * fs.mark_price * fs.rate) AS expected_total
            FROM funding_ledgers fl
            JOIN funding_snapshots fs ON fs.id = fl.snapshot_id
            WHERE fl.status IN ('accrued','settled')
            GROUP BY fl.sleeve_id
        ) f ON f.sid = s.id
    """
    args: list = []
    if status:
        sql += " WHERE s.status=?"
        args.append(status)
    sql += " ORDER BY s.id"
    with connect() as conn:
        out = []
        for r in conn.execute(sql, args).fetchall():
            d = dict(r)
            d["funding_sign_ok"] = abs(d["funding_equity_drift"]) <= _SIGN_EPS
            out.append(d)
        return out


@router.get("/{sid}")
def get_sleeve(sid: int, user=Depends(current_user)):
    with connect() as conn:
        row = conn.execute("SELECT * FROM sleeves WHERE id=?", (sid,)).fetchone()
        if not row:
            raise HTTPException(404, "策略簿不存在")
        positions = [
            dict(r)
            for r in conn.execute("SELECT * FROM positions WHERE sleeve_id=?", (sid,)).fetchall()
        ]
        # 费率符号校正汇总（与 policies 公式同源复算，独立于 funding_svc 落账）
        funding_rows = conn.execute(
            """
            SELECT fl.instrument_id, fl.payment, fl.position_qty, fs.rate, fs.mark_price
            FROM funding_ledgers fl JOIN funding_snapshots fs ON fs.id=fl.snapshot_id
            WHERE fl.sleeve_id=? AND fl.status IN ('accrued','settled')
            """,
            (sid,),
        ).fetchall()
        funding_actual = 0.0
        funding_expected = 0.0
        funding_sign_ok = True
        per_instrument: dict[int, dict] = {}
        for fr in funding_rows:
            expected = funding_payment(fr["position_qty"], fr["rate"], fr["mark_price"])
            funding_actual += fr["payment"]
            funding_expected += expected
            if abs(fr["payment"] - expected) > _SIGN_EPS:
                funding_sign_ok = False
            bucket = per_instrument.setdefault(fr["instrument_id"], {"actual": 0.0, "expected": 0.0})
            bucket["actual"] += fr["payment"]
            bucket["expected"] += expected
        for p in positions:
            f = per_instrument.get(p["instrument_id"], {"actual": 0.0, "expected": 0.0})
            p["funding_payment_total"] = f["actual"]
            p["funding_expected_total"] = f["expected"]
            p["funding_sign_ok"] = abs(f["actual"] - f["expected"]) <= _SIGN_EPS
        margin = row_to_dict(
            conn.execute("SELECT * FROM margin_states WHERE sleeve_id=?", (sid,)).fetchone()
        )
        return {
            **dict(row),
            "positions": positions,
            "margin": margin,
            "funding_payment_total": funding_actual,
            "funding_expected_total": funding_expected,
            "funding_equity_drift": funding_actual - funding_expected,
            "funding_sign_ok": funding_sign_ok,
            "sign_case": SIGN_CASE,
        }


@router.post("")
def create_sleeve(body: SleeveBody, user=Depends(require_roles("admin", "trader"))):
    assert_writable_role(user["role"])
    if body.status not in SLEEVE_STATUSES:
        raise HTTPException(400, "非法状态")
    with connect() as conn:
        if conn.execute("SELECT 1 FROM sleeves WHERE code=?", (body.code,)).fetchone():
            raise HTTPException(409, "code 已存在")
        now = time.time()
        cur = conn.execute(
            "INSERT INTO sleeves(code,title,owner,status,base_equity,max_gross_exposure,created_at,note)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (
                body.code,
                body.title,
                body.owner,
                body.status,
                body.base_equity,
                body.max_gross_exposure,
                now,
                body.note,
            ),
        )
        sid = cur.lastrowid
        conn.execute(
            "INSERT INTO margin_states(sleeve_id,equity,used_margin,available,status,liq_price_hint,updated_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (sid, body.base_equity, 0, body.base_equity, "ok", None, now),
        )
        audit(conn, user["username"], "create", "sleeve", sid, body.code)
        conn.commit()
        return row_to_dict(conn.execute("SELECT * FROM sleeves WHERE id=?", (sid,)).fetchone())


@router.patch("/{sid}")
def patch_sleeve(sid: int, body: SleevePatch, user=Depends(require_roles("admin", "trader"))):
    assert_writable_role(user["role"])
    with connect() as conn:
        row = conn.execute("SELECT * FROM sleeves WHERE id=?", (sid,)).fetchone()
        if not row:
            raise HTTPException(404, "策略簿不存在")
        data = dict(row)
        for k, v in body.model_dump(exclude_none=True).items():
            data[k] = v
        if data["status"] not in SLEEVE_STATUSES:
            raise HTTPException(400, "非法状态")
        conn.execute(
            "UPDATE sleeves SET title=?,status=?,max_gross_exposure=?,note=? WHERE id=?",
            (data["title"], data["status"], data["max_gross_exposure"], data["note"], sid),
        )
        audit(conn, user["username"], "patch", "sleeve", sid, data["status"])
        conn.commit()
        return row_to_dict(conn.execute("SELECT * FROM sleeves WHERE id=?", (sid,)).fetchone())


@router.post("/{sid}/freeze")
def freeze_sleeve(sid: int, user=Depends(require_roles("admin"))):
    with connect() as conn:
        row = conn.execute("SELECT * FROM sleeves WHERE id=?", (sid,)).fetchone()
        if not row:
            raise HTTPException(404, "策略簿不存在")
        conn.execute("UPDATE sleeves SET status='frozen' WHERE id=?", (sid,))
        audit(conn, user["username"], "freeze", "sleeve", sid, row["code"])
        conn.commit()
        return {"ok": True, "status": "frozen"}
