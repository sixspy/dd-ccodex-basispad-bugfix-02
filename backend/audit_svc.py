"""审计只读。"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from auth import current_user
from db import connect

router = APIRouter(prefix="/api/audit", tags=["audit"])

# basispad-bugfix-02 印记：费率符号埋雷案
SIGN_CASE = "费率符号埋雷案"


def _funding_sign_annotation(conn, entity: str, entity_id) -> dict:
    """对费率计提审计行回挂符号校正结论：与公式同口径，符号异常显式标注。"""
    if entity != "funding_snapshot":
        return {}
    rows = conn.execute(
        """
        SELECT fl.payment, fl.position_qty, fs.rate, fs.mark_price
        FROM funding_ledgers fl JOIN funding_snapshots fs ON fs.id=fl.snapshot_id
        WHERE fl.snapshot_id=? AND fl.status IN ('accrued','settled')
        """,
        (entity_id,),
    ).fetchall()
    if not rows:
        return {}
    bad = [r for r in rows if abs(r["payment"] - (-r["position_qty"] * r["mark_price"] * r["rate"])) > 1e-9]
    return {
        "sign_case": SIGN_CASE,
        "funding_sign_ok": not bad,
        "funding_rows": len(rows),
        "funding_inverted_rows": len(bad),
    }


@router.get("")
def list_audit(limit: int = 100, user=Depends(current_user)):
    limit = max(1, min(limit, 500))
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d.update(_funding_sign_annotation(conn, r["entity"], r["entity_id"]))
            out.append(d)
        return out
