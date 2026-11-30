# -*- coding: utf-8 -*-
"""符号消缺复现夹具起笔：正费率多头支付符号为正（费率符号埋雷案 · basispad-bugfix-02）。

甲路径正确性口径（符号修复正确性口径）：
- 多头正费率的 payment 必须为负，且与 policies.funding_payment 公式同源；
- 一旦符号错误，整笔计提回滚，正式 funding_ledgers 零增、快照保持 draft、
  仓位 realized_pnl 零改；
- 禁止第三路旁门：不存在影子/草案台账表，正式区只允许 accrued/settled/void 形态。
本模块只准打 funding_svc / policies 侧的红，不触碰登录。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("BASISPAD_TEST", "1")

import db as dbmod  # noqa: E402

# 独立测试库，避免与冒烟套件及并发争用套件互相串数据
DBMOD_DB = ROOT / "data" / "test_bug_fund_sign.db"

import funding_svc  # noqa: E402
import policies  # noqa: E402
from app import app  # noqa: E402


@pytest.fixture()
def client():
    dbmod.DB_PATH = DBMOD_DB
    if DBMOD_DB.exists():
        DBMOD_DB.unlink()
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _headers(client, username="trader", password="trader123"):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _new_snapshot(client, h, code, instrument_id=1, rate=0.0001, mark_price=67500.0):
    now = 1795800000.0
    r = client.post(
        "/api/funding/snapshots",
        headers=h,
        json={
            "code": code,
            "instrument_id": instrument_id,
            "rate": rate,
            "mark_price": mark_price,
            "period_start": now - 28800,
            "period_end": now,
        },
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _ledger_rows(conn, snapshot_id: int):
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM funding_ledgers WHERE snapshot_id=? ORDER BY id", (snapshot_id,)
        ).fetchall()
    ]


def test_long_positive_rate_payment_must_be_negative(client):
    """失败测甲：核多头正式 payment 仍为正（埋雷现状为 +，口径要求为 −）。"""
    h = _headers(client)
    sid = _new_snapshot(client, h, "FND-RED-SIGN-01", instrument_id=1, rate=0.0001, mark_price=67500.0)
    r = client.post(f"/api/funding/snapshots/{sid}/accrue", headers=h)
    assert r.status_code == 200, r.text

    with dbmod.connect() as conn:
        rows = _ledger_rows(conn, sid)
        long_rows = [x for x in rows if x["position_qty"] > 0]
        assert long_rows, "instrument 1 上存在多头仓位，应至少有一行正式台账"
        for row in long_rows:
            # 多头 × 正费率 × 正标记价：支付方向必须为负
            assert row["payment"] < 0, (
                f"正费率多头支付符号为正：payment={row['payment']}（费率符号埋雷案）"
            )
            assert row["status"] == "accrued"
        # 与公式同源：台账数必须等于公式口径，不允许服务端另写一套符号
        snap = conn.execute("SELECT * FROM funding_snapshots WHERE id=?", (sid,)).fetchone()
        for row in rows:
            expected = policies.funding_payment(
                row["position_qty"], snap["rate"], snap["mark_price"]
            )
            assert row["payment"] == pytest.approx(expected)


def test_short_position_keeps_formula_direction(client):
    """空头正费率收取为正：公式两侧对称，修负号不得误伤空头方向。"""
    h = _headers(client)
    # instrument 2 上为空头仓位 qty=-4，给正费率
    sid = _new_snapshot(client, h, "FND-RED-SIGN-02", instrument_id=2, rate=0.0002, mark_price=3520.5)
    r = client.post(f"/api/funding/snapshots/{sid}/accrue", headers=h)
    assert r.status_code == 200, r.text
    with dbmod.connect() as conn:
        rows = _ledger_rows(conn, sid)
        short_rows = [x for x in rows if x["position_qty"] < 0]
        assert short_rows
        for row in short_rows:
            assert row["payment"] > 0, "空头在正费率下应收取（payment>0）"
            expected = policies.funding_payment(
                row["position_qty"], 0.0002, 3520.5
            )
            assert row["payment"] == pytest.approx(expected)


def test_seed_ledger_already_uses_negative_payment(client):
    """种子正式台账 FLG-1-001 即正确负号锚点：公式修复后必须与之一致。"""
    with dbmod.connect() as conn:
        row = conn.execute(
            "SELECT * FROM funding_ledgers WHERE code='FLG-1-001'"
        ).fetchone()
        assert row is not None
        assert row["payment"] < 0
        # 同口径复算：0.5 BTC × 67500 × 0.0001 = 3.375，多头支付为 -3.375
        assert policies.funding_payment(0.5, 0.0001, 67500.0) == pytest.approx(row["payment"])


def test_sign_failure_rolls_back_whole_accrual(client, monkeypatch):
    """符号错误则整笔回滚：正式 ledger 零增、快照留 draft、已实现零改。"""
    h = _headers(client)
    sid = _new_snapshot(client, h, "FND-RED-SIGN-03", instrument_id=1, rate=0.0001)

    with dbmod.connect() as conn:
        before_realized = {
            r["id"]: r["realized_pnl"]
            for r in conn.execute("SELECT id, realized_pnl FROM positions").fetchall()
        }
        before_ledger_count = conn.execute("SELECT COUNT(*) c FROM funding_ledgers").fetchone()["c"]

    # 模拟符号再次被反转（回归护栏）：产出多头正支付的坏值
    def broken_payment(position_qty, rate, mark):
        return position_qty * mark * rate

    monkeypatch.setattr(funding_svc, "funding_payment", broken_payment)

    r = client.post(f"/api/funding/snapshots/{sid}/accrue", headers=h)
    assert r.status_code in (400, 422, 500), r.text

    with dbmod.connect() as conn:
        # 正式区零增
        assert conn.execute("SELECT COUNT(*) c FROM funding_ledgers").fetchone()["c"] == before_ledger_count
        assert _ledger_rows(conn, sid) == []
        snap = conn.execute("SELECT status FROM funding_snapshots WHERE id=?", (sid,)).fetchone()
        assert snap["status"] == "draft", "回滚后快照必须仍是 draft，不得假冒成功"
        # 已实现盈亏零改
        after_realized = {
            r["id"]: r["realized_pnl"]
            for r in conn.execute("SELECT id, realized_pnl FROM positions").fetchall()
        }
        assert after_realized == before_realized, "符号错误回滚不得污染仓位已实现盈亏"


def test_no_shadow_bypass_table_or_status(client):
    """禁止第三路旁门：库内不得出现影子/草案费率台账，正式台账状态只走正式口径。"""
    h = _headers(client)
    sid = _new_snapshot(client, h, "FND-RED-SIGN-04", instrument_id=1, rate=0.0001)
    r = client.post(f"/api/funding/snapshots/{sid}/accrue", headers=h)
    assert r.status_code == 200, r.text

    with dbmod.connect() as conn:
        tables = {
            r["name"]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        shadow_tables = [t for t in tables if "shadow" in t.lower() or "draft_ledger" in t.lower()]
        assert shadow_tables == [], f"发现影子台账旁门：{shadow_tables}"

        statuses = {
            r["status"]
            for r in conn.execute("SELECT DISTINCT status FROM funding_ledgers").fetchall()
        }
        assert statuses <= {"accrued", "settled", "void"}, f"正式台账混入非正式状态：{statuses}"
