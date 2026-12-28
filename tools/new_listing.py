#!/usr/bin/env python3
"""신규 상장 종목 찾기 (2026-12-28 사용자 요청 — 신규주는 시총과 상관없이 종목정보가 뜨게, 토큰 0).

  python3 tools/new_listing.py update [--budget 60]   # 종목 목록에 처음 나타난 종목만 확인 (웹 배포 회차마다, 보통 몇 초)
  python3 tools/new_listing.py list                   # 등록된 신규 상장 종목

왜: 종목 페이지·팝업·검색은 '시총 2천억↑ 또는 기업 카드가 있는 종목'만 자료를 받아서, 그보다 작은 신규주는 아무것도 뜨지 않았다.
어떻게: data/listings.json의 known(이미 확인한 종목코드)에 없는 종목이 목록(universe.py)에 나타나면 네이버 일봉의 첫 거래일을 보고
  SINCE 뒤에 처음 거래된 종목이면 items에 넣는다. 코넥스·스팩에서 넘어온 종목(코드가 그대로)은 넘어온 날을 상장일로 본다.
  items에 든 종목은 new_highs.universe_info(new=True)를 거쳐 개요·일봉·주봉·실적·수급·화면이 시총과 상관없이 자료를 받는다.
  감시 목록·업종 순위·신고가 같은 판정의 대상은 그대로 시총 2천억↑이다(매매 규칙 고정).
한계: 상장일은 네이버 일봉의 첫 날 · 아직 거래가 시작되지 않은 종목은 첫 봉이 생긴 뒤에 잡힌다. 출처: 네이버(비공식).
"""
import argparse
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DATA, http_get  # noqa: E402
from naver_quote import KST  # noqa: E402

PATH = DATA / "listings.json"
SINCE = "20250501"   # 처음 만들 때 '최근 상장'으로 본 시작일


def load():
    try:
        return json.loads(PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"items": {}, "waiting": {}, "known": []}


def items():
    return load().get("items") or {}


def kind(s):
    """개별 종목이면 None, 아니면 빼는 이유. 코넥스·스팩은 나중에 넘어올 수 있어 따로 기억한다."""
    from backtest import is_etf
    n = s["name"]
    if s.get("market") in ("KONEX", "2"):
        return "코넥스"
    if "스팩" in n or "기업인수목적" in n:
        return "스팩"
    if is_etf(n) or "ETN" in n or "클래스" in n or not s["code"].endswith("0") or re.search(r"우$|우B$|우\(", n):
        return "제외"
    return None


def is_stock(code):
    """네이버 종류 표시가 개별 주식인가 (이름으로 못 거른 펀드·ETF를 뺀다). 못 받으면 None."""
    try:
        return json.loads(http_get(f"https://m.stock.naver.com/api/stock/{code}/basic", timeout=8)).get("stockEndType") == "stock"
    except Exception:
        return None


def first_day(code, now):
    """첫 거래일(YYYYMMDD). 거래가 없으면 '', 못 받으면 None. 월봉으로 먼저 거르고 최근 상장만 일봉으로 날짜를 본다."""
    from screener import SISE

    def get(tf, start):
        raw = http_get(SISE, {"symbol": code, "requestType": 1, "timeframe": tf, "startTime": start, "endTime": now.strftime("%Y%m%d")}, timeout=10).decode("utf-8", "replace")
        return re.findall(r"\[\"(\d{8})\"", raw)
    try:
        m = get("month", "20240101")
        if not m:
            return ""
        if m[0][:6] < SINCE[:6]:
            return m[0]
        d = get("day", m[0][:6] + "01")
        return d[0] if d else ""
    except Exception:
        return None


def update(budget=60, workers=4):
    from universe import load as universe
    now, t0 = datetime.now(KST), time.time()
    L = load()
    known, it, wait = set(L.get("known") or []), L.get("items") or {}, L.get("waiting") or {}
    todo, new = [], []
    for s in universe()["stocks"]:
        c, k = s["code"], kind(s)
        if k in ("코넥스", "스팩"):
            wait[c] = k
        elif not k and c in wait:   # 코넥스 → 코스닥 이전 · 스팩 합병: 코드가 그대로라 첫 거래일로는 알 수 없다
            it[c] = {"name": s["name"], "market": s["market"], "listed": now.strftime("%Y%m%d"), "from": wait.pop(c)}
            known.add(c); new.append(c)
        elif not k and c not in known:
            todo.append(s)
        if c in it:
            it[c]["name"] = s["name"]
    todo.sort(key=lambda s: -(s.get("market_cap_eok") or 0))

    def one(s):
        if time.time() - t0 > budget:
            return s, None
        return s, first_day(s["code"], now)
    left = 0
    with ThreadPoolExecutor(workers) as ex:
        for s, d in ex.map(one, todo):
            if not d:   # 못 받았거나 아직 거래 전 → 다음 회차에 다시
                left += 1
                continue
            ok = is_stock(s["code"]) if d >= SINCE else False
            if ok is None:
                left += 1
                continue
            known.add(s["code"])
            if ok:
                it[s["code"]] = {"name": s["name"], "market": s["market"], "listed": d}
                new.append(s["code"])
    out = {"made_at": now.strftime("%Y-%m-%d %H:%M"), "source": "네이버 종목 목록·일봉(비공식)", "since": SINCE,
           "items": dict(sorted(it.items(), key=lambda x: (x[1]["listed"], x[0]), reverse=True)), "waiting": dict(sorted(wait.items())), "known": sorted(known)}
    if any(out[k] != L.get(k) for k in ("items", "waiting", "known")):   # 바뀐 것이 있을 때만 써서 배포마다 커밋이 생기지 않게
        PATH.write_text("{\n" + ",\n".join(f"{json.dumps(k)}: {json.dumps(v, ensure_ascii=False)}" if k != "items" else
                        '"items": {\n' + ",\n".join(f" {json.dumps(c)}: {json.dumps(x, ensure_ascii=False)}" for c, x in v.items()) + "\n}" for k, v in out.items()) + "\n}\n", encoding="utf-8")
    return {"new": [f"{it[c]['name']}({c}) {it[c]['listed']}" for c in new], "items": len(it), "known": len(known), "left": left, "sec": round(time.time() - t0)}


def main():
    ap = argparse.ArgumentParser(description="신규 상장 종목 찾기")
    ap.add_argument("cmd", choices=["update", "list"])
    ap.add_argument("--budget", type=int, default=60)
    a = ap.parse_args()
    print(json.dumps(update(a.budget) if a.cmd == "update" else items(), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
