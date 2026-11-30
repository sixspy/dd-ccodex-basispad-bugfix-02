"""变更与业务历史聚合。"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from auth import current_user
from db import connect

router = APIRouter(prefix="/api/history", tags=["history"])

# basispad-bugfix-02 印记：费率符号埋雷案（时间线侧符号校正标注）
SIGN_CASE = "费率符号埋雷案"


def _annotate_funding_event(conn, snapshot_id) -> dict:
    """时间线费率事件附符号核对结论，反号支付在历史上不得显示为正常计提。"""
    rows = conn.execute(
        """
        SELECT fl.payment, fl.position_qty, fs.rate, fs.mark_price
        FROM funding_ledgers fl JOIN funding_snapshots fs ON fs.id=fl.snapshot_id
        WHERE fl.snapshot_id=? AND fl.status IN ('accrued','settled')
        """,
        (snapshot_id,),
    ).fetchall()
    if not rows:
        return {"sign_case": SIGN_CASE, "funding_sign_ok": None}
    bad = [r for r in rows if abs(r["payment"] - (-r["position_qty"] * r["mark_price"] * r["rate"])) > 1e-9]
    return {
        "sign_case": SIGN_CASE,
        "funding_sign_ok": not bad,
        "funding_inverted_rows": len(bad),
    }


@router.get("/timeline")
def timeline(user=Depends(current_user)):
    with connect() as conn:
        events = []
        for r in conn.execute(
            "SELECT id, code, status, created_at, 'ticket' AS kind FROM tickets ORDER BY id DESC LIMIT 30"
        ).fetchall():
            events.append(dict(r))
        for r in conn.execute(
            "SELECT id, code, source AS status, created_at, 'fill' AS kind FROM fills ORDER BY id DESC LIMIT 30"
        ).fetchall():
            events.append(dict(r))
        for r in conn.execute(
            "SELECT id, code, status, created_at, 'funding' AS kind FROM funding_snapshots ORDER BY id DESC LIMIT 20"
        ).fetchall():
            d = dict(r)
            d.update(_annotate_funding_event(conn, r["id"]))
            events.append(d)
        for r in conn.execute(
            "SELECT id, code, status, created_at, 'settle' AS kind FROM settle_batches ORDER BY id DESC LIMIT 20"
        ).fetchall():
            events.append(dict(r))
        for r in conn.execute(
            "SELECT id, code, status, created_at, 'liq' AS kind FROM liquidation_queue ORDER BY id DESC LIMIT 20"
        ).fetchall():
            events.append(dict(r))
        events.sort(key=lambda x: x.get("created_at") or 0, reverse=True)
        return events[:80]
