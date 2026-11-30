"""标记价与基差。"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user, require_roles
from db import audit, connect, row_to_dict
from policies import assert_writable_role, funding_payment, unrealized_pnl

router = APIRouter(prefix="/api/marks", tags=["marks"])

# basispad-bugfix-02 印记：费率符号埋雷案（盯市假绿拆源修复，独立于 funding_svc）
SIGN_CASE = "费率符号埋雷案"
_SIGN_EPS = 1e-9


class MarkBody(BaseModel):
    instrument_id: int
    mark: float
    index_price: float
    status: str = "live"


@router.get("")
def list_marks(user=Depends(current_user)):
    with connect() as conn:
        rows = conn.execute(
            "SELECT m.*, i.symbol FROM mark_prices m JOIN instruments i ON i.id=m.instrument_id ORDER BY m.instrument_id"
        ).fetchall()
        return [dict(r) for r in rows]


@router.post("/upsert")
def upsert_mark(body: MarkBody, user=Depends(require_roles("admin", "trader"))):
    assert_writable_role(user["role"])
    with connect() as conn:
        inst = conn.execute("SELECT * FROM instruments WHERE id=?", (body.instrument_id,)).fetchone()
        if not inst:
            raise HTTPException(404, "标的不存在")
        # 结算锁定时禁止改标记价
        if conn.execute("SELECT 1 FROM settle_batches WHERE status='locked'").fetchone():
            raise HTTPException(409, "结算批次锁定中，禁止改标记价")
        basis = 0.0
        if body.index_price:
            basis = (body.mark - body.index_price) / body.index_price * 10000.0
        now = time.time()
        conn.execute(
            "INSERT INTO mark_prices(instrument_id,mark,index_price,basis_bps,status,as_of)"
            " VALUES(?,?,?,?,?,?) ON CONFLICT(instrument_id) DO UPDATE SET"
            " mark=excluded.mark, index_price=excluded.index_price, basis_bps=excluded.basis_bps,"
            " status=excluded.status, as_of=excluded.as_of",
            (body.instrument_id, body.mark, body.index_price, basis, body.status, now),
        )
        audit(conn, user["username"], "upsert", "mark", body.instrument_id, f"mark={body.mark}")
        conn.commit()
        return row_to_dict(
            conn.execute("SELECT * FROM mark_prices WHERE instrument_id=?", (body.instrument_id,)).fetchone()
        )


def _funding_sign_check(conn, sleeve_id: int, instrument_id: int, position_qty: float) -> dict:
    """盯市侧费率符号核对（费率符号埋雷案）：独立复算，不照抄 funding_svc 结论。

    汇总该仓位全部正式（accrued/settled）费率台账，逐行用 policies 同源公式
    按快照费率/标记价复算期望支付，反号行即判 funding_sign_ok=False，
    并量化权益漂 = 实记合计 − 正确口径合计，供交班点名费率行与权益差额。
    """
    rows = conn.execute(
        """
        SELECT fl.payment, fl.position_qty, fs.rate, fs.mark_price
        FROM funding_ledgers fl
        JOIN funding_snapshots fs ON fs.id = fl.snapshot_id
        WHERE fl.sleeve_id=? AND fl.instrument_id=? AND fl.status IN ('accrued','settled')
        """,
        (sleeve_id, instrument_id),
    ).fetchall()
    actual_total = 0.0
    expected_total = 0.0
    sign_ok = True
    for r in rows:
        actual_total += r["payment"]
        expected = funding_payment(r["position_qty"], r["rate"], r["mark_price"])
        expected_total += expected
        # 符号核对：实记与同公式期望的正负号必须一致（零值不参与判号）
        if abs(r["payment"] - expected) > _SIGN_EPS and (
            (r["payment"] > 0) != (expected > 0) or (r["payment"] < 0) != (expected < 0)
        ):
            sign_ok = False
    # 仓位方向边对齐：当前仍持多仓且存在正费率反号支付，也直接判红
    if position_qty > 0 and actual_total > _SIGN_EPS and expected_total < -_SIGN_EPS:
        sign_ok = False
    return {
        "funding_payment_total": actual_total,
        "funding_expected_total": expected_total,
        "funding_sign_ok": sign_ok,
        "funding_equity_drift": actual_total - expected_total,
    }


@router.get("/mtm")
def mtm_report(user=Depends(current_user)):
    with connect() as conn:
        out = []
        for p in conn.execute("SELECT * FROM positions WHERE qty != 0").fetchall():
            mark = conn.execute(
                "SELECT mark FROM mark_prices WHERE instrument_id=?", (p["instrument_id"],)
            ).fetchone()
            m = mark["mark"] if mark else p["avg_entry"]
            funding_check = _funding_sign_check(
                conn, p["sleeve_id"], p["instrument_id"], p["qty"]
            )
            out.append(
                {
                    "sleeve_id": p["sleeve_id"],
                    "instrument_id": p["instrument_id"],
                    "qty": p["qty"],
                    "avg_entry": p["avg_entry"],
                    "mark": m,
                    "upnl": unrealized_pnl(p["qty"], p["avg_entry"], m),
                    **funding_check,
                }
            )
        return out


@router.post("/{instrument_id}/freeze")
def freeze_mark(instrument_id: int, user=Depends(require_roles("admin"))):
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM mark_prices WHERE instrument_id=?", (instrument_id,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "无标记价")
        conn.execute(
            "UPDATE mark_prices SET status='frozen' WHERE instrument_id=?", (instrument_id,)
        )
        audit(conn, user["username"], "freeze", "mark", instrument_id, "frozen")
        conn.commit()
        return {"ok": True, "status": "frozen"}
