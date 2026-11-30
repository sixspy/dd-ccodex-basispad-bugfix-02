# -*- coding: utf-8 -*-
"""失败测丙：两路抢「费率符号互斥」无锁双成（费率符号埋雷案 · basispad-bugfix-02）。

争用段独立：同一 draft 费率快照的两次并发正式计提，资源锁 funding:{sid} 必须串行化——
胜者 200 且正式落账，败者 409 且正式区零增、不得伪造成功；任何一路都不许 500。
修复源落在 locks（锁原语原子化）与 funding_svc（争用失败显式回滚），
配合 scripts/duel_fund_sign_pack 双请求脚本。
"""
from __future__ import annotations

import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("BASISPAD_TEST", "1")

import db as dbmod  # noqa: E402

DBMOD_DB = ROOT / "data" / "test_bug_fund_race.db"

from app import app  # noqa: E402

DUEL_SCRIPT = ROOT / "scripts" / "duel_fund_sign_pack.py"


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


def _new_snapshot(client, h, code, instrument_id=1, rate=0.0001):
    now = 1795800000.0
    r = client.post(
        "/api/funding/snapshots",
        headers=h,
        json={
            "code": code,
            "instrument_id": instrument_id,
            "rate": rate,
            "mark_price": 67500.0,
            "period_start": now - 28800,
            "period_end": now,
        },
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _fire(client, sid, headers_a, headers_b, barrier: threading.Barrier, outcomes: list, idx: int):
    # 双会话（不同 holder）在同一屏障前对齐，最大化争用锁行
    barrier.wait()
    headers = headers_a if idx == 0 else headers_b
    r = client.post(f"/api/funding/snapshots/{sid}/accrue", headers=headers)
    outcomes[idx] = (r.status_code, r.text)


def test_concurrent_accrue_mutex_one_winner(client):
    """两路并发计提同一快照：恰好一成一败，败者零正式改。"""
    h = _headers(client)
    h2 = _headers(client, username="admin", password="admin123")
    sid = _new_snapshot(client, h, "FND-RED-RACE-01")

    with dbmod.connect() as conn:
        before_count = conn.execute("SELECT COUNT(*) c FROM funding_ledgers").fetchone()["c"]

    # 两个不同 holder 会话并发，考验锁行的原子 upsert
    barrier = threading.Barrier(2)
    outcomes: list = [None, None]
    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(_fire, client, sid, h, h2, barrier, outcomes, i) for i in range(2)]
        for f in futs:
            f.result()

    codes = [o[0] for o in outcomes]
    assert 500 not in codes, f"争用打出 500，锁/事务未兜住：{outcomes}"
    # 并发胜负顺序不确定，按集合口径核验：恰好一成(200)一败(409)
    assert sorted(codes) == [200, 409], f"互斥口径要求一成(200)一败(409)，实际：{outcomes}"
    loser_text = next(o[1] for o in outcomes if o[0] == 409)
    # 败者两条合法裁决：持锁期撞锁闸，或胜者已完成释放后撞 draft 状态闸；均零正式写
    assert ("资源锁定中" in loser_text) or ("仅 draft 可计提" in loser_text), (
        f"败者未被锁闸/状态闸正确裁决：{loser_text}"
    )

    with dbmod.connect() as conn:
        snap = conn.execute("SELECT status FROM funding_snapshots WHERE id=?", (sid,)).fetchone()
        assert snap["status"] == "accrued"
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM funding_ledgers WHERE snapshot_id=?", (sid,)
            ).fetchall()
        ]
        # 仓位只有一个多头：正式台账只允许胜者写一次，败者零正式改
        assert len(rows) == 1, f"无锁双成导致重复正式台账：{len(rows)} 行"
        total = conn.execute("SELECT COUNT(*) c FROM funding_ledgers").fetchone()["c"]
        assert total == before_count + 1
        # 锁必须释放，不残留
        locks = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM write_locks WHERE resource=?", (f"funding:{sid}",)
            ).fetchall()
        ]
        assert locks == [], f"争用结束后锁未释放：{locks}"


def test_repeated_duel_rounds_never_double_commit(client):
    """多轮决斗：每轮都只能有一笔正式计提，杜绝时序侥幸。"""
    h = _headers(client)
    h2 = _headers(client, username="admin", password="admin123")
    for round_no in range(5):
        sid = _new_snapshot(client, h, f"FND-RED-RACE-R{round_no:02d}")
        barrier = threading.Barrier(2)
        outcomes: list = [None, None]
        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = [pool.submit(_fire, client, sid, h, h2, barrier, outcomes, i) for i in range(2)]
            for f in futs:
                f.result()
        codes = [o[0] for o in outcomes]
        assert sorted(codes) == [200, 409], f"第 {round_no} 轮互斥失败：{outcomes}"
        with dbmod.connect() as conn:
            n = conn.execute(
                "SELECT COUNT(*) c FROM funding_ledgers WHERE snapshot_id=?", (sid,)
            ).fetchone()["c"]
            assert n == 1, f"第 {round_no} 轮正式台账重复：{n}"


def test_duel_pack_script_mounted():
    """并发双请求脚本必须挂载在 scripts/duel_fund_sign_pack。"""
    assert DUEL_SCRIPT.exists(), "缺少并发双请求脚本 duel_fund_sign_pack"
    text = DUEL_SCRIPT.read_text(encoding="utf-8")
    assert "funding" in text and "accrue" in text
    # 脚本自身须声明互斥成败口径，败方禁伪造成功
    assert "409" in text and "200" in text


def test_lock_primitive_is_atomic_upsert():
    """锁原语须用原子 upsert 占位，禁止先 SELECT 后 INSERT 的检查-执行窗口。"""
    locks_text = (ROOT / "backend" / "locks.py").read_text(encoding="utf-8")
    assert "ON CONFLICT" in locks_text.upper(), (
        "acquire_lock 仍为 SELECT-then-INSERT 竞态窗口，争用段不独立"
    )
    # 连接级 busy 等待，避免并发写撞出 500
    db_text = (ROOT / "backend" / "db.py").read_text(encoding="utf-8")
    assert "busy_timeout" in db_text, "缺少 busy_timeout，并发写易抛 database is locked"
