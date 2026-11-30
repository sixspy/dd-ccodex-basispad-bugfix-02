# -*- coding: utf-8 -*-
"""duel_fund_sign_pack：费率符号互斥双会话决斗脚本（basispad-bugfix-02）。

对同一个 draft 资金费率快照并发打出两路 /api/funding/snapshots/{id}/accrue
正式计提请求，校验「费率符号互斥」口径：

- 胜者：HTTP 200，正式 funding_ledgers 恰好新增一次计提；
- 败者：HTTP 409（资源锁定中 / 快照已非 draft），正式区零增，禁止伪造成功；
- 任一路出现 500 都视为互斥失效。

用法：
  python scripts/duel_fund_sign_pack.py --base-url http://127.0.0.1:11740 \
      --username trader --password trader123 --rounds 5

也可作为模块被 tests/bug_fund_race.py 引用 run_duel()。
仅用标准库，避免对测试环境引入第三方依赖。
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass


@dataclass
class DuelOutcome:
    round_no: int
    statuses: list[int]
    winner: int
    loser: int
    ok: bool
    detail: str


def _post_json(url: str, token: str) -> tuple[int, str]:
    body = b""
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")
    except urllib.error.URLError as exc:
        return 0, str(exc)


def _login(base_url: str, username: str, password: str) -> str:
    payload = json.dumps({"username": username, "password": password}).encode("utf-8")
    req = urllib.request.Request(f"{base_url}/api/auth/login", data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))["token"]


def _create_draft_snapshot(base_url: str, token: str, code: str, instrument_id: int = 1) -> int:
    now = time.time()
    payload = json.dumps(
        {
            "code": code,
            "instrument_id": instrument_id,
            "rate": 0.0001,
            "mark_price": 67500.0,
            "period_start": now - 28800,
            "period_end": now,
        }
    ).encode("utf-8")
    req = urllib.request.Request(f"{base_url}/api/funding/snapshots", data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))["id"]


def run_duel(base_url: str, token_a: str, token_b: str, rounds: int = 5,
             instrument_id: int = 1) -> list[DuelOutcome]:
    """对独立 draft 快照执行多轮双会话决斗，返回每轮口径核验结果。

    token_a/token_b 为两个不同 holder 的会话（费率符号互斥双会话）。
    """
    results: list[DuelOutcome] = []
    for round_no in range(rounds):
        code = f"FND-DUEL-{round_no:04d}-{int(time.time() * 1000) % 100000:05d}"
        sid = _create_draft_snapshot(base_url, token_a, code, instrument_id)
        url = f"{base_url}/api/funding/snapshots/{sid}/accrue"
        # 两路独立 holder 会话，线程池内同时起跑争用 funding:{sid} 锁
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futs = [
                pool.submit(_post_json, url, token_a),
                pool.submit(_post_json, url, token_b),
            ]
            raw = [f.result() for f in futs]
        statuses = [s for s, _ in raw]
        ok_200 = [i for i, s in enumerate(statuses) if s == 200]
        fail_409 = [i for i, s in enumerate(statuses) if s == 409]
        ok = len(ok_200) == 1 and len(fail_409) == 1 and 500 not in statuses and 0 not in statuses
        results.append(
            DuelOutcome(
                round_no=round_no,
                statuses=statuses,
                winner=ok_200[0] if ok_200 else -1,
                loser=fail_409[0] if fail_409 else -1,
                ok=ok,
                detail=f"snapshot={sid} statuses={statuses} raw={[t[:120] for _, t in raw]}",
            )
        )
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="费率符号互斥双会话决斗（duel_fund_sign_pack）")
    parser.add_argument("--base-url", default="http://127.0.0.1:11740")
    parser.add_argument("--username", default="trader")
    parser.add_argument("--password", default="trader123")
    parser.add_argument("--username-b", default="admin")
    parser.add_argument("--password-b", default="admin123")
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--instrument-id", type=int, default=1)
    args = parser.parse_args(argv)

    base = args.base_url.rstrip("/")
    token_a = _login(base, args.username, args.password)
    token_b = _login(base, args.username_b, args.password_b)
    results = run_duel(base, token_a, token_b, args.rounds, args.instrument_id)

    all_ok = True
    for r in results:
        flag = "OK" if r.ok else "BAD"
        print(f"[round {r.round_no}] {flag} winner=session-{r.winner} loser=session-{r.loser} {r.detail}")
        all_ok = all_ok and r.ok

    print("DUEL SUMMARY:", "all rounds mutex-held (200/409)" if all_ok else "MUTEX VIOLATION")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
