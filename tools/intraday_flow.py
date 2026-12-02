#!/usr/bin/env python3
"""장중 투자자 수급 흐름 (2026-12-02 사용자 요청, 표시만 — 매매 규칙 아님, Claude 토큰 0).

코스피·코스닥의 개인·외국인·기관 누적 순매수(억 원)와 지수를 1분 간격으로 받는다.
출처: 다음 금융(비공식) — 오늘 하루치만 준다. 그래서 장이 끝난 뒤 `save`로 날짜별 파일을 쌓는다.

사용법:
    python3 tools/intraday_flow.py            # 오늘 흐름을 JSON으로 출력
    python3 tools/intraday_flow.py save       # data/flow_intraday/날짜.json 으로 저장(장 마감 뒤 회차)
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import http_get  # noqa: E402

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "flow_intraday"
API = "https://finance.daum.net/api/"
MARKETS = ("KOSPI", "KOSDAQ")
SOURCE = "다음 금융(비공식) · 거래소 잠정치 · 1분 간격"


def _get(path, market):
    raw = http_get(API + path, timeout=15, headers={"Referer": f"https://finance.daum.net/domestic/investors/{market}"})
    return json.loads(raw).get("data") or []


def _eok(v):
    return None if v is None else round(v / 1e8)


def market(m):
    """한 시장의 오늘 흐름: 시각 t · 외국인 f · 기관 i · 개인 p (누적 순매수, 억 원) · 지수 x."""
    inv = sorted(_get(f"investor/{m}/times?page=1&perPage=600&pagination=true", m), key=lambda r: r["date"])
    idx = {r["date"][11:16]: r.get("tradePrice") for r in _get(f"market_index/times?page=1&perPage=600&market={m}&pagination=true", m)}
    out = {"date": inv[0]["date"][:10] if inv else None, "t": [], "f": [], "i": [], "p": [], "x": []}
    last = None
    for r in inv:
        hm = r["date"][11:16]
        last = idx.get(hm, last)
        out["t"].append(hm)
        out["f"].append(_eok(r.get("foreignStraightPurchasePrice")))
        out["i"].append(_eok(r.get("institutionStraightPurchasePrice")))
        out["p"].append(_eok(r.get("individualStraightPurchasePrice")))
        out["x"].append(last)
    return out


def fetch():
    res = {"at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "source": SOURCE, "markets": {}}
    for m in MARKETS:
        try:
            d = market(m)
            if d["t"]:
                res["markets"][m] = d
        except Exception as e:  # 한쪽이 막혀도 다른 쪽은 싣는다
            res.setdefault("errors", []).append(f"{m}: {type(e).__name__}")
    ds = [d["date"] for d in res["markets"].values()]
    res["date"] = max(ds) if ds else None
    return res


def save(res=None):
    """오늘 흐름을 날짜별 파일로 남긴다. 점이 더 많은 쪽(더 늦게 받은 것)만 덮어쓴다."""
    res = res or fetch()
    if not res.get("date"):
        return {"saved": None, "why": "받은 자료 없음"}
    f = OUT / (res["date"] + ".json")
    n = sum(len(d["t"]) for d in res["markets"].values())
    try:
        old = json.loads(f.read_text(encoding="utf-8"))
        if sum(len(d["t"]) for d in old["markets"].values()) >= n:
            return {"saved": None, "why": "이미 같은 날 자료가 있음", "file": str(f)}
    except Exception:
        pass
    OUT.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(res, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return {"saved": str(f), "points": n}


def days(n=30):
    """쌓아 둔 날짜 목록(최근 것 먼저)."""
    return sorted((p.stem for p in OUT.glob("*.json")), reverse=True)[:n]


def board():
    """화면에 싣는 것: 오늘 흐름(못 받았거나 쉬는 날이면 마지막으로 쌓아 둔 날) + 쌓아 둔 날짜 목록."""
    res = fetch()
    ds = days()
    if not res.get("markets") and ds:
        res = json.loads((OUT / (ds[0] + ".json")).read_text(encoding="utf-8"))
    res["days"] = ds
    return res


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "save":
        print(json.dumps(save(), ensure_ascii=False))
    else:
        print(json.dumps(fetch(), ensure_ascii=False))
