#!/usr/bin/env python3
"""장중 투자자 수급 흐름 (2026-12-02 사용자 요청, 표시만 — 매매 규칙 아님, Claude 토큰 0).

코스피·코스닥의 개인·외국인·기관 누적 순매수(억 원)와 지수를 1분 간격으로 받는다.
출처: 다음 금융(비공식) — 오늘 하루치만 준다. 그래서 장이 끝난 뒤 `save`로 날짜별 파일을 쌓는다.

코스피200 선물(2026-12-03)은 하루치 흐름을 주는 곳이 없고 네이버가 "지금 누적 값"만 준다(장중 1분마다 바뀜).
그래서 받을 때마다 한 점씩 적어 선을 만든다: 장중 알림 작업(20분마다)이 알림 기록(state["futflow"])에 쌓고,
웹 배포는 그 기록(alert-state 브랜치)을 읽어 싣고, 화면이 열려 있으면 1분마다 점을 더 잇는다.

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
    raw = http_get(API + path, timeout=12, retries=1, headers={"Referer": f"https://finance.daum.net/domestic/investors/{market}"})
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


def _num(s):
    try:
        return float(str(s).replace(",", "").replace("+", ""))
    except (TypeError, ValueError):
        return None


def fut_raw():
    """네이버가 주는 코스피200 선물 투자자 값 그대로 (쉬는 날·장 전에는 마지막 거래일 값, bizdate가 그 날짜)."""
    ua = {"Referer": "https://m.stock.naver.com/"}
    return json.loads(http_get("https://m.stock.naver.com/api/index/FUT/integration", timeout=15, headers=ua)).get("dealTrendInfo") or {}


def fut_now():
    """코스피200 선물의 지금 값 한 점: 개인·외국인·기관 누적 순매수(억 원) + 선물 가격. 출처: 네이버(비공식). 장 전·쉬는 날은 None."""
    now = datetime.now(KST)
    hm = now.strftime("%H:%M")
    ua = {"Referer": "https://m.stock.naver.com/"}
    d = fut_raw()
    if d.get("bizdate") != now.strftime("%Y%m%d") or hm < "08:45":
        return None
    px = {}
    try:
        px = (json.loads(http_get("https://polling.finance.naver.com/api/realtime/domestic/index/FUT", timeout=15, headers=ua)).get("datas") or [{}])[0]
    except Exception:
        pass
    return {"date": now.strftime("%Y-%m-%d"), "t": min(hm, "15:45"), "f": _num(d.get("foreignValue")), "i": _num(d.get("institutionalValue")),
            "p": _num(d.get("personalValue")), "x": _num(px.get("closePrice")), "chg": _num(px.get("fluctuationsRatio"))}


def _alert_state_fut():
    """장중 알림 작업이 쌓아 둔 선물 점들(alert-state 브랜치의 state.json). 못 읽으면 None."""
    import subprocess
    try:
        subprocess.run(["git", "fetch", "-q", "--depth", "1", "origin", "alert-state"], cwd=ROOT, timeout=40, check=True, capture_output=True)
        raw = subprocess.run(["git", "show", "FETCH_HEAD:state.json"], cwd=ROOT, timeout=20, check=True, capture_output=True).stdout
        return json.loads(raw).get("futflow")
    except Exception:
        return None


def fut_series(state=None):
    """선물 선: 쌓아 둔 점들에 지금 값 한 점을 더한다(같은 분은 덮어씀). state를 주면 거기에 쌓고(장중 알림), 안 주면 알림 기록을 읽기만 한다(웹 배포)."""
    base = state.get("futflow") if state is not None else _alert_state_fut()
    try:
        pt = fut_now()
    except Exception:
        pt = None
    today = datetime.now(KST).strftime("%Y-%m-%d")
    s = base if base and base.get("date") == today and base.get("t") else {"date": today, "t": [], "f": [], "i": [], "p": [], "x": []}
    if pt and not (s["t"] and s["t"][-1] > pt["t"]):
        if s["t"] and s["t"][-1] == pt["t"]:   # 같은 분에 또 받았으면 그 점을 새 값으로
            for k in "tfipx":
                s[k].pop()
        for k in "tfipx":
            s[k].append(pt[k])
        s["chg"] = pt.get("chg")
    if state is not None:
        state["futflow"] = s
    return s if s["t"] else None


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
    try:   # 코스피200 선물: 알림 작업이 쌓은 점 + 지금 한 점 (네이버 비공식)
        fut = fut_series()
        if fut and (res["date"] in (None, fut["date"])):
            res["markets"]["FUT"] = fut
            res["date"] = fut["date"]
    except Exception as e:
        res.setdefault("errors", []).append(f"FUT: {type(e).__name__}")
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


def board(prev=None):
    """화면에 싣는 것: 오늘 흐름 + 쌓아 둔 날짜 목록.
    시장마다 따로 채운다 (2026-12-03): 다음 금융이 한 회차만 응답이 늦어도(깃허브 15:27 회차 108초 시간 초과) 그 회차 화면에서
    코스피·코스닥이 통째로 빠져 '장중 수급 자료가 없습니다'가 떴음 → 못 받은 시장은 지난 배포 값(prev)이나 쌓아 둔 마지막 날 파일 중
    더 새것으로 채운다(그 시장의 date가 남아 화면이 '12/02 기준'처럼 적음). 받은 값이 같은 날 지난 값보다 짧아도 지난 값을 쓴다."""
    res = fetch()
    ds = days()
    cands = [((prev or {}).get("markets") or {})]
    if ds:
        try:
            cands.append(json.loads((OUT / (ds[0] + ".json")).read_text(encoding="utf-8")).get("markets") or {})
        except Exception:
            pass
    key = lambda d: (d.get("date") or "", len(d.get("t") or []))
    for m in MARKETS:
        best = res["markets"].get(m)
        for c in cands:
            d = c.get(m)
            if d and d.get("t") and (best is None or key(d) > key(best)):
                best = d
        if best:
            res["markets"][m] = best
    dd = [d.get("date") for d in res["markets"].values() if d.get("date")]
    if dd:
        res["date"] = max(dd)
    res["days"] = ds
    return res

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "save":
        print(json.dumps(save(), ensure_ascii=False))
    else:
        print(json.dumps(fetch(), ensure_ascii=False))
