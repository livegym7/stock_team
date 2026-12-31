"""다가오는 일정 모으기 (Claude 없이). 하루 한 번 받아 data/calendar/events.json 에 쌓는다.

출처
  - 경제지표: ForexFactory 주간 캘린더(공개 JSON, 이번 주) — 미국·중국·한국·일본·유로 '중요(High)' 지표, 한국시간으로 변환
  - 국내 실적·IR: DART 공시 '기업설명회(IR)개최' (최근 30일 공시 → 문서에서 개최 일시 읽음), 시총 2천억↑·기업 메뉴 종목만
  - 미국 실적: Nasdaq 실적 캘린더(공개 API) — 빅테크·반도체 + 관심종목(US)
  - 미국 GDP·PCE: 미국 경제분석국 공식 일정 파일 · 국내 만기: 거래소 규칙으로 계산 (2026-12-31)
  - 직접 확인한 일정: config/calendar.toml (FOMC·금통위·CPI·고용·휴장·주요 실적, 출처 기재) — 나스닥이 12/21부터 응답하지 않아 미국 실적은 여기에 확정된 것만 넣는다
사용법:
    python3 tools/calendar_fetch.py            # 오늘 이미 받았으면 건너뜀
    python3 tools/calendar_fetch.py --force
"""
import argparse
import io
import json
import os
import re
import time
import zipfile
from datetime import datetime, timedelta, timezone

from common import DATA, http_get, load_toml
from naver_quote import KST

OUT = DATA / "calendar"
EV = OUT / "events.json"
IR_CACHE = OUT / "ir_cache.json"
US_MAJOR = ["NVDA", "MSFT", "AAPL", "AMZN", "GOOGL", "META", "AVGO", "TSM", "MU", "AMD", "ORCL", "TSLA", "ASML", "QCOM", "INTC", "SNOW", "PLTR", "CRM", "ADBE", "MRVL"]
FF_COUNTRY = {"USD": "미국", "CNY": "중국", "KRW": "한국", "JPY": "일본", "EUR": "유로존"}
KO = [  # 자주 나오는 경제지표 이름 한글로 (앞에서부터 먼저 맞는 것)
    (r"Core CPI", "근원 CPI(소비자물가)"), (r"\bCPI\b", "CPI(소비자물가)"), (r"Core PPI", "근원 PPI(생산자물가)"), (r"\bPPI\b", "PPI(생산자물가)"),
    (r"Core PCE", "근원 PCE 물가"), (r"Non-Farm Employment Change", "비농업 고용"), (r"ADP Non-Farm", "ADP 민간 고용"),
    (r"Unemployment Claims", "신규 실업수당 청구"), (r"Unemployment Rate", "실업률"), (r"Average Hourly Earnings", "시간당 임금"),
    (r"JOLTS", "구인 건수(JOLTS)"), (r"Federal Funds Rate", "기준금리 결정"), (r"FOMC Statement", "FOMC 성명"),
    (r"FOMC Meeting Minutes", "FOMC 의사록"), (r"FOMC Press Conference", "FOMC 기자회견"), (r"Fed Chair .* Speaks", "연준 의장 발언"),
    (r"ISM Manufacturing PMI", "ISM 제조업 지수"), (r"ISM Services PMI", "ISM 서비스업 지수"), (r"Retail Sales", "소매판매"),
    (r"Advance GDP|Prelim GDP|Final GDP|\bGDP\b", "GDP(성장률)"), (r"UoM Consumer Sentiment", "미시간대 소비심리"),
    (r"CB Consumer Confidence", "소비자신뢰지수"), (r"Trade Balance", "무역수지"), (r"Congressional Elections", "중간선거"),
    (r"BOJ Policy Rate", "일본은행 금리 결정"), (r"BOJ Gov .* Speaks", "일본은행 총재 발언"), (r"Main Refinancing Rate", "ECB 금리 결정"),
    (r"Caixin Manufacturing PMI", "차이신 제조업 PMI"), (r"Manufacturing PMI", "제조업 PMI"), (r"Industrial Production", "산업생산"),
]


