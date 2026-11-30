# -*- coding: utf-8 -*-
"""失败测乙：盯市页把反号支付当成已正确计提的假绿（费率符号埋雷案 · basispad-bugfix-02）。

本夹具的修复源必须落在 marks_svc（标记价盯市服务）与标记价盯市页，
禁止在 funding_svc 里凑字段救红（三红拆源、修复假绿须拆到异服务）。

假绿定义：正式 funding_ledgers 里存在「多头 × 正费率却为正支付」的反号行时，
/api/marks/mtm 仍返回全绿、无任何符号告警，且页面不提示权益被反号支付推偏。
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("BASISPAD_TEST", "1")

import db as dbmod  # noqa: E402

DBMOD_DB = ROOT / "data" / "test_bug_fund_mtm.db"

from app import app  # noqa: E402

FRONTEND_MARKS_VIEW = ROOT / "frontend" / "js" / "views" / "marks_view.js"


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


def _insert_bad_ledger(conn, code="FLG-BAD-MTM-1", snapshot_id=1, sleeve_id=1,
                       instrument_id=1, qty=0.5, bad_payment=3.375):
    """直接落一条反号正式台账：多头正费率却记成正支付（模拟已被埋雷污染的正式区）。"""
    conn.execute(
        "INSERT INTO funding_ledgers(code,snapshot_id,sleeve_id,instrument_id,"
        "position_qty,payment,status,created_at) VALUES(?,?,?,?,?,?,?,?)",
        (code, snapshot_id, sleeve_id, instrument_id, qty, bad_payment, "accrued", time.time()),
    )
    conn.commit()


def test_mtm_flags_inverted_funding_payment(client):
    """盯市接口必须把反号费率支付识别为符号异常，而不是静默假绿。"""
    h = _headers(client)
    with dbmod.connect() as conn:
        # 清掉种子正确台账，让反号行独占该仓位的正式费率区
        conn.execute("DELETE FROM funding_ledgers WHERE code='FLG-1-001'")
        _insert_bad_ledger(conn)

    r = client.get("/api/marks/mtm", headers=h)
    assert r.status_code == 200, r.text
    rows = r.json()
    target = [x for x in rows if x["instrument_id"] == 1 and x["sleeve_id"] == 1]
    assert target, "instrument 1 多头仓位应出现在盯市报表"
    row = target[0]

    # 后端必须显式给出符号核对结论，缺字段即假绿
    assert "funding_sign_ok" in row, "盯市行缺少费率符号核对字段，反号支付被当成假绿"
    assert row["funding_sign_ok"] is False, "反号支付未被盯市页判红"
    assert row.get("funding_payment_total") is not None
    assert row["funding_payment_total"] == pytest.approx(3.375)


def test_mtm_green_only_when_signs_align(client):
    """对照：正常负号支付（种子 FLG-1-001 口径）必须判绿，不能误伤正确数据。"""
    h = _headers(client)
    r = client.get("/api/marks/mtm", headers=h)
    assert r.status_code == 200, r.text
    rows = r.json()
    target = [x for x in rows if x["instrument_id"] == 1 and x["sleeve_id"] == 1]
    assert target
    row = target[0]
    assert row.get("funding_sign_ok") is True
    # 种子行 -3.375：多头正费率的正确负支付
    assert row.get("funding_payment_total") == pytest.approx(-3.375)


def test_mtm_exposes_equity_drift_from_funding(client):
    """交班点名费率行与权益差额：盯市行须带权益差额口径，不能只翻页角标色。"""
    h = _headers(client)
    with dbmod.connect() as conn:
        # 正确口径应为 -3.375，反号记成 +3.375 → 权益被推偏 6.75
        _insert_bad_ledger(conn)

    r = client.get("/api/marks/mtm", headers=h)
    row = [x for x in r.json() if x["instrument_id"] == 1 and x["sleeve_id"] == 1][0]
    assert "funding_equity_drift" in row, "缺少权益差额字段，无法交班点名费率行"
    # 实记合计 = 种子(-3.375) + 反号(+3.375) = 0；正确口径应为 -6.75；漂移 = 0 - (-6.75) = +6.75
    assert row["funding_equity_drift"] == pytest.approx(6.75), (
        "反号支付造成的权益漂应被量化点名，而不是只换色点"
    )


def test_marks_view_renders_textual_sign_warning():
    """页面修复必须是显性文案告警，禁止只改页角标色点。"""
    text = FRONTEND_MARKS_VIEW.read_text(encoding="utf-8")
    assert "funding_sign_ok" in text, "盯市页未消费符号核对字段"
    # 必须有人类可读的告警文案，而非仅一个 class 色点
    assert ("符号" in text or "反号" in text) and ("告警" in text or "异常" in text), (
        "盯市页缺少费率符号异常的显性文案"
    )