def ko_title(t):
    for pat, ko in KO:
        if re.search(pat, t):
            pre = "(속보치) " if "Prelim" in t or "Advance" in t else ""
            mm = " 월간" if "m/m" in t else " 연간" if "y/y" in t else ""
            return f"{pre}{ko}{mm}"
    return t


UA = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}


def get_json(url, params=None, limit=15):
    """응답을 최대 limit초만 기다린다 (2026-12-21: api.nasdaq.com이 응답을 조금씩 흘리며 멈춰 urllib 시간 제한이 안 걸렸고,
    웹 배포의 데이터 만들기가 25분 제한에 잘려 12/20 오후부터 배포가 모두 취소됐음). 받는 일은 뒤 스레드가 하고, 늦으면 버린다."""
    import threading
    box = {}

    def run():
        try:
            box["v"] = json.loads(http_get(url, params, timeout=10, headers=UA, retries=0))
        except Exception as e:  # noqa: BLE001
            box["e"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(limit)
    if "v" in box:
        return box["v"]
    raise box.get("e") or TimeoutError(f"{limit}초 안에 응답 없음")


def macro(now):
    out = []
    try:
        d = get_json("https://nfs.faireconomy.media/ff_calendar_thisweek.json")
    except Exception as e:
        return out, f"경제지표 실패: {type(e).__name__}"
    for x in d:
        if x.get("impact") != "High" or x.get("country") not in FF_COUNTRY:
            continue
        t = datetime.fromisoformat(x["date"]).astimezone(KST)
        kind = "policy" if re.search(r"Rate|FOMC|Monetary|Fed Chair|Powell|BOJ|ECB|Press Conference", x["title"], re.I) else "macro"
        out.append({"date": t.strftime("%Y-%m-%d"), "time": t.strftime("%H:%M"), "kind": kind,
                    "name": f"{FF_COUNTRY[x['country']]} {ko_title(x['title'])}", "name_en": x["title"],
                    "detail": " · ".join(f"{k} {x[k]}" for k in ("forecast", "previous") if x.get(k)).replace("forecast", "예상").replace("previous", "이전"),
                    "source": "ForexFactory 경제 캘린더", "id": f"ff:{x['country']}:{x['title']}:{t:%Y%m%d}"})
    return out, None


def us_earnings(now, days=21):
    want = set(US_MAJOR)
    try:
        from common import watchlist
        want |= {w.get("code") or w.get("symbol") for w in watchlist() if w.get("market") == "US"}
    except Exception:
        pass
    want.discard(None)
    out, err, fails = [], None, 0
    for i in range(days):
        d = now.date() + timedelta(days=i)
        if d.weekday() >= 5:
            continue
        if fails >= 2:      # 두 번 연속 실패하면 그날은 그만 (서버가 막힌 날 15일 치를 다 기다리지 않게)
            err = "미국 실적: 연속 실패로 중단"; break
        try:
            rows = (get_json("https://api.nasdaq.com/api/calendar/earnings", {"date": d.isoformat()}).get("data") or {}).get("rows") or []
            fails = 0
        except Exception as e:
            fails += 1
            err = f"미국 실적 일부 실패: {type(e).__name__}"; continue
        for r in rows:
            if r.get("symbol") in want:
                tm = {"time-pre-market": "장전", "time-after-hours": "장마감 후"}.get(r.get("time"), "")
                kst = d + timedelta(days=1) if tm == "장마감 후" else d
                out.append({"date": kst.isoformat(), "time": "", "kind": "earnings_us",
                            "name": f"{r['symbol']} 실적 ({r.get('name', '')[:30]})",
                            "detail": f"미국 {d.isoformat()} {tm} 발표 → 한국시간 {'다음 날 아침' if tm == '장마감 후' else '당일 밤'} · 분기 {r.get('fiscalQuarterEnding', '')} · EPS 예상 {r.get('epsForecast', '-')}",
                            "source": "Nasdaq 실적 캘린더", "symbol": r["symbol"], "id": f"us:{r['symbol']}:{d.isoformat()}"})
        time.sleep(0.3)
    return out, err


def kr_ir(now, days=30):
    key = os.environ.get("DART_API_KEY")
    if not key:
        return [], "DART_API_KEY 없음 → 국내 IR 건너뜀"
    import dart
    from universe import load
    uni = {s["code"]: s for s in load()["stocks"]}
    comp = json.loads((DATA / "companies.json").read_text(encoding="utf-8"))
    cache = json.loads(IR_CACHE.read_text(encoding="utf-8")) if IR_CACHE.exists() else {}
    hits, page = [], 1
    bgn = (now - timedelta(days=days)).strftime("%Y%m%d")
    while True:
        # 기업설명회 안내는 '시장조치/안내'(I003)에만 있다. 거래소공시 전체(I)를 받으면 한 달 71쪽이라 120초를 넘겨 12/21부터 매일 실패했음 → 5쪽 (2026-12-31)
        r = dart.api_json("list.json", bgn_de=bgn, end_de=now.strftime("%Y%m%d"), pblntf_detail_ty="I003", page_count=100, page_no=page)
        if r.get("status") not in ("000", "013"):
            raise RuntimeError(f"DART {r.get('status')}")
        for x in r.get("list", []):
            code = x.get("stock_code") or ""
            if "기업설명회" in x["report_nm"] and code and ((uni.get(code) or {}).get("market_cap_eok", 0) >= 2000 or code in comp):
                hits.append(x)
        if page >= int(r.get("total_page", 1)):
            break
        page += 1
        time.sleep(0.2)
    out = []
    for x in hits:
        no = x["rcept_no"]
        if no not in cache:
            try:
                raw = http_get("https://opendart.fss.or.kr/api/document.xml", {"crtfc_key": key, "rcept_no": no}, timeout=30)
                z = zipfile.ZipFile(io.BytesIO(raw))
                t = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", z.read(z.namelist()[0]).decode("utf-8", "replace")))
                m = re.search(r"일시\s*(20\d\d)[-.년\s]+(\d{1,2})[-.월\s]+(\d{1,2})[일\s]*(\d{1,2}:\d{2})?", t)
                what = re.search(r"주요\s*설명회\s*내용\(?요약\)?\s*(.{0,120}?)\s*\d\.\s", t)
                cache[no] = {"date": f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else None,
                             "time": (m.group(4) or "") if m else "", "what": what.group(1).strip() if what else ""}
            except Exception:
                continue   # 못 읽은 공시는 적어 두지 않고 다음에 다시
            IR_CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")   # 도중에 시간이 넘어도 읽은 만큼 남김
            time.sleep(0.2)
        c = cache[no]
        if c.get("date"):
            out.append({"date": c["date"], "time": c.get("time", ""), "kind": "earnings_kr",
                        "name": f"{x['corp_name']} 기업설명회(IR)", "detail": (c.get("what") or "")[:120],
                        "source": "DART 공시", "code": x["stock_code"],
                        "url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={no}", "id": f"ir:{x['stock_code']}:{c['date']}"})
    IR_CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    return out, None


def bea(now, days=120):
    """미국 GDP·PCE 발표일 (미국 경제분석국 공식 일정 파일, 2026-12-31)."""
    d = get_json("https://apps.bea.gov/API/signup/release_dates.json")
    out = []
    for key, name, rx in (("Gross Domestic Product", "미국 GDP(성장률) 발표", "GDP"), ("Personal Income and Outlays", "미국 PCE 물가 · 개인소득 발표", "PCE")):
        for x in (d.get(key) or {}).get("release_dates") or []:
            t = datetime.fromisoformat(x).astimezone(KST)
            if now <= t <= now + timedelta(days=days):
                out.append({"date": t.strftime("%Y-%m-%d"), "time": t.strftime("%H:%M"), "kind": "macro", "name": name, "match": rx,
                            "source": "미국 경제분석국(BEA) 공식 일정", "id": f"bea:{rx}:{t:%Y%m%d}"})
    return out, None


def expiry(now, months=6):
    """국내 옵션 만기(매월 둘째 목요일) · 3·6·9·12월은 선물·옵션 동시 만기 (거래소 규칙으로 계산, 2026-12-31)."""
    out, y, m = [], now.year, now.month
    for _ in range(months):
        d = datetime(y, m, 1)
        d += timedelta(days=(3 - d.weekday()) % 7 + 7)
        both = m % 3 == 0
        out.append({"date": d.strftime("%Y-%m-%d"), "kind": "market", "name": f"국내 {'선물·옵션 동시' if both else '옵션'} 만기일 ({m}월 둘째 목요일)",
                    "why": "분기 동시 만기 — 프로그램 매매로 변동성이 커질 수 있음" if both else "장 막판 수급 변동 가능",
                    "source": "거래소 규칙(매월 둘째 목요일, 그날이 휴장이면 앞당겨짐)", "id": f"exp:{y}{m:02d}"})
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out, None


def manual():
    out = []
    for e in (load_toml("calendar.toml") or {}).get("events", []):
        out.append({**e, "id": "m:" + e["date"] + ":" + e["name"]})
    return out


def merge_same(events):
    """직접 넣은 일정·공식 일정(match가 있는 것)과 같은 날 같은 지표를 ForexFactory가 예상치와 함께 주면 그쪽만 남긴다."""
    ff = [e for e in events if e["id"].startswith("ff:")]
    return [e for e in events if not (e.get("match") and any(x["date"] == e["date"] and re.search(e["match"], x.get("name_en", "")) for x in ff))]


def build(force=False):
    now = datetime.now(KST)
    OUT.mkdir(parents=True, exist_ok=True)
    old = json.loads(EV.read_text(encoding="utf-8")) if EV.exists() else {"events": []}
    if not force and old.get("fetched_at", "")[:10] == now.strftime("%Y-%m-%d"):
        return old
    errs = []
    keep_from = (now - timedelta(days=40)).strftime("%Y-%m-%d")
    # 지난 경제지표·실적도 한 달은 남긴다 (달력에서 지난 날짜도 보도록). 이번에 다시 받은 것이 우선
    ev = {e["id"]: e for e in old.get("events", []) if e.get("date", "") >= keep_from and not e["id"].startswith(("m:", "exp:"))}
    ok = dict(old.get("ok") or {})   # 출처마다 마지막으로 제대로 받은 날 (selfcheck가 며칠째 멈췄는지 봄)
    import threading
    for fn, limit in ((macro, 30), (expiry, 5), (bea, 20), (us_earnings, 90), (kr_ir, 120)):   # 칸마다 전체 시간 상한 (2026-12-21 — 한 곳이 멈춰 웹 배포 전체가 25분 제한에 잘렸음)
        box = {}

        def run(fn=fn, box=box):
            try:
                box["r"] = fn(now)
            except Exception as e:  # noqa: BLE001
                box["r"] = ([], f"{fn.__name__} 실패: {type(e).__name__}")
        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(limit)
        rows, err = box.get("r") or ([], f"{fn.__name__}: {limit}초 넘어 건너뜀(지난 값 유지)")
        if err:
            errs.append(err)
        else:
            ok[fn.__name__] = now.strftime("%Y-%m-%d")
        for r in rows:
            ev[r["id"]] = r
    for r in manual():
        ev[r["id"]] = r
    data = {"fetched_at": now.strftime("%Y-%m-%d %H:%M"), "errors": errs, "ok": ok,
            "events": sorted(merge_same(list(ev.values())), key=lambda e: (e["date"], e.get("time", "")))}
    EV.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return data


def main():
    p = argparse.ArgumentParser(description="다가오는 일정 모으기")
    p.add_argument("--force", action="store_true")
    a = p.parse_args()
    d = build(a.force)
    from collections import Counter
    print(json.dumps({"fetched_at": d["fetched_at"], "errors": d["errors"], "n": len(d["events"]),
                      "by_kind": Counter(e["kind"] for e in d["events"])}, ensure_ascii=False))


if __name__ == "__main__":
    main()
