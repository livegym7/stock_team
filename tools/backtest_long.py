#!/usr/bin/env python3
"""긴 기간 백테스트 (비교 자료, 2026-11-23 사용자 요청): 지금 규칙을 5년(기본) 치 일봉에 대입한다.
backtest.py(3년, 지금 시총 2천억↑ 종목만)의 두 가지 약점을 줄인다.
  ① 사라진 종목: DART 회사 코드표에 남아 있는 상장폐지 종목도 넣는다(일봉은 네이버가 상장폐지 종목도 준다).
     상장폐지 종목에서 들고 있던 거래는 마지막 거래일 종가로 끝낸 것으로 친다(정리매매 급락 포함).
  ② 시총: '그날 시총 = 그날 주가 × 주식 수'로 2천억 관문을 판단한다. 주식 수는 지금 상장 종목은 지금 시총 ÷ 지금 주가(증자한 종목은 과거 시총이
     실제보다 크게 나옴), 상장폐지 종목은 DART 사업보고서의 발행 주식 수(마지막 2~3년 안에서 찾음). 못 찾으면 시총 관문을 통과로 두고 거래대금 관문만 쓴다.
  RS 백분위와 '같은 업종 동반 상승'도 그날 시총 2천억↑인 종목끼리만 견준다. 상장폐지 종목은 업종 분류가 없어 동반 상승이 '확인 불가'다
  (→ 돌파 신호가 빠진다. 조건 없이 본 숫자를 loose에 따로 둔다).
남는 한계: 업종 분류는 지금 기준 · 일봉만 사용 · 신호일 종가 진입 · 동시 보유 한도(CR 6%) 없음 · 슬리피지 없음. 수수료·세금은 왕복 0.23% 반영.
**비교 자료일 뿐, 매매 규칙(2027-01-31 또는 실제 신호 30건까지 고정)을 바꾸지 않는다.**

  python3 tools/backtest_long.py [--years 5] [--limit 300] [--no-delisted]     # 신호를 모두 샀다고 본 성적 → data/backtest/long.json
  python3 tools/backtest_long.py --portfolio                                   # 계좌 하나를 실제처럼(동시 위험 6%) → data/backtest/long_portfolio.json
  python3 tools/backtest_long.py --zone                                        # 기준가 돌파 vs 매물대 돌파 → data/backtest/long_zone.json
  python3 tools/backtest_long.py --fund --years 10                             # 그때 발표돼 있던 실적으로 펀더 점수별 비교 → data/backtest/long_fund_10y.json (DART 받기 1~2시간)
"""
import argparse, bisect, json, os, re, sys, time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backtest as B  # noqa: E402
import screener as S  # noqa: E402
from common import CACHE, DATA, http_get  # noqa: E402
from naver_quote import KST  # noqa: E402
from universe import load as load_universe  # noqa: E402

DIR = CACHE / "daily_long5"
NAMES = CACHE / "dart_corp_names.json"      # {종목코드: {corp, name, mod}} — DART corpCode.xml (상장폐지 종목 포함)
SHARES = CACHE / "delisted_shares.json"
SKIP = re.compile(r"스팩|기업인수목적|리츠|인프라|투자회사|유동화|선박투자|사모투자|제\d+호")


def _sfx(years):
    return "" if years == 5 else f"_{years:g}y"      # 5년이 기본 파일, 다른 기간은 long_10y.json처럼 따로


def fetch(code, years):
    path = (DIR if years == 5 else CACHE / f"daily_long{years:g}") / f"{code}.json"     # 기간별로 캐시 폴더를 따로 (5년 캐시를 덮어쓰지 않게)
    today = datetime.now(KST).strftime("%Y%m%d")
    if path.exists():
        d = json.loads(path.read_text())
        if d.get("years") == years and d.get("day", "") >= (datetime.now(KST) - timedelta(days=3)).strftime("%Y%m%d"):
            return d["rows"]
    start = (datetime.now(KST) - timedelta(days=int(365 * (years + 1.25)))).strftime("%Y%m%d")   # 앞 1년여는 이동평균·RS 준비 구간
    raw = None
    for _ in range(3):
        try:
            raw = http_get(S.SISE, {"symbol": code, "requestType": 1, "timeframe": "day", "startTime": start, "endTime": today}).decode("utf-8", "replace")
            break
        except Exception:
            time.sleep(2)
    rows = []
    for line in re.findall(r"\[\"(\d{8})\",\s*([^\]]+)\]", raw or ""):
        try:
            o, h, l, c, v = [float(x) for x in line[1].split(",")[:5]]
        except ValueError:
            continue
        if o and h and l and c:
            rows.append({"date": line[0], "open": o, "high": h, "low": l, "close": c, "volume": v})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"day": today, "years": years, "rows": rows}))
    return rows


def delisted_shares(codes_rows, names):
    """상장폐지 종목의 발행 주식 수 (DART 사업보고서 '주식의 총수', 보통주). 마지막 거래 연도부터 3년 안에서 찾는다."""
    cache = json.loads(SHARES.read_text()) if SHARES.exists() else {}
    if not os.environ.get("DART_API_KEY"):
        return cache
    import dart
    todo = [(c, r) for c, r in codes_rows if c not in cache]
    for n, (code, rows) in enumerate(todo):
        y, got = int(rows[-1]["date"][:4]), None
        for year in (y - 1, y - 2, y):
            try:
                L = dart.api_json("stockTotqySttus.json", corp_code=names[code]["corp"], bsns_year=str(year), reprt_code="11011").get("list", [])
            except SystemExit:
                L = []
            for x in L:
                if "보통" in (x.get("se") or ""):
                    try:
                        got = float(str(x.get("istc_totqy") or x.get("distb_stock_co")).replace(",", ""))
                    except ValueError:
                        got = None
            time.sleep(0.12)
            if got:
                break
        cache[code] = got
        if n % 50 == 49:
            SHARES.write_text(json.dumps(cache))
    SHARES.write_text(json.dumps(cache))
    return cache


def corp_names():
    """상장폐지 포함 종목 이름표 — 받는 일은 dart.corp_names 한 곳(2026-12-22: 이 파일이 없는 컨테이너에서는 상장폐지 종목이
    조용히 빠져 '살아남은 종목만'으로 계산됐음 → 없으면 DART에서 만든다)."""
    import dart
    return dart.corp_names()


def _load(years, limit=None, with_delisted=True, workers=6):
    """종목 목록(지금 상장 + 상장폐지) → 일봉 받기 → 주식 수. run()·run_leader()가 같이 쓴다."""
    listed = [s for s in load_universe()["stocks"] if not B.is_etf(s["name"]) and s.get("market") not in ("KONEX", "2")]
    have = {s["code"] for s in load_universe()["stocks"]}
    names = corp_names() if with_delisted else {}
    gone = [{"code": c, "name": v["name"], "industry": "", "market_cap_eok": 0, "delisted": True}
            for c, v in names.items() if c not in have and not SKIP.search(v["name"])] if with_delisted else []
    uni = listed + gone
    if limit:
        uni = sorted(listed, key=lambda s: -s["market_cap_eok"])[:limit] + gone[:limit // 3]

    def one(s):
        rows = fetch(s["code"], years)
        time.sleep(0.08)
        return s, rows
    with ThreadPoolExecutor(workers) as ex:
        data = [x for x in ex.map(one, uni) if len(x[1]) >= 300]
    last_day = max(rows[-1]["date"] for _, rows in data)
    cut = (datetime.strptime(last_day, "%Y%m%d") - timedelta(days=20)).strftime("%Y%m%d")
    data = [(s, rows) for s, rows in data if s.get("delisted") or rows[-1]["date"] >= cut]          # 지금 상장인데 거래가 끊긴 것은 뺌
    dl = [(s["code"], rows) for s, rows in data if s.get("delisted")]
    dsh = delisted_shares(dl, names) if dl else {}
    shares = {}
    for s, rows in data:
        shares[s["code"]] = (dsh.get(s["code"]) if s.get("delisted") else s["market_cap_eok"] * 1e8 / rows[-1]["close"]) or None
    return data, shares, names


def run(years=5, limit=None, with_delisted=True, workers=6, portfolio=False, loose_ia=False):
    t0 = time.time()
    R = B.rules()
    data, shares, names = _load(years, limit, with_delisted, workers)
    last_day = max(rows[-1]["date"] for _, rows in data)
    closes = {s["code"]: {r["date"]: r["close"] for r in rows} for s, rows in data}
    MIN = S.RULES["min_mcap_eok"]

    def cap_on(code, day):
        sh, c = shares.get(code), closes[code].get(day)
        return sh * c / 1e8 if sh and c else None

    # 날짜별 RS 백분위: 그날 시총 2천억↑(주식 수 모르면 포함)인 종목끼리
    raw = defaultdict(dict)
    for s, rows in data:
        c, sh = [r["close"] for r in rows], shares.get(s["code"])
        for i in range(250, len(rows)):
            if sh and sh * c[i] / 1e8 < MIN:
                continue
            raw[rows[i]["date"]][s["code"]] = 0.2 * (c[i] / c[i - 249] - 1) + 0.3 * (c[i] / c[i - 125] - 1) + 0.5 * (c[i] / c[i - 62] - 1)
    ranks = {}
    for d, m in raw.items():
        order = sorted(m.values())
        ranks[d] = {k: round(bisect.bisect_right(order, x) / len(order) * 99) for k, x in m.items()}
    rs_at = lambda d, code: ranks.get(d, {}).get(code)  # noqa: E731
    import sector_etf
    bench = sector_etf.daily("KOSPI", "코스피", int(250 * (years + 1.3)))["rows"]
    bc = [r["close"] for r in bench]
    bench_ok = {bench[i]["date"]: bc[i] > sum(bc[i - 19:i + 1]) / 20 for i in range(19, len(bench))}
    chg = {s["code"]: {rows[i]["date"]: rows[i]["close"] / rows[i - 1]["close"] - 1 for i in range(1, len(rows))} for s, rows in data}
    from sector_map import custom_map
    cmap = custom_map()
    ind_of = {s["code"]: (cmap.get(s["code"]) or "네이버:" + s["industry"]) for s, _ in data if not s.get("delisted")}
    by_ind = defaultdict(list)
    for code, g in ind_of.items():
        by_ind[g].append(code)

    wide_of, by_wide = {}, defaultdict(list)
    if loose_ia:
        import csv
        with open(Path(__file__).resolve().parent.parent / "config" / "sector_map.csv", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                if r["티커"] in ind_of and r.get("wi26"):
                    wide_of[r["티커"]] = r["wi26"]; by_wide[r["wi26"]].append(r["티커"])

    def ia_at(code, day):
        if code not in ind_of:
            return {"ia": "확인 불가", "ia_group": "상장폐지(업종 분류 없음)", "ia_peers": 0, "ia_up_share": None, "ia_median": None}
        xs = [chg[c][day] for c in by_ind[ind_of[code]] if c != code and day in chg[c] and (cap_on(c, day) or 0) >= MIN]
        label, share, med = S.industry_action(xs)
        out = {"ia": label, "ia_group": ind_of[code], "ia_peers": len(xs), "ia_up_share": share, "ia_median": med}
        if loose_ia:                   # 넓은 업종(sector_map.csv의 wi26 열, 예: 반도체 162종목)으로도 판정 — 세부 업종이 3~4종목뿐인 대형주 비교용
            w = wide_of.get(code)
            ws = [chg[c][day] for c in by_wide.get(w, []) if c != code and day in chg[c] and (cap_on(c, day) or 0) >= MIN]
            out["ia_wide"], out["ia_wide_n"] = S.industry_action(ws)[0], len(ws)
        return out

    if portfolio:                      # 계좌 시뮬레이션: 보유 여부와 상관없이 뜬 신호를 모두 모아 넘긴다
        # 그날의 주도 업종 순위 (2026-11-23 사용자 요청): 주도 섹터 레이더(sector_radar.score_on, 가격·거래대금만)를 5거래일마다 다시 계산.
        # 그날 시총 2천억↑ 종목끼리, 업종 분류는 지금 기준. 신호에는 '그날 이전 가장 가까운 계산일'의 순위를 붙인다(앞날 자료 안 씀).
        import sector_radar
        rd = {s["code"]: {"rows": rows, "idx": {r["date"]: i for i, r in enumerate(rows)}, "group": ind_of[s["code"]], "name": s["name"]}
              for s, rows in data if s["code"] in ind_of}
        bdays = [r["date"] for r in bench]
        snaps, snap_days = {}, []
        for d in bdays[::5]:
            sub = {c: v for c, v in rd.items() if d in v["idx"] and (cap_on(c, d) or 0) >= MIN}
            sc = sector_radar.score_on(sub, d)
            if sc:
                snaps[d] = {x["group"]: (x["rank"], x["score"], len(sc)) for x in sc}
                snap_days.append(d)

        def sector_at(code, day):
            k = bisect.bisect_right(snap_days, day) - 1
            g = (ind_of.get(code) or "").replace("네이버:", "")
            return snaps[snap_days[k]].get(g) if k >= 0 and g else None
        cand = []
        for s, rows in data:
            sh = shares.get(s["code"])
            cap_at = (lambda i, rows=rows, sh=sh: sh * rows[i]["close"] / 1e8) if sh else (lambda i: MIN)
            for t in B.scan(s, rows, rs_at, bench_ok, R, ia_at, require_ia=not loose_ia, cap_at=cap_at, all_signals=True):
                if s.get("delisted") and not t["exit"]:
                    t["exit"], t["how"] = rows[-1]["date"], "상장폐지까지 보유"
                sa = sector_at(t["code"], t["date"])
                cand.append({**{k: t.get(k) for k in ("code", "stock", "date", "kind", "rs", "r", "exit", "be", "how", "market_ok", "vol_ratio", "ia_group", "pp_ok", "cap_eok", "ia", "ia_wide", "ia_wide_n", "ia_peers", "gate_miss", "f_base", "f_55", "f_250", "f_pull", "nobase")},
                             "sec_rank": sa[0] if sa else None, "sec_score": sa[1] if sa else None, "sec_n": sa[2] if sa else None})
        first = (datetime.strptime(last_day, "%Y%m%d") - timedelta(days=int(365 * years))).strftime("%Y%m%d")
        days = sorted({r["date"] for r in bench if r["date"] >= first})
        return [t for t in cand if t["date"] >= first], days, {"all": len(data), "delisted": sum(1 for s, _ in data if s.get("delisted"))}
    trades, loose = [], []
    for s, rows in data:
        sh = shares.get(s["code"])
        cap_at = (lambda i, rows=rows, sh=sh: sh * rows[i]["close"] / 1e8) if sh else (lambda i: MIN)      # 주식 수 모르면 시총 관문 통과로 둠
        for req, out in ((True, trades), (False, loose)):
            ts = B.scan(s, rows, rs_at, bench_ok, R, ia_at, require_ia=req, cap_at=cap_at)
            for t in ts:
                t["delisted"] = bool(s.get("delisted"))
                if s.get("delisted") and not t["exit"]:                 # 상장폐지까지 들고 있던 거래 = 마지막 거래일 종가로 끝
                    t["exit"], t["how"] = rows[-1]["date"], "상장폐지까지 보유"
            out += ts
    first = (datetime.strptime(last_day, "%Y%m%d") - timedelta(days=int(365 * years))).strftime("%Y%m%d")
    trades = sorted([t for t in trades if t["date"] >= first], key=lambda t: t["date"])
    loose = [t for t in loose if t["date"] >= first]
    closed = [t for t in trades if t["exit"]]
    lc = [t for t in loose if t["exit"]]
    by = lambda ts, key: {str(k): B.stats([t for t in ts if key(t) == k]) for k in sorted({key(t) for t in ts}, key=str)}  # noqa: E731
    eq, curve = 0, []
    for t in sorted(closed, key=lambda t: t["exit"]):
        eq += t["r"]
        curve.append([t["exit"], round(eq, 2)])
    n_del = sum(1 for s, _ in data if s.get("delisted"))
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "seconds": round(time.time() - t0), "years": years,
           "period": [trades[0]["date"], trades[-1]["date"]] if trades else None,
           "universe": {"all": len(data), "listed": len(data) - n_del, "delisted": n_del,
                        "delisted_shares_known": sum(1 for s, _ in data if s.get("delisted") and shares.get(s["code"]))},
           "rules": {**R, "gate": f"돌파 관문 {S.RULES['gate_allow_miss']}개 미달 허용 · 포켓피봇 7/7 · 돌파는 업종 동반 상승 필수"},
           "source": "네이버 일봉(수정주가, 비공식) · 상장폐지 종목 목록·주식 수 DART · 계산 Claude",
           "limits": ["그날 시총 = 그날 주가 × 주식 수(지금 상장 종목은 지금 주식 수로 어림 → 증자한 종목은 과거 시총이 크게 나옴)",
                      "상장폐지 종목은 업종 분류가 없어 '동반 상승' 확인 불가 → 돌파 신호가 빠짐(loose 참고)", "업종 분류는 지금 기준",
                      "일봉만 사용 · 신호일 종가 진입 · 동시 보유 한도 없음 · 슬리피지 없음", "수수료·세금 왕복 0.23% 반영"],
           "all": B.stats(closed), "open_trades": len(trades) - len(closed),
           "by_year": by(closed, lambda t: t["date"][:4]), "by_kind": by(closed, lambda t: t["kind"]),
           "by_market": {("지수 20일선 위" if k == "True" else "지수 20일선 아래"): v for k, v in by(closed, lambda t: bool(t["market_ok"])).items()},
           "by_delisted": {("상장폐지 종목" if k == "True" else "지금 상장 종목"): v for k, v in by(closed, lambda t: t["delisted"]).items()},
           "by_exit": dict(Counter(t["how"] for t in closed)),
           "loose": {"all": B.stats(lc), "by_kind": by(lc, lambda t: t["kind"]), "by_year": by(lc, lambda t: t["date"][:4]),
                     "by_kind_ia": by(lc, lambda t: t["kind"] + " · " + t["ia"]),
                     "by_delisted": {("상장폐지 종목" if k == "True" else "지금 상장 종목"): v for k, v in by(lc, lambda t: t["delisted"]).items()}},
           "curve": curve[::max(1, len(curve) // 300)] + curve[-1:],
           "worst": sorted(closed, key=lambda t: t["r"])[:10], "best": sorted(closed, key=lambda t: -t["r"])[:8]}
    (DATA / "backtest").mkdir(parents=True, exist_ok=True)
    (DATA / "backtest" / f"long{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {k: out[k] for k in ("made_at", "seconds", "period", "universe", "all", "by_year", "by_kind", "by_market", "by_delisted")}


def account(cand, days, order, seed=0, risk=0.02, cr_max=0.06, stop=0.08):
    """계좌 하나를 실제처럼 굴린다: 한 종목 위험 = 계좌의 2%, 본전으로 올리기 전 종목의 위험 합 ≤ 6%(= 동시에 3종목), 현금 한도(빚 없음).
    한 종목 크기 = 위험 ÷ 손절폭 = 계좌의 25%, 3R 익절 뒤에는 절반. 같은 날 신호가 여러 개면 order 순서로 고른다. 손익은 청산일에 한꺼번에 반영(단순화)."""
    import random
    rnd = random.Random(seed)
    key = {"rs": lambda t: (-(t["rs"] or 0), t["code"]),
           "breakout": lambda t: (0 if t["kind"] == "돌파" else 1, -(t["rs"] or 0), t["code"]),
           "random": lambda t: rnd.random()}[order]
    by_day = defaultdict(list)
    for t in cand:
        by_day[t["date"]].append(t)
    eq, peak, mdd, open_, taken, skipped, curve = 1.0, 1.0, 0.0, [], [], 0, []
    size = risk / stop
    for d in days:
        for p in [p for p in open_ if p["exit"] and p["exit"] <= d]:
            eq += p["r"] * p["amt"]
            open_.remove(p)
        peak = max(peak, eq); mdd = min(mdd, eq / peak - 1)
        for t in sorted(by_day.get(d, []), key=key):
            if any(p["code"] == t["code"] for p in open_):
                continue
            at_risk = sum(1 for p in open_ if not (p["be"] and p["be"] <= d))
            used = sum(size * (0.5 if p["be"] and p["be"] <= d else 1.0) for p in open_)
            if (at_risk + 1) * risk > cr_max + 1e-9 or used + size > 1.0 + 1e-9:
                skipped += 1
                continue
            p = {**t, "amt": risk * eq}
            open_.append(p); taken.append(p)
        curve.append([d, round(eq, 4)])
    closed = [p for p in taken if p["exit"]]
    yrs = {}
    for y in sorted({d[:4] for d in days}):
        ys = [c for c in curve if c[0][:4] == y]
        base = next((c[1] for c in reversed(curve) if c[0][:4] < y), 1.0)
        yrs[y] = {"ret_pct": round((ys[-1][1] / base - 1) * 100, 1), "n": sum(1 for p in closed if p["date"][:4] == y),
                  "win_rate": round(sum(1 for p in closed if p["date"][:4] == y and p["r"] > 0) / max(1, sum(1 for p in closed if p["date"][:4] == y)) * 100, 1)}
    n_years = max(0.1, len(days) / 250)
    st = B.stats([{**p, "took": bool(p["be"]), "days": 0} for p in closed]) if closed else {"n": 0}
    return {"order": order, "final": round(eq, 3), "total_ret_pct": round((eq - 1) * 100, 1), "cagr_pct": round((eq ** (1 / n_years) - 1) * 100, 1),
            "max_dd_pct": round(mdd * 100, 1), "taken": len(taken), "skipped": skipped, "win_rate": st.get("win_rate"), "avg_r": st.get("avg_r"),
            "max_loss_streak": st.get("max_loss_streak"), "by_kind": dict(Counter(p["kind"] for p in taken)), "by_year": yrs,
            "curve": curve[::max(1, len(curve) // 250)] + curve[-1:]}


def run_portfolio(years=5, with_delisted=True):
    t0 = time.time()
    cand, days, uni = run(years, None, with_delisted, portfolio=True)
    (CACHE / f"long_cand_port{_sfx(years)}.json").write_text(json.dumps({"cand": cand, "days": days, "uni": uni}, ensure_ascii=False))   # 다른 비교(atr·alba·pyramid…)가 같은 신호를 다시 씀
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "years": years, "period": [days[0], days[-1]], "universe": uni,
           "signals": len(cand), "signals_by_kind": dict(Counter(t["kind"] for t in cand)),
           "assume": "한 종목 위험 2% · 본전으로 올리기 전 위험 합 6%(동시에 3종목) · 종목 크기 계좌의 25%(3R 뒤 절반) · 빚 없음 · 신호일 종가 진입 · 수수료·세금 왕복 0.23% · 손익은 청산일에 반영",
           "variants": [{"name": "RS 높은 순", **account(cand, days, "rs")}, {"name": "돌파 먼저, 그다음 RS 순", **account(cand, days, "breakout")}]}
    # 참고(규칙을 바꿔 본 비교 — 지금 규칙 아님): 포켓피봇을 빼면 / 코스피 20일선 위에서만 사면
    out["what_if"] = []
    for name, f in (("돌파만 (포켓피봇 제외)", lambda t: t["kind"] == "돌파"), ("코스피 20일선 위에서만", lambda t: t["market_ok"]),
                    ("돌파만 + 코스피 20일선 위", lambda t: t["kind"] == "돌파" and t["market_ok"])):
        c = [t for t in cand if f(t)]
        rr = sorted(account(c, days, "random", seed=k)["total_ret_pct"] for k in range(30))
        v = account(c, days, "rs"); v.pop("curve", None)
        out["what_if"].append({"name": name, "signals": len(c), **v, "random_total_ret_pct": {"min": rr[0], "median": rr[15], "max": rr[-1]}})
    st = lambda ts: {k: B.stats([{**t, "took": bool(t["be"]), "days": 0} for t in ts if t["exit"]]).get(k) for k in ("n", "win_rate", "avg_r")}  # noqa: E731
    out["signals_by_year"] = {y: st([t for t in cand if t["date"][:4] == y]) for y in sorted({t["date"][:4] for t in cand})}
    out["signals_by_rs"] = {b: st([t for t in cand if lo <= (t["rs"] or 0) < hi]) for b, lo, hi in (("70~80", 70, 80), ("80~90", 80, 90), ("90~95", 90, 95), ("95 이상", 95, 101))}
    # 주도 업종(그날 레이더 순위)별 신호 성적과, 주도 업종만 샀을 때의 계좌 (참고 비교 — 지금 규칙 아님)
    bucket = lambda t: "분류 없음" if t["sec_rank"] is None else "1~5위" if t["sec_rank"] <= 5 else "6~10위" if t["sec_rank"] <= 10 else "11~20위" if t["sec_rank"] <= 20 else "21위 아래"  # noqa: E731
    order_b = ["1~5위", "6~10위", "11~20위", "21위 아래", "분류 없음"]
    out["sector"] = {"note": "업종 순위 = 주도 섹터 레이더 점수(1개월·1주 상대 강도, 20일선 위 비율, 신고가 비율, 거래대금 쏠림) 순위, 5거래일마다 계산, 그날 시총 2천억↑ 종목·지금 업종 분류",
                     "groups_median": sorted(t["sec_n"] for t in cand if t["sec_n"])[len([t for t in cand if t["sec_n"]]) // 2] if any(t["sec_n"] for t in cand) else None,
                     "all": {b: st([t for t in cand if bucket(t) == b]) for b in order_b},
                     "돌파": {b: st([t for t in cand if t["kind"] == "돌파" and bucket(t) == b]) for b in order_b},
                     "포켓피봇": {b: st([t for t in cand if t["kind"] == "포켓피봇" and bucket(t) == b]) for b in order_b},
                     "by_year_top10": {y: st([t for t in cand if t["date"][:4] == y and (t["sec_rank"] or 99) <= 10]) for y in out["signals_by_year"]},
                     "by_year_rest": {y: st([t for t in cand if t["date"][:4] == y and (t["sec_rank"] or 99) > 10]) for y in out["signals_by_year"]},
                     "account": []}
    top = lambda n: (lambda t: (t["sec_rank"] or 99) <= n)  # noqa: E731
    for name, f in (("주도 업종 1~5위만", top(5)), ("주도 업종 1~10위만", top(10)), ("주도 업종 11위 아래만 (반대 확인)", lambda t: (t["sec_rank"] or 99) > 10),
                    ("돌파만 + 주도 업종 1~10위", lambda t: t["kind"] == "돌파" and top(10)(t)),
                    ("포켓피봇만 + 주도 업종 1~5위", lambda t: t["kind"] == "포켓피봇" and top(5)(t)),
                    ("주도 업종 1~10위 + 코스피 20일선 위", lambda t: top(10)(t) and t["market_ok"])):
        c = [t for t in cand if f(t)]
        rr = sorted(account(c, days, "random", seed=k)["total_ret_pct"] for k in range(30))
        v = account(c, days, "rs"); v.pop("curve", None)
        out["sector"]["account"].append({"name": name, "signals": len(c), **v, "random_total_ret_pct": {"min": rr[0], "median": rr[15], "max": rr[-1]}})
    rs_ = [account(cand, days, "random", seed=k) for k in range(30)]
    med = lambda k: sorted(r[k] for r in rs_)[len(rs_) // 2]  # noqa: E731
    out["random"] = {"name": "아무거나 고름 (30번 평균 — 고르는 순서가 얼마나 중요한지 보는 기준)", "runs": 30,
                     "total_ret_pct": {"min": min(r["total_ret_pct"] for r in rs_), "median": med("total_ret_pct"), "max": max(r["total_ret_pct"] for r in rs_)},
                     "max_dd_pct": {"worst": min(r["max_dd_pct"] for r in rs_), "median": med("max_dd_pct")},
                     "by_year_median": {y: sorted(r["by_year"][y]["ret_pct"] for r in rs_)[15] for y in rs_[0]["by_year"]}}
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / f"long_portfolio{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    for v in out["variants"]:
        v.pop("curve", None)
    return out


def run_zone(years=5, with_delisted=True):
    """기준가 돌파와 매물대 돌파를 나눠 비교 (2026-11-23 사용자 요청, 비교 자료).
    매물대 돌파 = 어제 종가 ≤ 최대 매물대(웹 차트의 빨간 막대: 어제까지 240봉·10칸 — 2026-12-08부터, 그 전 결과 파일은 200봉 중 거래량이 가장 많은 칸) 상단 < 오늘 종가, 거래량 50일 평균의 1.5배↑.
    종목 조건·업종 동반 상승·청산 규칙은 돌파와 같다. 같은 날 기준가도 넘으면 '기준가+매물대 돌파'."""
    t0 = time.time()
    old = S.RULES.get("breakout_mode", "base")
    S.RULES["breakout_mode"] = "zone_cmp"
    try:
        cand, days, uni = run(years, None, with_delisted, portfolio=True)
    finally:
        S.RULES["breakout_mode"] = old
    st = lambda ts: {k: B.stats([{**t, "took": bool(t["be"]), "days": 0} for t in ts if t["exit"]]).get(k) for k in ("n", "win_rate", "avg_r", "payoff", "max_loss_streak")}  # noqa: E731
    kinds = ["돌파", "기준가+매물대 돌파", "매물대 돌파", "포켓피봇"]
    top10 = lambda t: (t["sec_rank"] or 99) <= 10  # noqa: E731
    years_ = sorted({t["date"][:4] for t in cand})
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "years": years, "period": [days[0], days[-1]], "universe": uni, "signals": len(cand),
           "define": run_zone.__doc__.strip(),
           "by_kind": {k: st([t for t in cand if t["kind"] == k]) for k in kinds},
           "by_kind_year": {k: {y: st([t for t in cand if t["kind"] == k and t["date"][:4] == y]) for y in years_} for k in kinds},
           "by_kind_sector": {k: {"주도 업종 1~10위": st([t for t in cand if t["kind"] == k and top10(t)]), "11위 아래": st([t for t in cand if t["kind"] == k and not top10(t)])} for k in kinds},
           "by_kind_market": {k: {"코스피 20일선 위": st([t for t in cand if t["kind"] == k and t["market_ok"]]), "아래": st([t for t in cand if t["kind"] == k and not t["market_ok"]])} for k in kinds},
           "account": []}
    zone = ("매물대 돌파", "기준가+매물대 돌파")
    base = ("돌파", "기준가+매물대 돌파")
    for name, f in (("지금 규칙 (기준가 돌파 + 포켓피봇)", lambda t: t["kind"] != "매물대 돌파"),
                    ("기준가 돌파만", lambda t: t["kind"] in base), ("매물대 돌파만", lambda t: t["kind"] in zone),
                    ("기준가 또는 매물대 돌파 (포켓피봇 제외)", lambda t: t["kind"] != "포켓피봇"),
                    ("기준가와 매물대를 같은 날 함께 돌파한 것만", lambda t: t["kind"] == "기준가+매물대 돌파"),
                    ("매물대 돌파만 + 주도 업종 1~10위", lambda t: t["kind"] in zone and top10(t)),
                    ("기준가 또는 매물대 돌파 + 주도 업종 1~10위", lambda t: t["kind"] != "포켓피봇" and top10(t))):
        c = [t for t in cand if f(t)]
        rr = sorted(account(c, days, "random", seed=k)["total_ret_pct"] for k in range(30))
        v = account(c, days, "rs"); v.pop("curve", None)
        out["account"].append({"name": name, "signals": len(c), **v, "random_total_ret_pct": {"min": rr[0], "median": rr[15], "max": rr[-1]}})
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / f"long_zone{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {k: out[k] for k in ("made_at", "signals", "by_kind", "seconds")}


def run_fund(years=10, with_delisted=True):
    """이익 조건이 차트 신호를 얼마나 살리는가 (2026-11-23 사용자 요청, 비교 자료).
    신호가 뜬 날 이미 발표돼 있던 분기 실적(DART)으로 펀더 점수 0~3을 매겨(tools/dart_fin_hist.py — 추정치가 아니라 발표된 실적, 법정 제출 기한 기준) 신호 성적과 계좌 결과를 나눠 본다.
    신호 종류는 --zone과 같다(기준가 돌파 · 매물대 돌파 · 포켓피봇)."""
    import dart_fin_hist as F
    t0 = time.time()
    cf = CACHE / f"long_cand_zone{_sfx(years)}.json"
    if cf.exists() and time.time() - cf.stat().st_mtime < 3 * 86400:
        o = json.loads(cf.read_text()); cand, days, uni = o["cand"], o["days"], o["uni"]
    else:
        old = S.RULES.get("breakout_mode", "base")
        S.RULES["breakout_mode"] = "zone_cmp"
        try:
            cand, days, uni = run(years, None, with_delisted, portfolio=True)
        finally:
            S.RULES["breakout_mode"] = old
        cf.write_text(json.dumps({"cand": cand, "days": days, "uni": uni}, ensure_ascii=False))
    print(f"신호 {len(cand)}건 · 실적 받기 시작", flush=True)
    need = F.needs([(t["code"], t["date"]) for t in cand])
    print(f"받을 보고서 묶음 {len(need)}개 · 종목-보고서 {sum(len(v) for v in need.values())}쌍", flush=True)
    F.fetch(need, log=lambda m: print(m, flush=True))
    for t in cand:
        sc = F.score_at(t["code"], t["date"])
        t["fp"] = sc["pts"] if sc else None
        bk = (sc or {}).get("book") or {}
        t["bk"] = None if not sc or any(bk.get(k) is None for k in ("sales", "op", "net")) else sum(bool(bk[k]) for k in ("sales", "op", "net"))
        t["bk_net"] = bk.get("net")
    st = lambda ts: {k: B.stats([{**t, "took": bool(t["be"]), "days": 0} for t in ts if t["exit"]]).get(k) for k in ("n", "win_rate", "avg_r", "payoff", "max_loss_streak")}  # noqa: E731
    lab = lambda t: "확인 불가" if t["fp"] is None else f"{t['fp']}점"  # noqa: E731
    labs = ["3점", "2점", "1점", "0점", "확인 불가"]
    ok = lambda t: (t["fp"] or 0) >= 2  # noqa: E731
    brk = lambda t: t["kind"] in ("돌파", "기준가+매물대 돌파")  # noqa: E731
    kinds = ["돌파", "기준가+매물대 돌파", "매물대 돌파", "포켓피봇"]
    years_ = sorted({t["date"][:4] for t in cand})
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "years": years, "period": [days[0], days[-1]], "universe": uni, "signals": len(cand),
           "define": run_fund.__doc__.strip(), "score": "① 최근 분기 영업이익 전년 대비 +20%↑/흑자전환 ② 영업이익률 1년 전보다 높음 ③ 올해 누적 영업이익 +20%↑/흑자전환 · 펀더 OK = 2점 이상(실전과 같은 문턱)",
           "coverage": dict(Counter(lab(t) for t in cand)),
           "by_score": {b: st([t for t in cand if lab(t) == b]) for b in labs},
           "by_score_kind": {k: {b: st([t for t in cand if t["kind"] == k and lab(t) == b]) for b in labs} for k in kinds},
           "breakout_ok_vs_not": {"기준가 돌파 · 펀더 OK(2점↑)": st([t for t in cand if brk(t) and ok(t)]), "기준가 돌파 · 펀더 0~1점": st([t for t in cand if brk(t) and t["fp"] is not None and not ok(t)])},
           "breakout_ok_by_year": {y: st([t for t in cand if brk(t) and ok(t) and t["date"][:4] == y]) for y in years_},
           "breakout_not_by_year": {y: st([t for t in cand if brk(t) and t["fp"] is not None and not ok(t) and t["date"][:4] == y]) for y in years_},
           "account": []}
    top5 = lambda t: (t["sec_rank"] or 99) <= 5  # noqa: E731
    for name, f in (("지금 규칙 (기준가 돌파 + 포켓피봇)", lambda t: t["kind"] != "매물대 돌파"),
                    ("지금 규칙 + 펀더 OK", lambda t: t["kind"] != "매물대 돌파" and ok(t)),
                    ("기준가 돌파만", brk), ("기준가 돌파만 + 펀더 OK", lambda t: brk(t) and ok(t)),
                    ("기준가 돌파만 + 펀더 0~1점 (반대 확인)", lambda t: brk(t) and t["fp"] is not None and not ok(t)),
                    ("기준가 돌파만 + 펀더 3점", lambda t: brk(t) and t["fp"] == 3),
                    ("기준가 돌파만 + 펀더 OK + 코스피 20일선 위", lambda t: brk(t) and ok(t) and t["market_ok"]),
                    ("기준가 돌파만 + 펀더 OK + 업종 1~5위", lambda t: brk(t) and ok(t) and top5(t)),
                    ("포켓피봇만 + 펀더 OK", lambda t: t["kind"] == "포켓피봇" and ok(t)),
                    ("기준가 또는 매물대 돌파 + 펀더 OK", lambda t: t["kind"] != "포켓피봇" and ok(t))):
        c = [t for t in cand if f(t)]
        rr = sorted(account(c, days, "random", seed=k)["total_ret_pct"] for k in range(30))
        v = account(c, days, "rs"); v.pop("curve", None)
        out["account"].append({"name": name, "signals": len(c), **v, "random_total_ret_pct": {"min": rr[0], "median": rr[15], "max": rr[-1]}})
    # 책 기준 점수 비교 (2026-11-23 사용자 요청): 매출·영업이익·순이익(EPS 대신)이 1년 전 같은 분기보다 늘었는가, 0~3점
    blab = lambda t: "확인 불가" if t["bk"] is None else f"{t['bk']}점"  # noqa: E731
    B3 = [t for t in cand if brk(t)]
    out["book"] = {"score": "최근 분기 ① 매출 ② 영업이익 ③ 순이익(EPS 대신, 주식 수 변화 미반영)이 1년 전 같은 분기보다 늘었는가 · 문턱 없음(흑자이면서 증가)",
                   "coverage": dict(Counter(blab(t) for t in cand)),
                   "breakout_by_score": {b: st([t for t in B3 if blab(t) == b]) for b in labs},
                   "breakout_net_up": {"순이익 증가": st([t for t in B3 if t["bk_net"] is True]), "순이익 감소·적자": st([t for t in B3 if t["bk_net"] is False])},
                   "breakout_old_x_net": {"지금 점수 2점↑ + 순이익 증가": st([t for t in B3 if ok(t) and t["bk_net"] is True]), "지금 점수 2점↑ + 순이익 감소": st([t for t in B3 if ok(t) and t["bk_net"] is False]),
                                          "지금 점수 0~1점 + 순이익 증가": st([t for t in B3 if t["fp"] is not None and not ok(t) and t["bk_net"] is True])},
                   "breakout_3pt_by_year": {y: st([t for t in B3 if t["bk"] == 3 and t["date"][:4] == y]) for y in years_},
                   "breakout_under3_by_year": {y: st([t for t in B3 if t["bk"] is not None and t["bk"] < 3 and t["date"][:4] == y]) for y in years_},
                   "account": []}
    for name, f in (("기준가 돌파만 (기준)", brk),
                    ("기준가 돌파 + 지금 점수 2점↑", lambda t: brk(t) and ok(t)),
                    ("기준가 돌파 + 책 점수 3점(매출·영업이익·순이익 모두 증가)", lambda t: brk(t) and t["bk"] == 3),
                    ("기준가 돌파 + 책 점수 2점↑", lambda t: brk(t) and (t["bk"] or 0) >= 2),
                    ("기준가 돌파 + 책 점수 0~1점 (반대 확인)", lambda t: brk(t) and t["bk"] is not None and t["bk"] <= 1),
                    ("기준가 돌파 + 순이익 증가만", lambda t: brk(t) and t["bk_net"] is True),
                    ("기준가 돌파 + 지금 점수 2점↑ + 순이익 증가 (4항목 방식)", lambda t: brk(t) and ok(t) and t["bk_net"] is True),
                    ("기준가 돌파 + 책 점수 3점 + 코스피 20일선 위", lambda t: brk(t) and t["bk"] == 3 and t["market_ok"]),
                    ("기준가 돌파 + 책 점수 3점 + 업종 1~5위", lambda t: brk(t) and t["bk"] == 3 and top5(t))):
        c = [t for t in cand if f(t)]
        rr = sorted(account(c, days, "random", seed=k)["total_ret_pct"] for k in range(30))
        v = account(c, days, "rs"); v.pop("curve", None)
        out["book"]["account"].append({"name": name, "signals": len(c), **v, "random_total_ret_pct": {"min": rr[0], "median": rr[15], "max": rr[-1]}})
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / f"long_fund{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {k: out[k] for k in ("made_at", "signals", "coverage", "by_score", "seconds")}


def run_vol(years=10, with_delisted=True):
    """돌파 거래량 문턱 비교 (2026-11-24 사용자 요청, 비교 자료): 삼성전자·SK하이닉스·삼성전기 같은 초대형 주도주가 기준가를 넘고도 '거래량 1.5배'에 걸려 신호가 거의 없었다.
    거래량 조건 없이 기준가 돌파를 모두 모은 뒤(그날 배수·그날 시총을 적어 둠) 문턱을 1.5 / 1.2 / 1.0 / 없음, 대형주만 완화, 주도 업종·대형주 포켓피봇 추가로 나눠 신호 성적과 계좌를 본다."""
    import dart_fin_hist as F
    t0 = time.time()
    cf = CACHE / f"long_cand_vol{_sfx(years)}.json"
    if cf.exists() and time.time() - cf.stat().st_mtime < 3 * 86400:
        o = json.loads(cf.read_text()); cand, days, uni = o["cand"], o["days"], o["uni"]
    else:
        old = S.RULES["breakout_vol"]
        S.RULES["breakout_vol"] = 0
        try:
            cand, days, uni = run(years, None, with_delisted, portfolio=True)
        finally:
            S.RULES["breakout_vol"] = old
        cf.write_text(json.dumps({"cand": cand, "days": days, "uni": uni}, ensure_ascii=False))
    print(f"신호 {len(cand)}건 · 실적 받기 시작", flush=True)
    F.fetch(F.needs([(t["code"], t["date"]) for t in cand]), log=lambda m: print(m, flush=True))
    for t in cand:
        sc = F.score_at(t["code"], t["date"])
        t["fp"] = sc["pts"] if sc else None
    st = lambda ts: {k: B.stats([{**t, "took": bool(t["be"]), "days": 0} for t in ts if t["exit"]]).get(k) for k in ("n", "win_rate", "avg_r", "payoff")}  # noqa: E731
    vr = lambda t: t["vol_ratio"] or 0  # noqa: E731
    cap = lambda t: t["cap_eok"] or 0  # noqa: E731
    BIG = 50000                                                   # 대형주 = 그날 시총 5조 원 이상
    brk = lambda t, thr=1.5: t["kind"] == "돌파" and vr(t) >= thr  # noqa: E731
    pp = lambda t: t["pp_ok"] and not brk(t)                      # 지금 규칙의 포켓피봇(돌파 신호가 아닌 날)  # noqa: E731
    top5 = lambda t: (t["sec_rank"] or 99) <= 5  # noqa: E731
    V = [("거래량 1.5배 (지금)", lambda t: brk(t)), ("거래량 1.2배", lambda t: brk(t, 1.2)), ("거래량 1.0배(평균 이상)", lambda t: brk(t, 1.0)), ("거래량 조건 없음", lambda t: brk(t, 0)),
         ("대형주(시총 5조↑)만 1.0배, 나머지 1.5배", lambda t: brk(t, 1.0 if cap(t) >= BIG else 1.5)),
         ("대형주(시총 5조↑)만 조건 없음, 나머지 1.5배", lambda t: brk(t, 0 if cap(t) >= BIG else 1.5)),
         ("주도 업종 1~5위만 1.0배, 나머지 1.5배", lambda t: brk(t, 1.0 if top5(t) else 1.5)),
         ("1.5배 + 주도 업종 1~5위 포켓피봇", lambda t: brk(t) or (pp(t) and top5(t))),
         ("1.5배 + 대형주 포켓피봇", lambda t: brk(t) or (pp(t) and cap(t) >= BIG)),
         ("1.5배 + 주도 업종 1~5위의 대형주 포켓피봇", lambda t: brk(t) or (pp(t) and top5(t) and cap(t) >= BIG))]
    ok = lambda t: (t["fp"] or 0) >= 2 and t["market_ok"]  # noqa: E731
    LEAD = {"005930": "삼성전자", "000660": "SK하이닉스", "009150": "삼성전기"}
    two = (datetime.strptime(days[-1], "%Y%m%d") - timedelta(days=730)).strftime("%Y%m%d")
    B_ = [t for t in cand if t["kind"] == "돌파"]
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "years": years, "period": [days[0], days[-1]], "universe": uni, "define": run_vol.__doc__.strip(),
           "by_vol": {k: st([t for t in B_ if lo <= vr(t) < hi]) for k, lo, hi in (("1.0배 미만", 0, 1.0), ("1.0~1.2배", 1.0, 1.2), ("1.2~1.5배", 1.2, 1.5), ("1.5~2배", 1.5, 2), ("2배 이상", 2, 1e9))},
           "by_vol_big": {k: st([t for t in B_ if cap(t) >= BIG and lo <= vr(t) < hi]) for k, lo, hi in (("1.0배 미만", 0, 1.0), ("1.0~1.5배", 1.0, 1.5), ("1.5배 이상", 1.5, 1e9))},
           "by_vol_top5": {k: st([t for t in B_ if top5(t) and lo <= vr(t) < hi]) for k, lo, hi in (("1.0배 미만", 0, 1.0), ("1.0~1.5배", 1.0, 1.5), ("1.5배 이상", 1.5, 1e9))},
           "pp": {"전체": st([t for t in cand if pp(t)]), "주도 업종 1~5위": st([t for t in cand if pp(t) and top5(t)]), "대형주": st([t for t in cand if pp(t) and cap(t) >= BIG]),
                  "주도 업종 1~5위의 대형주": st([t for t in cand if pp(t) and top5(t) and cap(t) >= BIG])},
           "variants": []}
    for name, f in V:
        for tag, g in (("", lambda t: True), (" + 펀더 2점↑ + 코스피 20일선 위", ok)):
            c = [t for t in cand if f(t) and g(t)]
            rr = sorted(account(c, days, "random", seed=k)["total_ret_pct"] for k in range(30))
            v = account(c, days, "rs"); v.pop("curve", None); v.pop("by_year", None)
            lead = {n: [f"{t['date']} {t['r']:+.1f}R" for t in c if t["code"] == code and t["date"] >= two] for code, n in LEAD.items()}
            out["variants"].append({"name": name + tag, "signals": len(c), "per_signal": st(c), **v, "random_total_ret_pct": {"min": rr[0], "median": rr[15], "max": rr[-1]},
                                    "leaders_2y": {n: len(x) for n, x in lead.items()}, "leaders_2y_list": lead})
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / f"long_vol{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {k: out[k] for k in ("made_at", "by_vol", "seconds")}


def run_fwd(years=10, with_delisted=True):
    """컨센서스를 넣으면 얼마나 달라질 수 있나 — 최대치 가늠 (2026-11-24 사용자 요청, 비교 자료).
    과거 시점의 컨센서스는 구할 수 없어서, 신호일 기준 '다음에 발표될 분기의 실제 실적'을 컨센서스 자리에 넣는다. 미래를 미리 본 값이라 실전에서는 불가능하고,
    '컨센서스가 완벽히 맞았다면'의 최대치다(실제 컨센서스는 틀리므로 효과는 이보다 작다). 신호는 지금 규칙의 기준가 돌파(거래량 1.5배 · 세부 업종 동반 상승)."""
    import dart_fin_hist as F
    t0 = time.time()
    o = json.loads((CACHE / f"long_cand_vol{_sfx(years)}.json").read_text()); days, uni = o["days"], o["uni"]
    cand = [t for t in o["cand"] if t["kind"] == "돌파" and (t["vol_ratio"] or 0) >= 1.5]
    sig = [(t["code"], t["date"]) for t in cand]
    need = F.needs(sig)
    for k, v in F.needs_next(sig).items():
        need.setdefault(k, set()).update(v)
    print(f"기준가 돌파 {len(cand)}건 · 실적 받기 시작 ({sum(len(v) for v in need.values())}쌍)", flush=True)
    F.fetch(need, log=lambda m: print(m, flush=True))
    for t in cand:
        a, b = F.score_at(t["code"], t["date"]), F.score_next(t["code"], t["date"])
        t["fp"], t["fn"] = (a["pts"] if a else None), (b["pts"] if b else None)
        bk = (b or {}).get("book") or {}
        t["fn_op"], t["fn_net"] = bk.get("op"), bk.get("net")
    st = lambda ts: {k: B.stats([{**t, "took": bool(t["be"]), "days": 0} for t in ts if t["exit"]]).get(k) for k in ("n", "win_rate", "avg_r", "payoff")}  # noqa: E731
    lab = lambda v: "확인 불가" if v is None else f"{v}점"  # noqa: E731
    labs = ["3점", "2점", "1점", "0점", "확인 불가"]
    okp = lambda t: (t["fp"] or 0) >= 2  # noqa: E731
    okn = lambda t: (t["fn"] or 0) >= 2  # noqa: E731
    LEAD = {"005930": "삼성전자", "000660": "SK하이닉스", "009150": "삼성전기"}
    two = (datetime.strptime(days[-1], "%Y%m%d") - timedelta(days=730)).strftime("%Y%m%d")
    years_ = sorted({t["date"][:4] for t in cand})
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "years": years, "period": [days[0], days[-1]], "universe": uni, "signals": len(cand), "define": run_fwd.__doc__.strip(),
           "score": "지난 점수 = 신호일에 발표돼 있던 분기 / 앞 점수 = 다음에 발표될 분기(미래 자료). 둘 다 ① 분기 영업이익 +20%↑/흑자전환 ② 영업이익률 개선 ③ 누적 영업이익 +20%↑/흑자전환",
           "by_next": {b: st([t for t in cand if lab(t["fn"]) == b]) for b in labs},
           "by_past": {b: st([t for t in cand if lab(t["fp"]) == b]) for b in labs},
           "cross": {"지난 2점↑ · 앞 2점↑": st([t for t in cand if okp(t) and okn(t)]), "지난 2점↑ · 앞 0~1점(꺾임)": st([t for t in cand if okp(t) and t["fn"] is not None and not okn(t)]),
                     "지난 0~1점 · 앞 2점↑(좋아지는 중)": st([t for t in cand if t["fp"] is not None and not okp(t) and okn(t)]),
                     "지난 0~1점 · 앞 0~1점": st([t for t in cand if t["fp"] is not None and not okp(t) and t["fn"] is not None and not okn(t)])},
           "next_ok_by_year": {y: st([t for t in cand if okn(t) and t["date"][:4] == y]) for y in years_},
           "next_not_by_year": {y: st([t for t in cand if t["fn"] is not None and not okn(t) and t["date"][:4] == y]) for y in years_},
           "variants": []}
    V = [("기준가 돌파만", lambda t: True), ("지난 점수 2점↑ (지금 방식)", okp), ("앞 점수 2점↑ (컨센서스 최대치)", okn), ("앞 점수 3점", lambda t: t["fn"] == 3),
         ("지난 또는 앞 점수 2점↑", lambda t: okp(t) or okn(t)), ("지난 2점↑ 그리고 앞 2점↑", lambda t: okp(t) and okn(t)),
         ("앞 분기 영업이익 증가(문턱 없음)", lambda t: t["fn_op"] is True), ("앞 분기 순이익 증가(문턱 없음)", lambda t: t["fn_net"] is True),
         ("앞 점수 0~1점 (반대 확인)", lambda t: t["fn"] is not None and not okn(t))]
    for name, f in V:
        for tag, g in (("", lambda t: True), (" + 코스피 20일선 위", lambda t: t["market_ok"])):
            c = [t for t in cand if f(t) and g(t)]
            rr = sorted(account(c, days, "random", seed=k)["total_ret_pct"] for k in range(30))
            v = account(c, days, "rs"); v.pop("curve", None); v.pop("by_year", None)
            out["variants"].append({"name": name + tag, "signals": len(c), "per_signal": st(c), **v, "random_total_ret_pct": {"min": rr[0], "median": rr[15], "max": rr[-1]},
                                    "leaders_2y": {n: sum(1 for t in c if t["code"] == code and t["date"] >= two) for code, n in LEAD.items()}})
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / f"long_fwd{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {k: out[k] for k in ("made_at", "signals", "by_next", "by_past", "seconds")}


def run_run(years=10, with_delisted=True):
    """쉬지 않고 오르는 종목을 잡는 방법 비교 (2026-11-24 사용자 요청, 비교 자료): 지금 규칙은 '쉬었다가 넘는 자리'만 잡아서 조정 없이 신고가를 이어 가는 구간에는 신호가 없다.
    진입 방식 = 쉬었다가 넘는 돌파(지금) / 55일 신고가 / 52주 신고가 / 달리는 종목의 20일선 눌림 뒤 재상승(최근 5일 안에 20일선 +2%까지 내려왔다가 어제 고가를 넘으며 상승, 52주 고점 −15% 이내).
    관문은 모두 같고(1개 미달 허용), 돌파류는 거래량 1.5배 + 세부 업종 동행, 눌림은 업종 동행만 요구한 것과 조건 없는 것을 함께 본다."""
    import dart_fin_hist as F
    t0 = time.time()
    cf = CACHE / f"long_cand_run{_sfx(years)}.json"
    if cf.exists() and time.time() - cf.stat().st_mtime < 3 * 86400:
        o = json.loads(cf.read_text()); cand, days, uni = o["cand"], o["days"], o["uni"]
    else:
        old = S.RULES.get("breakout_mode", "base")
        S.RULES["breakout_mode"] = "multi"
        try:
            cand, days, uni = run(years, None, with_delisted, portfolio=True, loose_ia=True)
        finally:
            S.RULES["breakout_mode"] = old
        cf.write_text(json.dumps({"cand": cand, "days": days, "uni": uni}, ensure_ascii=False))
    print(f"후보 {len(cand)}건", flush=True)
    vr = lambda t: t["vol_ratio"] or 0  # noqa: E731
    ia = lambda t: t["ia"] == "동반 상승"  # noqa: E731
    bo = lambda t: vr(t) >= 1.5 and ia(t)                        # 돌파류 공통 조건  # noqa: E731
    V = [("쉬었다가 넘는 돌파 (지금)", lambda t: t["f_base"] and bo(t)),
         ("55일 신고가 돌파만", lambda t: t["f_55"] and bo(t)),
         ("52주 신고가 돌파만", lambda t: t["f_250"] and bo(t)),
         ("지금 + 55일 신고가", lambda t: (t["f_base"] or t["f_55"]) and bo(t)),
         ("지금 + 52주 신고가", lambda t: (t["f_base"] or t["f_250"]) and bo(t)),
         ("지금 + 기준가 없는(달리는) 종목의 52주 신고가", lambda t: (t["f_base"] or (t["f_250"] and t["nobase"])) and bo(t)),
         ("20일선 눌림 뒤 재상승만 (업종 동행)", lambda t: t["f_pull"] and ia(t)),
         ("20일선 눌림 뒤 재상승만 (조건 없음)", lambda t: t["f_pull"]),
         ("지금 + 20일선 눌림 뒤 재상승(업종 동행)", lambda t: (t["f_base"] and bo(t)) or (t["f_pull"] and ia(t))),
         ("지금 + 52주 신고가 + 20일선 눌림(업종 동행)", lambda t: ((t["f_base"] or t["f_250"]) and bo(t)) or (t["f_pull"] and ia(t)))]
    used = [t for t in cand if any(f(t) for _, f in V)]
    print(f"조합에 쓰이는 신호 {len(used)}건 · 실적 받기 시작", flush=True)
    F.fetch(F.needs([(t["code"], t["date"]) for t in used]), log=lambda m: print(m, flush=True))
    for t in used:
        sc = F.score_at(t["code"], t["date"])
        t["fp"] = sc["pts"] if sc else None
    st = lambda ts: {k: B.stats([{**t, "took": bool(t["be"]), "days": 0} for t in ts if t["exit"]]).get(k) for k in ("n", "win_rate", "avg_r", "payoff")}  # noqa: E731
    ok = lambda t: (t.get("fp") or 0) >= 2 and t["market_ok"]  # noqa: E731
    LEAD = {"005930": "삼성전자", "000660": "SK하이닉스", "009150": "삼성전기"}
    two = (datetime.strptime(days[-1], "%Y%m%d") - timedelta(days=730)).strftime("%Y%m%d")
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "years": years, "period": [days[0], days[-1]], "universe": uni, "define": run_run.__doc__.strip(),
           "per_signal": {"쉬었다가 넘는 돌파": st([t for t in used if t["f_base"] and bo(t)]),
                          "55일 신고가(기준가 돌파 아님)": st([t for t in used if t["f_55"] and not t["f_base"] and bo(t)]),
                          "52주 신고가(기준가 돌파 아님)": st([t for t in used if t["f_250"] and not t["f_base"] and bo(t)]),
                          "52주 신고가 · 기준가 없는 달리는 종목": st([t for t in used if t["f_250"] and t["nobase"] and bo(t)]),
                          "20일선 눌림 뒤 재상승 · 업종 동행": st([t for t in used if t["f_pull"] and ia(t)]),
                          "20일선 눌림 뒤 재상승 · 나 홀로": st([t for t in used if t["f_pull"] and not ia(t)]),
                          "20일선 눌림 · 업종 동행 · 거래량 1.5배↑": st([t for t in used if t["f_pull"] and ia(t) and vr(t) >= 1.5])},
           "variants": []}
    for name, f in V:
        for tag, g in (("", lambda t: True), (" + 펀더 2점↑ + 코스피 20일선 위", ok)):
            c = [t for t in used if f(t) and g(t)]
            rr = sorted(account(c, days, "random", seed=k)["total_ret_pct"] for k in range(30))
            v = account(c, days, "rs"); v.pop("curve", None); v.pop("by_year", None)
            out["variants"].append({"name": name + tag, "signals": len(c), "per_signal": st(c), **v, "random_total_ret_pct": {"min": rr[0], "median": rr[15], "max": rr[-1]},
                                    "leaders_2y": {n: sum(1 for t in c if t["code"] == code and t["date"] >= two) for code, n in LEAD.items()}})
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / f"long_run{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {k: out[k] for k in ("made_at", "per_signal", "seconds")}


def run_ext(years=10, with_delisted=True):
    """끝물 급등(클라이맥스) 가려내기 비교 (2026-11-25 사용자 요청, 비교 자료): 돌파 신호가 '이미 얼마나 올라온 뒤'에 나왔는지로 나눠 성적을 본다.
    재는 것(모두 신호일 종가 기준) = 60일선 대비 거리 · 60일 저점 대비 상승 폭 · 최근 20일 수익률 · 신호일 하루 상승률 · 신호일 거래량 배수.
    신호 = 지금 규칙(쉬었다가 넘는 돌파 + 거래량 1.5배 + 업종 동행)과, 표본을 늘린 55일 신고가 돌파(같은 조건). 후보는 --run이 만든 것을 그대로 쓴다."""
    t0 = time.time()
    cf = CACHE / f"long_cand_run{_sfx(years)}.json"
    if not cf.exists():
        run_run(years, with_delisted)
    o = json.loads(cf.read_text()); cand, days, uni = o["cand"], o["days"], o["uni"]
    bo = lambda t: (t["vol_ratio"] or 0) >= 1.5 and t["ia"] == "동반 상승"  # noqa: E731
    used = [t for t in cand if (t["f_base"] or t["f_55"]) and bo(t) and t["exit"]]
    rows = {}
    for t in used:
        if t["code"] not in rows:
            r = fetch(t["code"], years); rows[t["code"]] = (r, {x["date"]: i for i, x in enumerate(r)})
        r, ix = rows[t["code"]]; i = ix.get(t["date"])
        if i is None or i < 60:
            continue
        c = r[i]["close"]
        t["x60"] = (c / (sum(x["close"] for x in r[i - 59:i + 1]) / 60) - 1) * 100
        t["up60"] = (c / min(x["low"] for x in r[i - 59:i + 1] if x["low"]) - 1) * 100
        t["ret20"] = (c / r[i - 20]["close"] - 1) * 100
        t["day"] = (c / r[i - 1]["close"] - 1) * 100
    used = [t for t in used if "x60" in t]
    st = lambda ts: {k: B.stats([{**t, "took": bool(t["be"]), "days": 0} for t in ts]).get(k) for k in ("n", "win_rate", "avg_r", "payoff", "reach_3r_pct")}  # noqa: E731
    CUT = {"x60": ("60일선 대비 거리", [10, 20, 30, 50]), "up60": ("60일 저점 대비 상승 폭", [30, 50, 80, 120]), "ret20": ("최근 20일 수익률", [10, 20, 35, 50]),
           "day": ("신호일 하루 상승률", [5, 10, 15, 25]), "vol_ratio": ("신호일 거래량 배수", [2, 3, 5, 8])}
    def table(ts):
        out = {}
        for k, (lab, cuts) in CUT.items():
            b = [-1e9] + cuts + [1e9]
            out[lab] = [{"range": (f"{cuts[0]} 미만" if j == 0 else f"{b[j]} 이상" if j == len(cuts) else f"{b[j]}~{b[j + 1]}"), **st([t for t in ts if b[j] <= (t[k] or 0) < b[j + 1]])} for j in range(len(b) - 1)]
        hot = lambda t: t["up60"] >= 80 and t["day"] >= 10 and (t["vol_ratio"] or 0) >= 3  # noqa: E731
        out["끝물 급등 모양(60일 저점 +80%↑ · 하루 +10%↑ · 거래량 3배↑)"] = {"해당": st([t for t in ts if hot(t)]), "그 밖": st([t for t in ts if not hot(t)])}
        return out
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "years": years, "period": [days[0], days[-1]], "universe": uni, "define": run_ext.__doc__.strip(),
           "지금 규칙(쉬었다가 넘는 돌파)": table([t for t in used if t["f_base"]]), "55일 신고가 돌파(표본 넓힘)": table([t for t in used if t["f_55"]]),
           "seconds": round(time.time() - t0)}
    (DATA / "backtest" / f"long_ext{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def _sim_clx(rows, i, R, clx=None, act=None):
    """backtest.simulate와 같은 청산 + '끝물 급등 날'(clx(rows, i, j)가 참인 날)의 행동. act = all(그날 종가에 전부) / half(남은 물량의 절반) / tight(그날부터 5일선 종가 이탈 시 전부)."""
    entry = rows[i]["close"]; unit = entry * R["one_r"]; stop = entry - unit; target = entry + R["take_r"] * unit
    c = [r["close"] for r in rows]
    took, realized, left, tight, hit = False, 0.0, 1.0, False, None
    fee = lambda frac, px: frac * px * R.get("cost", 0.0) / unit  # noqa: E731
    sell = lambda frac, px: frac * (px - entry) / unit - fee(frac, px)  # noqa: E731
    for j in range(i + 1, len(rows)):
        r = rows[j]
        if r["low"] <= stop:
            return {"r": round(realized + sell(left, min(r["open"], stop)), 2), "exit": r["date"], "days": j - i, "took": took, "hit": hit}
        if not took and r["high"] >= target:
            realized += sell(R["take_pct"], max(r["open"], target)); left -= R["take_pct"]; took, stop = True, entry
        if clx and hit is None and clx(rows, i, j):
            hit = r["date"]
            if act == "all":
                return {"r": round(realized + sell(left, c[j]), 2), "exit": r["date"], "days": j - i, "took": took, "hit": hit}
            if act == "half":
                realized += sell(left / 2, c[j]); left /= 2
            if act == "tight":
                tight = True
        ma = lambda n: sum(c[j - n + 1:j + 1]) / n  # noqa: E731
        if (took and c[j] < ma(R["trail_ma"])) or (tight and c[j] < ma(5)):
            return {"r": round(realized + sell(left, c[j]), 2), "exit": r["date"], "days": j - i, "took": took, "hit": hit}
    return {"r": round(realized + sell(left, rows[-1]["close"]), 2), "exit": None, "days": len(rows) - 1 - i, "took": took, "hit": hit}


def run_clx(years=10, with_delisted=True):
    """보유 중 끝물 급등(클라이맥스)이 나오면 파는 것과 지금 규칙대로 드는 것 비교 (2026-11-25 사용자 요청, 비교 자료). 진입은 지금 규칙 신호 그대로, 청산만 바꾼다.
    끝물 급등 날의 정의 두 가지 — 과열형: 종가가 60일선보다 50%↑ 위 + 하루 +10%↑ + 거래량 50일 평균의 3배↑ / 최대 급등형: 산 값보다 20%↑ 오른 상태에서 하루 +10%↑이고 그 상승률과 거래량이 모두 산 뒤 최대(5일 이상 보유).
    행동 세 가지 — 그날 종가에 전부 매도 / 남은 물량의 절반 매도 / 그날부터 5일선 종가 이탈 시 전부 매도. 첫 번째 끝물 급등 날에만 적용한다."""
    t0 = time.time()
    cf = CACHE / f"long_cand_run{_sfx(years)}.json"
    if not cf.exists():
        run_run(years, with_delisted)
    o = json.loads(cf.read_text()); cand, days, uni = o["cand"], o["days"], o["uni"]
    used = [t for t in cand if t["f_base"] and (t["vol_ratio"] or 0) >= 1.5 and t["ia"] == "동반 상승"]
    R = B.rules()
    def hot(rows, i, j):
        if j < 60 or not rows[j - 1]["close"]:
            return False
        c = rows[j]["close"]; v50 = sum(x["volume"] for x in rows[j - 50:j]) / 50
        return c / rows[j - 1]["close"] >= 1.10 and v50 and rows[j]["volume"] >= 3 * v50 and c / (sum(x["close"] for x in rows[j - 59:j + 1]) / 60) >= 1.5
    def peak(rows, i, j):
        if j - i < 5 or not rows[j - 1]["close"]:
            return False
        g = rows[j]["close"] / rows[j - 1]["close"]
        return (rows[j]["close"] >= rows[i]["close"] * 1.2 and g >= 1.10 and rows[j]["volume"] >= max(x["volume"] for x in rows[i:j])
                and all(g >= rows[k]["close"] / rows[k - 1]["close"] for k in range(i + 1, j) if rows[k - 1]["close"]))
    V = [("지금 규칙", None, None)] + [(f"{dn} → {an}", d, a) for dn, d in (("과열형", hot), ("최대 급등형", peak)) for an, a in (("그날 종가 전부 매도", "all"), ("절반 매도", "half"), ("5일선 이탈 시 매도", "tight"))]
    cache, res = {}, {n: [] for n, _, _ in V}
    for t in used:
        if t["code"] not in cache:
            r = fetch(t["code"], years); cache[t["code"]] = (r, {x["date"]: k for k, x in enumerate(r)})
        rows, ix = cache[t["code"]]; i = ix.get(t["date"])
        if i is None:
            continue
        for n, d, a in V:
            res[n].append({**_sim_clx(rows, i, R, d, a), "code": t["code"], "date": t["date"], "market_ok": t["market_ok"]})
    st = lambda ts: {k: B.stats([x for x in ts if x["exit"]]).get(k) for k in ("n", "win_rate", "avg_r", "payoff", "total_r", "avg_days", "max_dd_r")}  # noqa: E731
    base = res["지금 규칙"]
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "years": years, "period": [days[0], days[-1]], "universe": uni, "define": run_clx.__doc__.strip(), "variants": []}
    for n, d, a in V:
        ts = res[n]; v = {"name": n, **st(ts)}
        if d:
            idx = [k for k, x in enumerate(ts) if x["hit"] and x["exit"] and base[k]["exit"]]
            v["끝물 급등이 나온 거래"] = {"n": len(idx), "이 방식 평균 R": round(sum(ts[k]["r"] for k in idx) / len(idx), 2) if idx else None,
                                   "지금 규칙 평균 R": round(sum(base[k]["r"] for k in idx) / len(idx), 2) if idx else None,
                                   "이 방식이 더 나았던 비율": round(sum(ts[k]["r"] > base[k]["r"] for k in idx) / len(idx) * 100, 1) if idx else None}
        out["variants"].append(v)
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / f"long_clx{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def run_cons(years=10, with_delisted=True):
    """진짜 컨센서스로 본 펀더 점수 (2026-11-24 사용자 요청, 비교 자료): 신호일에 실제로 나와 있던 증권사 추정치(tools/consensus_hist.py — 월말 기준, 2025-02부터)로
    ① 올해 영업이익 추정치가 작년보다 +20%↑(또는 흑자 전환) ② 올해 EPS 추정치가 작년보다 증가 ③ 올해 영업이익 추정치가 1개월 전보다 상향 — 을 매겨 신호 성적과 계좌를 본다.
    기간이 2025-03부터라 21개월뿐이고 강세장 한 구간이다. 분기 추정치는 과거 기록이 없어 '다음 분기' 대신 '올해' 추정치를 쓴다. 신호는 지금 규칙의 기준가 돌파."""
    import consensus_hist as C
    import dart_fin_hist as F
    t0 = time.time()
    o = json.loads((CACHE / f"long_cand_vol{_sfx(years)}.json").read_text())
    FROM = "20250301"
    days = [d for d in o["days"] if d >= FROM]
    cand = [t for t in o["cand"] if t["kind"] == "돌파" and (t["vol_ratio"] or 0) >= 1.5 and t["date"] >= FROM]
    H = C.load()
    act = {}

    def prev_actual(code, fy):
        if code not in act:
            try:
                act[code] = {a["p"][:4]: a for a in json.loads((CACHE / "fund" / f"{code}.json").read_text()).get("annual") or [] if not a["e"]}
            except Exception:
                act[code] = {}
        return act[code].get(str(fy - 1))
    for t in cand:
        c = C.at(t["code"], t["date"], H)
        a, b = F.score_at(t["code"], t["date"]), F.score_next(t["code"], t["date"])
        t["fp"], t["fn"] = (a["pts"] if a else None), (b["pts"] if b else None)
        t["cs"] = None
        if not c:
            continue
        pa = prev_actual(t["code"], c["fy"]) or {}
        pop = pa.get("op") if pa.get("op") is not None else c.get("prev_op")
        peps = pa.get("eps") if pa.get("eps") is not None else c.get("prev_eps")
        t["c_op"] = None if pop is None else bool((pop <= 0 < c["op"]) or (pop > 0 and c["op"] / pop - 1 >= 0.2))
        t["c_eps"] = None if peps is None or c["eps"] is None else bool(c["eps"] > peps and c["eps"] > 0)
        t["c_up1"] = None if c["op_m1"] is None else c["op_m1"] > 0.5
        t["c_up3"] = None if c["op_m3"] is None else c["op_m3"] > 0.5
        t["c_dn1"] = None if c["op_m1"] is None else c["op_m1"] < -0.5
        t["cs"] = sum(bool(t[k]) for k in ("c_op", "c_eps", "c_up1"))
    st = lambda ts: {k: B.stats([{**t, "took": bool(t["be"]), "days": 0} for t in ts if t["exit"]]).get(k) for k in ("n", "win_rate", "avg_r", "payoff")}  # noqa: E731
    has = lambda t: t["cs"] is not None  # noqa: E731
    yn = lambda k: {"예": st([t for t in cand if has(t) and t.get(k) is True]), "아니오": st([t for t in cand if has(t) and t.get(k) is False])}  # noqa: E731
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "period": [days[0], days[-1]], "signals": len(cand), "define": run_cons.__doc__.strip(),
           "coverage": {"컨센서스 있음": sum(1 for t in cand if has(t)), "없음": sum(1 for t in cand if not has(t))},
           "has_vs_none": {"컨센서스 있음": st([t for t in cand if has(t)]), "컨센서스 없음": st([t for t in cand if not has(t)])},
           "by_score": {f"{k}점": st([t for t in cand if t["cs"] == k]) for k in (3, 2, 1, 0)},
           "items": {"① 올해 영업이익 추정 +20%↑": yn("c_op"), "② 올해 EPS 추정 증가": yn("c_eps"), "③ 1개월 전보다 상향": yn("c_up1"), "(참고) 3개월 전보다 상향": yn("c_up3"), "(참고) 1개월 전보다 하향": yn("c_dn1")},
           "cross_13": {"①통과 · ③상향": st([t for t in cand if t.get("c_op") and t.get("c_up1")]), "①통과 · ③상향 아님": st([t for t in cand if t.get("c_op") and t.get("c_up1") is False]),
                        "①미달 · ③상향": st([t for t in cand if t.get("c_op") is False and t.get("c_up1")]), "①미달 · ③상향 아님": st([t for t in cand if t.get("c_op") is False and t.get("c_up1") is False])},
           "same_window": {"지난 실적 점수 2점↑": st([t for t in cand if (t["fp"] or 0) >= 2]), "지난 실적 점수 0~1점": st([t for t in cand if t["fp"] is not None and t["fp"] < 2]),
                           "다음 분기 실제(최대치) 2점↑": st([t for t in cand if (t["fn"] or 0) >= 2]), "다음 분기 실제(최대치) 0~1점": st([t for t in cand if t["fn"] is not None and t["fn"] < 2])},
           "variants": []}
    V = [("기준가 돌파만", lambda t: True), ("지난 실적 점수 2점↑ (지금 방식)", lambda t: (t["fp"] or 0) >= 2), ("컨센서스 점수 2점↑", lambda t: (t["cs"] or 0) >= 2), ("컨센서스 점수 3점", lambda t: t["cs"] == 3),
         ("컨센서스 점수 0~1점 (반대 확인)", lambda t: has(t) and t["cs"] <= 1), ("컨센서스 없음만", lambda t: not has(t)),
         ("컨센서스 2점↑ 또는 (컨센서스 없음 + 지난 실적 2점↑)", lambda t: (t["cs"] or 0) >= 2 or (not has(t) and (t["fp"] or 0) >= 2)),
         ("③ 1개월 상향만", lambda t: t.get("c_up1") is True), ("다음 분기 실제 2점↑ (최대치)", lambda t: (t["fn"] or 0) >= 2)]
    for name, f in V:
        for tag, g in (("", lambda t: True), (" + 코스피 20일선 위", lambda t: t["market_ok"])):
            c = [t for t in cand if f(t) and g(t)]
            rr = sorted(account(c, days, "random", seed=k)["total_ret_pct"] for k in range(30))
            v = account(c, days, "rs"); v.pop("curve", None); v.pop("by_year", None)
            out["variants"].append({"name": name + tag, "signals": len(c), "per_signal": st(c), **v, "random_total_ret_pct": {"min": rr[0], "median": rr[15], "max": rr[-1]}})
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / "long_cons.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {k: out[k] for k in ("made_at", "signals", "coverage", "by_score", "seconds")}


def run_ia(years=10, with_delisted=True):
    """업종 동반 상승(인더스트리 액션)을 어느 묶음으로 볼 것인가 + 거래량 문턱 (2026-11-24 사용자 요청, 비교 자료).
    삼성전자·SK하이닉스의 세부 업종 '반도체(메모리·대형)'은 4종목뿐이라 나머지 3종목 중 2종목이 +2% 올라야 '동반 상승'이 된다 → 반도체 전체가 오르는 날에도 '나 홀로'로 탈락.
    거래량·업종 조건 없이 기준가 돌파를 모두 모아, 업종 판정을 세부 업종 / 넓은 업종(wi26) / 둘 중 하나 / 없음으로, 거래량을 1.5배 / 대형주만 완화로 나눠 본다."""
    import dart_fin_hist as F
    t0 = time.time()
    cf = CACHE / f"long_cand_ia{_sfx(years)}.json"
    if cf.exists() and time.time() - cf.stat().st_mtime < 3 * 86400:
        o = json.loads(cf.read_text()); cand, days, uni = o["cand"], o["days"], o["uni"]
    else:
        old = S.RULES["breakout_vol"]
        S.RULES["breakout_vol"] = 0
        try:
            cand, days, uni = run(years, None, with_delisted, portfolio=True, loose_ia=True)
        finally:
            S.RULES["breakout_vol"] = old
        cf.write_text(json.dumps({"cand": cand, "days": days, "uni": uni}, ensure_ascii=False))
    cand = [t for t in cand if t["kind"] == "돌파"]
    print(f"기준가 돌파(거래량·업종 조건 없음) {len(cand)}건 · 실적 받기 시작", flush=True)
    F.fetch(F.needs([(t["code"], t["date"]) for t in cand]), log=lambda m: print(m, flush=True))
    for t in cand:
        sc = F.score_at(t["code"], t["date"])
        t["fp"] = sc["pts"] if sc else None
    st = lambda ts: {k: B.stats([{**t, "took": bool(t["be"]), "days": 0} for t in ts if t["exit"]]).get(k) for k in ("n", "win_rate", "avg_r", "payoff")}  # noqa: E731
    vr = lambda t: t["vol_ratio"] or 0  # noqa: E731
    big = lambda t: (t["cap_eok"] or 0) >= 50000  # noqa: E731
    fine = lambda t: t["ia"] == "동반 상승"  # noqa: E731
    wide = lambda t: t.get("ia_wide") == "동반 상승"  # noqa: E731
    IA = [("세부 업종 (지금)", fine), ("넓은 업종", wide), ("세부 또는 넓은 업종", lambda t: fine(t) or wide(t)),
          ("세부 업종, 단 8종목 미만이면 넓은 업종", lambda t: fine(t) if (t.get("ia_peers") or 0) >= 7 else wide(t)), ("업종 조건 없음", lambda t: True)]
    VOL = [("거래량 1.5배", lambda t: vr(t) >= 1.5), ("대형주만 1.0배", lambda t: vr(t) >= (1.0 if big(t) else 1.5))]
    ok = lambda t: (t["fp"] or 0) >= 2 and t["market_ok"]  # noqa: E731
    LEAD = {"005930": "삼성전자", "000660": "SK하이닉스", "009150": "삼성전기"}
    two = (datetime.strptime(days[-1], "%Y%m%d") - timedelta(days=730)).strftime("%Y%m%d")
    V15 = [t for t in cand if vr(t) >= 1.5]
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "years": years, "period": [days[0], days[-1]], "universe": uni, "define": run_ia.__doc__.strip(),
           "by_ia": {"세부 동반 + 넓은 동반": st([t for t in V15 if fine(t) and wide(t)]), "세부만 동반": st([t for t in V15 if fine(t) and not wide(t)]),
                     "넓은 업종만 동반": st([t for t in V15 if not fine(t) and wide(t)]), "둘 다 아님": st([t for t in V15 if not fine(t) and not wide(t)])},
           "by_ia_big": {"세부 동반": st([t for t in V15 if big(t) and fine(t)]), "넓은 업종만 동반": st([t for t in V15 if big(t) and not fine(t) and wide(t)]),
                         "둘 다 아님": st([t for t in V15 if big(t) and not fine(t) and not wide(t)])},
           "variants": []}
    for vn, vf in VOL:
        for an, af in IA:
            for tag, g in (("", lambda t: True), (" + 펀더 2점↑ + 코스피 20일선 위", ok)):
                c = [t for t in cand if vf(t) and af(t) and g(t)]
                rr = sorted(account(c, days, "random", seed=k)["total_ret_pct"] for k in range(30))
                v = account(c, days, "rs"); v.pop("curve", None); v.pop("by_year", None)
                lead = {n: [f"{t['date']} {t['r']:+.1f}R" for t in c if t["code"] == code and t["date"] >= two] for code, n in LEAD.items()}
                out["variants"].append({"name": f"{vn} · 업종: {an}{tag}", "signals": len(c), "per_signal": st(c), **v, "random_total_ret_pct": {"min": rr[0], "median": rr[15], "max": rr[-1]},
                                        "leaders_2y": {n: len(x) for n, x in lead.items()}, "leaders_2y_list": lead})
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / f"long_ia{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {k: out[k] for k in ("made_at", "by_ia", "seconds")}

def run_leader(years=10, with_delisted=True, limit=None):
    """업종 대장주 종가 매수 (2026-12-07 사용자 요청, 비교 자료 — 매매 규칙을 바꾸지 않는다).
    매일 ① 전 종목(ETF·우선주·스팩 제외, 상장폐지 포함) 거래대금 상위 20 ∩ 상승률 상위 20 = 후보
    ② 후보 중 시총 2천억↑(주식 수 모르면 통과) + 그 업종이 '동반 상승'(screener.IA_RULE, 업종 = sector_map custom → 네이버 업종)
    ③ 후보가 있는 업종 가운데 그날 업종 중앙값이 가장 높은 업종 1개 → 그 업종 후보 중 거래대금 1위를 그날 종가에 산다.
    매도는 지금 규칙 그대로(backtest.simulate): −8% 손절 · 3R(+24%)에 절반 익절 + 손절가 본전 · 그 뒤 20일선 종가 이탈 시 나머지. 비용 왕복 0.23%.
    거래대금 = 종가 × 거래량(일봉에 거래대금이 없어 어림)."""
    import random
    import statistics as stt
    t0 = time.time()
    R = B.rules()
    data, shares, names = _load(years, limit, with_delisted)
    MIN = S.RULES["min_mcap_eok"]
    rows_of = {s["code"]: rows for s, rows in data}
    name_of = {s["code"]: s["name"] for s, _ in data}
    dead = {s["code"] for s, _ in data if s.get("delisted")}
    idx = {c: {r["date"]: i for i, r in enumerate(rows)} for c, rows in rows_of.items()}
    from sector_map import custom_map
    cmap = custom_map()
    ind_of = {s["code"]: (cmap.get(s["code"]) or "네이버:" + s["industry"]) for s, _ in data if s["code"] not in dead}
    by_ind = defaultdict(list)
    for c, g in ind_of.items():
        by_ind[g].append(c)
    import sector_etf
    bench = sector_etf.daily("KOSPI", "코스피", int(250 * (years + 1.3)))["rows"]
    bc = [r["close"] for r in bench]
    bench_ok = {bench[i]["date"]: bc[i] > sum(bc[i - 19:i + 1]) / 20 for i in range(19, len(bench))}
    last_day = max(rows[-1]["date"] for rows in rows_of.values())
    first = (datetime.strptime(last_day, "%Y%m%d") - timedelta(days=int(365 * years))).strftime("%Y%m%d")
    days = sorted({r["date"] for r in bench if r["date"] >= first})
    split = days[len(days) // 2]

    def cap(c, i):
        sh = shares.get(c)
        return sh * rows_of[c][i]["close"] / 1e8 if sh else None

    def ma(c, i, n):
        rows = rows_of[c]
        return sum(r["close"] for r in rows[i - n + 1:i + 1]) / n if i >= n - 1 else None

    def trade(c, i, d, tag, extra=None):
        rows = rows_of[c]
        sim = B.simulate(rows, i, R)
        if c in dead and not sim["exit"]:
            sim["exit"], sim["how"] = rows[-1]["date"], "상장폐지까지 보유"
        r = rows[i]
        rng = r["high"] - r["low"]
        m20, m60, m120 = ma(c, i, 20), ma(c, i, 60), ma(c, i, 120)
        return {"code": c, "stock": name_of[c], "date": d, "kind": tag, "rs": 0, **sim, "group": ind_of.get(c, "상장폐지"),
                "gain": round((r["close"] / rows[i - 1]["close"] - 1) * 100, 1), "tv_eok": round(r["close"] * r["volume"] / 1e8),
                "cap_eok": round(cap(c, i)) if cap(c, i) else None, "clv": round((r["close"] - r["low"]) / rng, 2) if rng else 1.0,
                "align": bool(m120 and r["close"] > m20 > m60 > m120), "market_ok": bench_ok.get(d),
                "next_open": round((rows[i + 1]["open"] / r["close"] - 1) * 100, 2) if i + 1 < len(rows) else None,
                "next_high": round((rows[i + 1]["high"] / r["close"] - 1) * 100, 2) if i + 1 < len(rows) else None,
                **{f"f{k}": round((rows[i + k]["close"] / r["close"] - 1) * 100, 2) for k in (1, 2, 3) if i + k < len(rows)}, **(extra or {})}

    rnd = random.Random(7)
    A, Bst, C, Dr, E = [], [], [], [], []
    for d in days:
        snap = []
        for c, ix in idx.items():
            i = ix.get(d)
            if i is None or i < 1:
                continue
            r, p = rows_of[c][i], rows_of[c][i - 1]
            if not p["close"] or not r["volume"]:
                continue
            snap.append((c, i, r["close"] * r["volume"], r["close"] / p["close"] - 1))
        if len(snap) < 100:
            continue
        top_v = sorted(snap, key=lambda x: -x[2])[:20]
        top_g = {x[0] for x in sorted(snap, key=lambda x: -x[3])[:20]}
        inter = [x for x in top_v if x[0] in top_g]                       # 거래대금 순서 유지
        at = {x[0]: x for x in snap}
        sec = {}                                                          # 업종 → (판정, 중앙값%) — 시총 2천억↑ 종목 모두로

        def sector(g):
            if g not in sec:
                xs = [at[c][3] for c in by_ind[g] if c in at and (cap(c, at[c][1]) or 0) >= MIN]
                lab, _, med = S.industry_action(xs)
                sec[g] = (lab, med, xs)
            return sec[g]

        def ia_excl(c):                                                    # 지금 규칙처럼 자기를 뺀 같은 업종으로 판정
            g = ind_of[c]
            xs = [at[o][3] for o in by_ind[g] if o != c and o in at and (cap(o, at[o][1]) or 0) >= MIN]
            return S.industry_action(xs)[0] == "동반 상승"
        big = [x for x in inter if (cap(x[0], x[1]) is None or cap(x[0], x[1]) >= MIN)]
        if big:
            x = big[0]
            C.append(trade(x[0], x[1], d, "업종 조건 없이 교집합 거래대금 1위"))
        ok = [x for x in big if x[0] in ind_of and ia_excl(x[0])]
        if ok:
            best_g = max({ind_of[x[0]] for x in ok}, key=lambda g: sector(g)[1] or -99)
            x = next(x for x in ok if ind_of[x[0]] == best_g)
            A.append(trade(x[0], x[1], d, "대장", {"sec_med": sector(best_g)[1], "n_cand": len(ok)}))
            others = [at[c] for c in by_ind[best_g] if c != x[0] and c in at and at[c][3] >= 0.02 and at[c][2] >= 1e10 and (cap(c, at[c][1]) or 0) >= MIN]
            if others:
                o = rnd.choice(others)
                Dr.append(trade(o[0], o[1], d, "같은 업종 다른 종목(무작위)"))
        # 그날 가장 센 업종(엄격): 동반 상승 업종 중 중앙값 1위 — 후보가 그 업종에 없으면 그날은 안 삼
        passing = [g for g in by_ind if sector(g)[0] == "동반 상승"]
        if passing:
            top = max(passing, key=lambda g: sector(g)[1])
            x = next((x for x in ok if ind_of[x[0]] == top), None)
            if x:
                Bst.append(trade(x[0], x[1], d, "대장(최강 업종 엄격)"))
            mem = [at[c] for c in by_ind[top] if c in at and at[c][3] >= 0.02 and (cap(c, at[c][1]) or 0) >= MIN]
            if mem:
                y = max(mem, key=lambda z: z[2])
                E.append(trade(y[0], y[1], d, "최강 업종 거래대금 1위(+2%↑, 교집합 조건 없음)"))

    def st(ts):
        cl = [t for t in ts if t["exit"]]
        o = B.stats(cl)
        if cl:
            o["first_half"] = {k: B.stats([t for t in cl if t["date"] < split]).get(k) for k in ("n", "win_rate", "avg_r", "profit_factor")}
            o["second_half"] = {k: B.stats([t for t in cl if t["date"] >= split]).get(k) for k in ("n", "win_rate", "avg_r", "profit_factor")}
            no = [t["next_open"] for t in cl if t["next_open"] is not None]
            o["next_open_avg_pct"] = round(stt.mean(no), 2) if no else None
            fw = {}                                                       # 산 날 종가 대비 1·2·3일 뒤 종가 등락(%) — 손절·익절과 상관없이 그냥 들고 있었다면
            for k, key in (("시가(다음 날)", "next_open"), ("고가(다음 날)", "next_high"), ("1일 뒤", "f1"), ("2일 뒤", "f2"), ("3일 뒤", "f3")):
                xs = [t[key] for t in cl if t.get(key) is not None]
                if xs:
                    fw[k] = {"avg": round(stt.mean(xs), 2), "median": round(stt.median(xs), 2), "up_pct": round(sum(1 for x in xs if x > 0) / len(xs) * 100, 1),
                             "le_m5_pct": round(sum(1 for x in xs if x <= -5) / len(xs) * 100, 1), "ge_p5_pct": round(sum(1 for x in xs if x >= 5) / len(xs) * 100, 1)}
            o["forward"] = fw
            o["stop_first_day_pct"] = round(sum(1 for t in cl if t["how"] == "손절" and t["days"] == 1) / len(cl) * 100, 1)
        return o

    def acct(ts):
        v = account(ts, days, "rs")
        by_year = v.pop("by_year", None); v.pop("curve", None)
        return v, by_year
    lim = lambda t: t["gain"] < 29.5  # noqa: E731
    VAR = [("① 기본안: 대장주 (교집합 · 동반 상승 업종 중 중앙값 1위 · 거래대금 우선)", A, None),
           ("② ① + 상한가(+29.5%↑) 제외", A, lim),
           ("③ ① + 코스피 20일선 위", A, lambda t: t["market_ok"]),
           ("④ ① + 종가가 그날 범위 위쪽 25% 안", A, lambda t: t["clv"] >= 0.75),
           ("⑤ ① + 대장주 정배열(종가 > 20 > 60 > 120일선)", A, lambda t: t["align"]),
           ("⑥ ① + 상한가 제외 + 코스피 20일선 위 + 정배열", A, lambda t: lim(t) and t["market_ok"] and t["align"]),
           ("비교 ⓐ 그날 최강 업종(엄격)의 대장주만", Bst, None),
           ("비교 ⓑ 업종 조건 없이 교집합 거래대금 1위", C, None),
           ("비교 ⓒ 같은 업종 다른 종목 무작위 1개(+2%↑·거래대금 100억↑)", Dr, None),
           ("비교 ⓓ 최강 업종 거래대금 1위(+2%↑, 교집합 조건 없음)", E, None)]
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "years": years, "period": [days[0], days[-1]], "split": split,
           "universe": {"all": len(data), "delisted": len(dead)}, "define": run_leader.__doc__.strip(),
           "limits": ["업종 분류는 지금 기준 · 상장폐지 종목은 업종이 없어 ①·ⓐ 후보에서 빠짐(ⓑ에는 들어감)", "거래대금 = 종가 × 거래량 어림 · 순위는 상장폐지 포함 전 종목(시총 무관)",
                      "일봉만 · 신호일 종가 진입(실제 15:20 근처 가격과 다름, 상한가 종가는 사기 어려움) · 같은 날 손절·3R 둘 다 닿으면 손절", "슬리피지 없음 · 수수료·세금 왕복 0.23%",
                      "per_signal = 신호를 모두 샀다고 본 성적(같은 종목 연속 신호도 셈) · account = 계좌 하나(종목당 위험 2%, 동시 위험 6% = 3종목, 같은 종목 중복 안 삼)"],
           "variants": []}
    ref = DATA / "backtest" / "long_ia_10y.json"
    if ref.exists():
        v0 = json.loads(ref.read_text())["variants"][0]
        out["reference_breakout"] = {"name": "지금 규칙(기준가 돌파) — long_ia_10y.json(2026-11-24 계산)에서 옮김", "per_signal": v0["per_signal"],
                                     **{k: v0.get(k) for k in ("cagr_pct", "max_dd_pct", "total_ret_pct", "taken")}}
    for nm, src, f in VAR:
        ts = [t for t in src if f is None or f(t)]
        a, by_year = acct(ts)
        row = {"name": nm, "signals": len(ts), "per_signal": st(ts), "account": a}
        if nm.startswith("①"):
            row["by_year"] = by_year
            row["by_group"] = dict(Counter(t["group"] for t in ts).most_common(12))
            row["recent"] = [{k: t[k] for k in ("date", "stock", "group", "gain", "tv_eok", "r", "how")} for t in ts[-15:]]
        out["variants"].append(row)
    (CACHE / f"leader_sig{_sfx(years)}.json").write_text(json.dumps(A, ensure_ascii=False))          # 다음 날 매도 시험(--leader-exit) 재료
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / f"long_leader{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"period": out["period"], "variants": [{"name": v["name"], "n": v["signals"], **{k: v["per_signal"].get(k) for k in ("win_rate", "avg_r", "profit_factor", "max_dd_r")},
                                                   "cagr": v["account"].get("cagr_pct"), "mdd": v["account"].get("max_dd_pct")} for v in out["variants"]], "seconds": out["seconds"]}


def _yahoo_bars(code, market, interval):
    """야후 장중 봉(60m = 약 3년, 5m = 60일) → {날짜: [(시각, 시, 고, 저, 종)]}. 하루 한 번 캐시."""
    sfx = {"KOSPI": ".KS", "KOSDAQ": ".KQ"}.get(market)
    if not sfx:
        return {}
    rng = {"60m": "730d", "5m": "60d"}[interval]
    path = CACHE / f"yahoo_{interval}" / f"{code}.json"
    today = datetime.now(KST).strftime("%Y%m%d")
    if path.exists():
        d = json.loads(path.read_text())
        if d.get("day") == today:
            return d["bars"]
    bars = defaultdict(list)
    try:
        raw = json.loads(http_get(f"https://query1.finance.yahoo.com/v8/finance/chart/{code}{sfx}", {"interval": interval, "range": rng},
                                  headers={"User-Agent": "Mozilla/5.0"}))
        r = raw["chart"]["result"][0]
        q = r["indicators"]["quote"][0]
        for k, t in enumerate(r.get("timestamp") or []):
            dt = datetime.fromtimestamp(t, KST)
            o, h, l, c = q["open"][k], q["high"][k], q["low"][k], q["close"][k]
            if None in (o, h, l, c) or not (q["volume"][k] or 0):
                continue
            bars[dt.strftime("%Y%m%d")].append((dt.strftime("%H%M"), o, h, l, c))
    except Exception:
        return {}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"day": today, "bars": bars}))
    return bars


def _sell_next_day(entry, day, bars, tp=None, sl=None, until="close", gap=None, trail=None, optimistic=False):
    """종가 진입 → 다음 날 안에 정리. day = 다음 날 일봉(네이버), bars = 그날 장중 봉(시각 순, 없으면 일봉 하나로 대신).
    tp/sl = 익절/손절 %, until = '1000'·'1100'(그 시각 봉이 끝날 때 가격에 매도) 또는 'close'(종가), gap = 시가가 이 % 아래면 시가에 매도,
    trail = 그날 고점에서 이 %만큼 밀리면 매도(5분봉용). 한 봉 안에서 손절·익절이 다 닿으면 손절로 본다(optimistic=True면 익절)."""
    o = day["open"]
    stop = entry * (1 - sl / 100) if sl else None
    tgt = entry * (1 + tp / 100) if tp else None
    if gap is not None and o <= entry * (1 + gap / 100):
        return o, "시가(약하게 열림)"
    if stop and o <= stop:
        return o, "시가 손절"
    if tgt and o >= tgt:
        return o, "시가 익절"
    peak = o
    use = [b for b in bars if until == "close" or b[0] < until]
    for _, bo, bh, bl, bc in use:
        hs = stop and bl <= stop
        ht = tgt and bh >= tgt
        tr = trail and bl <= peak * (1 - trail / 100)
        if hs and ht:
            return (tgt, "익절") if optimistic else (stop, "손절")
        if hs:
            return stop, "손절"
        if tr and not ht:
            return max(bl, peak * (1 - trail / 100)), "고점 대비 밀림"
        if ht:
            return tgt, "익절"
        peak = max(peak, bh)
    if until == "close" or not use:
        return day["close"], "종가"
    return use[-1][4], f"{until[:2]}시"


def run_leader_exit(years=10):
    """대장주 종가 매수 → 다음 날 정리 규칙 비교 (2026-12-07 사용자 요청, 비교 자료 · 부록 전략 후보 — 매매 규칙을 바꾸지 않는다).
    매수 = run_leader의 대장주(거래대금 상위 20 ∩ 상승률 상위 20 · 동반 상승 업종 중 중앙값 1위 · 거래대금 우선) 중
    기본: 상한가(+29.5%↑) 제외 + 종가가 그날 범위 위쪽 25% 안. 매도 = 다음 날 안에 끝냄(시가 / 익절·손절 / 시각 / 약하게 열리면 시가 / 고점 대비 밀림).
    ① 60분봉(야후, 약 3년) — 손절·익절 순서를 1시간 단위로 가림 ② 10년 일봉 — 순서 모름(손절 먼저로 계산) ③ 5분봉(60일) — 고점 대비 밀림 점검.
    비용 왕복 0.23% 반영(슬리피지는 따로 −0.2%p 줄도 표시)."""
    import statistics as stt
    t0 = time.time()
    sf = CACHE / f"leader_sig{_sfx(years)}.json"
    if not sf.exists():
        run_leader(years)
    sig = json.loads(sf.read_text())
    cost = B.rules()["cost"]
    mk = {s["code"]: s["market"] for s in load_universe()["stocks"]}
    lim = lambda t: t["gain"] < 29.5  # noqa: E731
    SETS = {"기본(상한가 제외 + 종가가 고가 근처)": lambda t: lim(t) and t["clv"] >= 0.75,
            "참고: 상한가 포함 + 종가가 고가 근처": lambda t: t["clv"] >= 0.75,
            "참고: 조건 없음(대장주 전부)": lambda t: True}
    daily = {}
    for c in {t["code"] for t in sig}:
        rows = fetch(c, years)
        daily[c] = (rows, {r["date"]: i for i, r in enumerate(rows)})

    def nxt(t):
        rows, ix = daily[t["code"]]
        i = ix.get(t["date"])
        return (rows[i]["close"], rows[i + 1]) if i is not None and i + 1 < len(rows) else (None, None)

    RULES = [("A 다음 날 시가 매도", {"until": "open"})]
    for u in ("1000", "1100", "close"):
        RULES.append((f"C {u[:2] + '시' if u != 'close' else '종가'} 매도(익절·손절 없음)", {"until": u}))
    for tp in (3, 5, 7):
        for sl in (2, 3, 4):
            for u in ("1000", "1100", "close"):
                nm = f"B 익절 +{tp}% · 손절 −{sl}% · 못 닿으면 {u[:2] + '시' if u != 'close' else '종가'}"
                RULES.append((nm, {"tp": tp, "sl": sl, "until": u}))
                RULES.append(("D " + nm[2:] + " · 시가 −2% 아래면 시가", {"tp": tp, "sl": sl, "until": u, "gap": -2}))

    def run_rule(ts, kw, bars_of, optimistic=False):
        out = []
        for t in ts:
            entry, day = nxt(t)
            if not day:
                continue
            bars = bars_of(t, day)
            if bars is None:
                continue
            if kw.get("until") == "open":
                px, how = day["open"], "시가"
            else:
                px, how = _sell_next_day(entry, day, bars, optimistic=optimistic, **kw)
            out.append({"date": t["date"], "ret": (px / entry - 1) * 100 - cost * 100, "how": how, "high": (day["high"] / entry - 1) * 100})
        return out

    def summ(rs, years_span):
        if not rs:
            return {"n": 0}
        x = [r["ret"] for r in rs]
        eq, peak, mdd = 1.0, 1.0, 0.0
        for v in x:
            eq *= 1 + v / 100; peak = max(peak, eq); mdd = min(mdd, eq / peak - 1)
        wins = [v for v in x if v > 0]
        loss = [v for v in x if v <= 0]
        hi = stt.mean(r["high"] for r in rs)
        by_y = defaultdict(list)
        for r in rs:
            by_y[r["date"][:4]].append(r["ret"])
        return {"n": len(x), "avg_pct": round(stt.mean(x), 2), "median_pct": round(stt.median(x), 2), "win_rate": round(len(wins) / len(x) * 100, 1),
                "avg_win": round(stt.mean(wins), 2) if wins else 0, "avg_loss": round(stt.mean(loss), 2) if loss else 0,
                "avg_with_slip_0_2": round(stt.mean(x) - 0.2, 2), "capture_of_high_pct": round(stt.mean(x) / hi * 100, 1) if hi > 0 else None,
                "all_in_total_pct": round((eq - 1) * 100, 1), "all_in_cagr_pct": round((eq ** (1 / max(0.5, years_span)) - 1) * 100, 1), "all_in_mdd_pct": round(mdd * 100, 1),
                "how": dict(Counter(r["how"] for r in rs)), "by_year_avg": {y: [len(v), round(stt.mean(v), 2)] for y, v in sorted(by_y.items())}}

    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "define": run_leader_exit.__doc__.strip(),
           "limits": ["매수는 신호일 네이버 종가(실제 15:20~15:30 체결값과 다름)", "야후 장중 봉은 상장폐지 종목이 없음(생존 편향) · 봉 값은 그날 네이버 종가에 맞춰 비율 보정",
                      "한 봉 안의 순서는 모름 → 손절·익절이 다 닿으면 손절(보수적) · 10년 일봉은 하루가 한 봉", "all_in = 부록 계좌 전액으로 매번 한 종목(하루 1건) 복리",
                      "규칙을 많이 비교했으므로 1등 숫자는 실제보다 좋게 나온다 — 주변 숫자도 고르게 좋은지 볼 것"]}
    # ① 60분봉
    print("60분봉 받는 중", flush=True)
    h60 = {}
    first60 = None
    for c in sorted({t["code"] for t in sig if t["date"] >= "20231201"}):
        h60[c] = _yahoo_bars(c, mk.get(c), "60m")
        time.sleep(0.05)
        if h60[c]:
            d0 = min(h60[c])
            first60 = d0 if first60 is None or d0 < first60 else first60

    def bars60(t, day):
        b = h60.get(t["code"], {}).get(day["date"])
        if not b:
            return None
        k = day["close"] / b[-1][4] if b[-1][4] else 1
        return [(hh, o * k, h * k, l * k, c * k) for hh, o, h, l, c in sorted(b)]
    span60 = None
    out["hourly"] = {"from": first60, "sets": {}}
    for sn, sf_ in SETS.items():
        ts = [t for t in sig if sf_(t) and first60 and t["date"] >= first60]
        rows = {}
        # 다음 날 고가가 나온 시각
        when = Counter()
        for t in ts:
            entry, day = nxt(t)
            b = bars60(t, day) if day else None
            if b:
                when[max(b, key=lambda z: z[2])[0][:2] + "시"] += 1
        res = []
        for nm, kw in RULES:
            rs = run_rule(ts, kw, bars60)
            if span60 is None and rs:
                span60 = (datetime.strptime(rs[-1]["date"], "%Y%m%d") - datetime.strptime(rs[0]["date"], "%Y%m%d")).days / 365
            res.append({"rule": nm, **summ(rs, span60 or 1)})
        res.sort(key=lambda r: -(r.get("avg_pct") or -99))
        out["hourly"]["sets"][sn] = {"signals": len(ts), "high_hour": dict(sorted(when.items())), "rules": res}
    # ② 10년 일봉 (하루 = 한 봉, 시각 매도 불가 → 종가만)
    dayrules = [(nm, kw) for nm, kw in RULES if kw.get("until") in ("open", "close")]
    out["daily_10y"] = {}
    for sn, sf_ in SETS.items():
        ts = [t for t in sig if sf_(t)]
        span = 10
        split = sorted(t["date"] for t in ts)[len(ts) // 2] if ts else ""
        res = []
        for nm, kw in dayrules:
            rs = run_rule(ts, kw, lambda t, day: [("0900", day["open"], day["high"], day["low"], day["close"])])
            ro = run_rule(ts, kw, lambda t, day: [("0900", day["open"], day["high"], day["low"], day["close"])], optimistic=True)
            sm = summ(rs, span)
            sm["optimistic_avg_pct"] = summ(ro, span).get("avg_pct")
            sm["first_half_avg"] = round(stt.mean([r["ret"] for r in rs if r["date"] < split]), 2) if rs else None
            sm["second_half_avg"] = round(stt.mean([r["ret"] for r in rs if r["date"] >= split]), 2) if rs else None
            res.append({"rule": nm, **sm})
        res.sort(key=lambda r: -(r.get("avg_pct") or -99))
        out["daily_10y"][sn] = {"signals": len(ts), "split": split, "rules": res}
    # ③ 5분봉 (최근 60일)
    print("5분봉 받는 중", flush=True)
    recent = [t for t in sig if t["date"] >= (datetime.now(KST) - timedelta(days=88)).strftime("%Y%m%d")]
    m5 = {c: _yahoo_bars(c, mk.get(c), "5m") for c in {t["code"] for t in recent}}

    def bars5(t, day):
        b = m5.get(t["code"], {}).get(day["date"])
        if not b:
            return None
        k = day["close"] / b[-1][4] if b[-1][4] else 1
        return [(hh, o * k, h * k, l * k, c * k) for hh, o, h, l, c in sorted(b)]
    R5 = [("A 다음 날 시가 매도", {"until": "open"}), ("C 종가 매도", {"until": "close"}), ("C 10시 매도", {"until": "1000"})]
    for tr in (2, 3, 4):
        R5.append((f"E 고점 대비 −{tr}% 밀리면 매도 · 손절 −3% · 아니면 종가", {"trail": tr, "sl": 3, "until": "close"}))
    for tp, sl in ((3, 2), (3, 3), (5, 3), (5, 4), (7, 4)):
        R5.append((f"B 익절 +{tp}% · 손절 −{sl}% · 못 닿으면 종가", {"tp": tp, "sl": sl, "until": "close"}))
    out["min5_60d"] = {}
    for sn, sf_ in list(SETS.items())[:2]:
        ts = [t for t in recent if sf_(t)]
        res = [{"rule": nm, **summ(run_rule(ts, kw, bars5), 0.25)} for nm, kw in R5]
        out["min5_60d"][sn] = {"signals": len(ts), "rules": res}
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / f"long_leader_exit{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    top = lambda L: [{k: r.get(k) for k in ("rule", "n", "avg_pct", "median_pct", "win_rate", "all_in_mdd_pct")} for r in L[:6]]  # noqa: E731
    return {"hourly_main": top(out["hourly"]["sets"][list(SETS)[0]]["rules"]), "daily_main": top(out["daily_10y"][list(SETS)[0]]["rules"]), "seconds": out["seconds"]}


def _flow_P(code, adj_rows, shares_now, days):
    """종목의 날짜별 수급 오실레이터 위치 P (flow_osc.py와 같은 식: (외국인+기관 순매수 ÷ 상장주식수) 6일−22일 평균 → 3일 평활 → 최근 60개 중 위치).
    과거 순매수 수량은 그때 기준(수정 전)이라 '수정 종가 ÷ 그때 종가'로 지금 주식 수 기준에 맞춘다(액면분할 보정, 유상증자는 못 맞춤)."""
    import flow_osc as FO
    path = CACHE / "flows_long" / f"{code}.json"
    today = datetime.now(KST).strftime("%Y%m%d")
    rows = None
    if path.exists():
        d = json.loads(path.read_text())
        if d.get("day", "") >= (datetime.now(KST) - timedelta(days=5)).strftime("%Y%m%d") and d.get("days", 0) >= days:
            rows = d["rows"]
    if rows is None:
        rows = sorted(FO.fetch_trend(code, days), key=lambda r: r["d"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"day": today, "days": days, "rows": rows}))
    adj = {r["date"]: r["close"] for r in adj_rows}
    ratio, dates = [], []
    for r in rows:
        a = adj.get(r["d"])
        if not a or not r["c"] or not shares_now:
            continue
        ratio.append((r["f"] + r["i"]) * (r["c"] / a) / shares_now)
        dates.append(r["d"])
    sm = FO._sma
    raw = [None if x is None or y is None else x - y for x, y in zip(sm(ratio, FO.SHORT), sm(ratio, FO.LONG))]
    osc = sm(raw, FO.SMOOTH)
    P = {}
    hist = []
    for d, x in zip(dates, osc):
        if x is None:
            continue
        hist.append(x)
        w = hist[-FO.WINDOW:]
        if len(w) >= FO.WINDOW:
            P[d] = round(sum(1 for y in w if y <= x) / len(w) * 100, 1)
    return P


def run_flow(years=10, flow_years=5):
    """수급 오실레이터 '빈집 진입 · 찬집 익절' 검증 (2026-12-07 사용자 요청, 비교 자료 — flow_osc는 표시만, 매매 규칙을 바꾸지 않는다).
    빈집 = P ≤ 10 (최근 60개 중 가장 비어 있는 쪽), 찬집 = P ≥ 90. 대상 = 지금 시총 2천억↑ 개별 종목(상장폐지 종목은 수급 자료가 없어 빠짐 → 생존 편향).
    ① 사건 분석: P 구간별로 그 뒤 5·10·20·60일 수익률을 '같은 날 전체 대상 평균' 대비 초과 수익으로 비교(추세 위/아래 나눠서)
    ② 단독 전략: 상승 추세(종가 > 20 > 60 > 120일선)에서 빈집에 들어온 날 종가 매수 → 찬집이면 매도(손절 −8%, 최대 60일) vs 같은 추세의 아무 날 매수
    ③ 지금 돌파 규칙(10년 계산의 돌파 신호 중 수급 자료가 있는 기간): 산 날 P별 성적 + 3R 뒤 나머지를 찬집에서 파는 것과 지금(20일선) 비교.
    비용 왕복 0.23%."""
    import statistics as stt
    t0 = time.time()
    R = B.rules()
    cost = R["cost"]
    uni = [s for s in load_universe()["stocks"] if not B.is_etf(s["name"]) and s.get("market") in ("KOSPI", "KOSDAQ") and s["market_cap_eok"] >= S.RULES["min_mcap_eok"]]
    days_need = int(250 * flow_years) + 120
    print(f"대상 {len(uni)}종목 · 수급 {days_need}일씩 받는 중", flush=True)

    def one(s):
        rows = fetch(s["code"], years)
        if len(rows) < 300:
            return None
        sh = s["market_cap_eok"] * 1e8 / rows[-1]["close"]
        try:
            P = _flow_P(s["code"], rows, sh, days_need)
        except Exception:
            return None
        return s, rows, P
    with ThreadPoolExecutor(6) as ex:
        data = [x for x in ex.map(one, uni) if x and x[2]]
    print(f"수급 계산 {len(data)}종목 · {round(time.time() - t0)}초", flush=True)
    H = (5, 10, 20, 60)
    # 같은 날 전체 평균 (초과 수익의 기준)
    fsum = defaultdict(lambda: [0.0] * len(H)); fcnt = defaultdict(lambda: [0] * len(H))
    per = []
    for s, rows, P in data:
        c = [r["close"] for r in rows]
        for i in range(120, len(rows)):
            d = rows[i]["date"]
            if d not in P:
                continue
            fw = [(c[i + h] / c[i] - 1) * 100 if i + h < len(rows) else None for h in H]
            for k, x in enumerate(fw):
                if x is not None:
                    fsum[d][k] += x; fcnt[d][k] += 1
            m20, m60, m120 = sum(c[i - 19:i + 1]) / 20, sum(c[i - 59:i + 1]) / 60, sum(c[i - 119:i + 1]) / 120
            prevP = P.get(rows[i - 1]["date"])
            per.append((d, P[d], prevP, c[i] > m20 > m60 > m120, c[i] < m60, fw))
    base = {d: [fsum[d][k] / fcnt[d][k] if fcnt[d][k] else None for k in range(len(H))] for d in fsum}

    def bucket(p):
        return "빈집 0~10" if p <= 10 else "10~30" if p <= 30 else "30~70" if p <= 70 else "70~90" if p < 90 else "찬집 90~100"

    def ev(items):
        out = {}
        for k, h in enumerate(H):
            xs = [it[5][k] - base[it[0]][k] for it in items if it[5][k] is not None and base[it[0]][k] is not None]
            raw = [it[5][k] for it in items if it[5][k] is not None]
            if xs:
                out[f"{h}일"] = {"n": len(xs), "excess_avg": round(stt.mean(xs), 2), "excess_median": round(stt.median(xs), 2),
                                "raw_avg": round(stt.mean(raw), 2), "beat_pct": round(sum(1 for x in xs if x > 0) / len(xs) * 100, 1)}
        return out
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "define": run_flow.__doc__.strip(), "universe": len(data),
           "period": [min(x[0] for x in per), max(x[0] for x in per)] if per else None,
           "limits": ["지금 시총 2천억↑ 상장 종목만(상장폐지·작아진 종목 없음 → 생존 편향)", "과거 순매수 수량은 액면분할만 보정(유상증자·감자는 못 맞춤)",
                      "순매수는 네이버 투자자별 매매동향(장 마감 확정치, 비공식) · 신호일 종가 진입", "사건 분석의 날들은 서로 겹쳐(연속된 날) 건수만큼 독립적이지 않음"],
           "event": {}}
    for nm, f in (("전체", lambda it: True), ("상승 추세(종가>20>60>120일선)", lambda it: it[3]), ("하락 쪽(종가<60일선)", lambda it: it[4])):
        g = defaultdict(list)
        for it in per:
            if f(it):
                g[bucket(it[1])].append(it)
        out["event"][nm] = {b: ev(g[b]) for b in ("빈집 0~10", "10~30", "30~70", "70~90", "찬집 90~100") if g[b]}
        # 처음 들어온 날만 (어제는 밖, 오늘 안)
        out["event"][nm]["빈집에 처음 들어온 날"] = ev([it for it in per if f(it) and it[1] <= 10 and (it[2] or 100) > 10])
        out["event"][nm]["찬집에 처음 들어온 날"] = ev([it for it in per if f(it) and it[1] >= 90 and (it[2] or 0) < 90])

    # ② 단독 전략
    def strat(entry_ok, exit_rule, max_days=60):
        trades = []
        for s, rows, P in data:
            c = [r["close"] for r in rows]
            busy = -1
            for i in range(120, len(rows) - 1):
                d = rows[i]["date"]
                if i <= busy or d not in P:
                    continue
                m20, m60, m120 = sum(c[i - 19:i + 1]) / 20, sum(c[i - 59:i + 1]) / 60, sum(c[i - 119:i + 1]) / 120
                if not (c[i] > m20 > m60 > m120) or not entry_ok(P[d], P.get(rows[i - 1]["date"]), s["code"], d):
                    continue
                e = c[i]; stop = e * (1 - R["one_r"]); px = None
                for j in range(i + 1, min(len(rows), i + 1 + max_days)):
                    r = rows[j]
                    if r["low"] <= stop:
                        px, how = min(r["open"], stop), "손절"; break
                    if exit_rule(P.get(r["date"]), c, j):
                        px, how = r["close"], "찬집" if exit_rule.__name__ == "full" else "규칙"; break
                if px is None:
                    if j >= len(rows) - 1 and j - i < max_days:
                        break                                        # 아직 끝나지 않은 거래는 뺌
                    px, how = rows[j]["close"], f"{max_days}일"
                ret = (px / e - 1) * 100 - cost * 100
                trades.append({"date": d, "ret": ret, "r": ret / (R["one_r"] * 100), "days": j - i, "how": how})
                busy = j
        return trades

    def tstat(ts):
        if not ts:
            return {"n": 0}
        x = [t["ret"] for t in ts]
        rr = [t["r"] for t in ts]
        split = sorted(t["date"] for t in ts)[len(ts) // 2]
        return {"n": len(ts), "avg_pct": round(stt.mean(x), 2), "median_pct": round(stt.median(x), 2), "win_rate": round(sum(1 for v in x if v > 0) / len(x) * 100, 1),
                "avg_r": round(stt.mean(rr), 2), "avg_days": round(stt.mean(t["days"] for t in ts), 1), "pct_per_day": round(stt.mean(x) / max(1, stt.mean(t["days"] for t in ts)), 3),
                "how": dict(Counter(t["how"] for t in ts)),
                "first_half_avg": round(stt.mean([t["ret"] for t in ts if t["date"] < split]), 2), "second_half_avg": round(stt.mean([t["ret"] for t in ts if t["date"] >= split]), 2)}
    import random
    rnd = random.Random(11)

    def full(p, c, j):
        return p is not None and p >= 90
    def ma20(p, c, j):
        return c[j] < sum(c[j - 19:j + 1]) / 20
    def full80(p, c, j):
        return p is not None and p >= 80
    hold20 = lambda p, c, j: False  # noqa: E731
    first_empty = lambda p, q, code, d: p <= 10 and (q or 100) > 10  # noqa: E731
    any_day = lambda p, q, code, d: rnd.random() < 0.08  # noqa: E731
    full80.__name__ = "full"
    out["standalone"] = {
        "빈집 진입 → 찬집(P≥90) 매도": tstat(strat(first_empty, full)),
        "빈집 진입 → P≥80 매도": tstat(strat(first_empty, full80)),
        "빈집 진입 → 20일선 이탈 매도": tstat(strat(first_empty, ma20)),
        "빈집 진입 → 20일 보유": tstat(strat(first_empty, hold20, 20)),
        "비교: 아무 날(8% 무작위) 진입 → 찬집 매도": tstat(strat(any_day, full)),
        "비교: 아무 날 진입 → 20일선 이탈 매도": tstat(strat(any_day, ma20)),
        "비교: 찬집에 처음 들어온 날 진입 → 20일선 이탈 매도": tstat(strat(lambda p, q, code, d: p >= 90 and (q or 0) < 90, ma20)),
    }
    print(f"단독 전략 끝 · {round(time.time() - t0)}초", flush=True)

    # ③ 지금 돌파 규칙과 섞기
    cf = CACHE / f"long_cand_port{_sfx(years)}.json"
    if cf.exists():
        cand = json.loads(cf.read_text())["cand"]
    else:
        cand, _, _ = run(years, None, True, portfolio=True)
        cf.write_text(json.dumps({"cand": cand}, ensure_ascii=False))
    Pof = {s["code"]: (P, rows) for s, rows, P in data}
    brk = [t for t in cand if t["kind"] == "돌파" and t["code"] in Pof and t["date"] in Pof[t["code"]][0]]

    def sim_exit(rows, i, mode):
        e = rows[i]["close"]; unit = e * R["one_r"]; stop = e - unit; tgt = e + R["take_r"] * unit
        c = [r["close"] for r in rows]
        P = mode[1]
        took, real, left = False, 0.0, 1.0
        fee = lambda frac, px: frac * px * cost / unit  # noqa: E731
        for j in range(i + 1, len(rows)):
            r = rows[j]
            if r["low"] <= stop:
                px = min(r["open"], stop)
                return real + left * (px - e) / unit - fee(left, px), j - i
            if not took and r["high"] >= tgt:
                px = max(r["open"], tgt)
                real += R["take_pct"] * (px - e) / unit - fee(R["take_pct"], px); left -= R["take_pct"]; took, stop = True, e
            p = P.get(r["date"])
            hot = p is not None and p >= 90
            if mode[0] == "찬집 전량(이익 중)" and hot and c[j] > e:
                return real + left * (c[j] - e) / unit - fee(left, c[j]), j - i
            if took and j >= 20:
                below = c[j] < sum(c[j - 19:j + 1]) / 20
                if (mode[0] == "지금 규칙" and below) or (mode[0] == "3R 뒤 찬집 또는 20일선" and (below or hot)) or (mode[0] == "찬집 전량(이익 중)" and below):
                    return real + left * (c[j] - e) / unit - fee(left, c[j]), j - i
        return None, None
    res3 = {"signals": len(brk), "by_entry_P": {}, "exit_modes": {}}
    g = defaultdict(list)
    for t in brk:
        if t["exit"]:
            g[bucket(Pof[t["code"]][0][t["date"]])].append(t)
    for b in ("빈집 0~10", "10~30", "30~70", "70~90", "찬집 90~100"):
        if g[b]:
            res3["by_entry_P"][b] = {k: B.stats([{**t, "took": bool(t["be"]), "days": 0} for t in g[b]]).get(k) for k in ("n", "win_rate", "avg_r", "profit_factor")}
    for mode in ("지금 규칙", "3R 뒤 찬집 또는 20일선", "찬집 전량(이익 중)"):
        rs = []
        for t in brk:
            P, rows = Pof[t["code"]]
            i = next((k for k, r in enumerate(rows) if r["date"] == t["date"]), None)
            if i is None:
                continue
            r, dd = sim_exit(rows, i, (mode, P))
            if r is not None:
                rs.append((r, dd))
        if rs:
            x = [a for a, _ in rs]
            res3["exit_modes"][mode] = {"n": len(x), "avg_r": round(stt.mean(x), 2), "win_rate": round(sum(1 for a in x if a > 0) / len(x) * 100, 1),
                                        "big_win_ge3r_pct": round(sum(1 for a in x if a >= 3) / len(x) * 100, 1), "avg_days": round(stt.mean(d for _, d in rs), 1)}
    out["breakout"] = res3
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / "long_flow.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"universe": out["universe"], "period": out["period"], "standalone": out["standalone"], "breakout": res3, "seconds": out["seconds"]}


def run_gap(years=10, with_delisted=True):
    """갭 분석 (2026-12-08 사용자 요청, 비교 자료 — 매매 규칙을 바꾸지 않는다). "가격의 속도가 빨라지는 곳은 갭"이라는 글을 과거 자료로 확인.
    갭 = 시가가 전날 고가보다 위(상승 갭) / 전날 저가보다 아래(하락 갭)이고 전날 종가 대비 ±2% 이상. 대상 = 그날 시총 2천억↑ · 20일 평균 거래대금 50억↑(상장폐지 포함).
    상승 갭 종류(전날까지의 자리): 돌파 갭 = 시가가 60일 고가 위 + 직전 20일 상승 15% 미만(쉬다가) / 진행 갭 = 60일 고가 위 + 직전 20일 +15~40%(달리는 중) /
      소진 후보 = 직전 20일 +40%↑(이미 급등) / 보통 갭 = 60일 고가 아래(구간 안).
    당일 모양: 갭런 = 갭을 안 메우고(저가 > 전날 고가) 양봉 / 갭 지킨 음봉 / 메웠다 회복(저가 ≤ 전날 고가, 양봉) / 메우고 밀림.
    그 뒤 1·3·5·10·20·60일 수익률(그날 종가 기준)과 같은 날 대상 평균 대비 초과 수익, 갭 메움 비율, 지금 매도 규칙으로 산 성적(R), 섬 모양 반전, 기준가 돌파 신호의 갭 여부, 60분봉 첫 1시간."""
    import statistics as stt
    t0 = time.time()
    R = B.rules()
    data, shares, names = _load(years, None, with_delisted)
    MIN = S.RULES["min_mcap_eok"]
    import sector_etf
    bench = sector_etf.daily("KOSPI", "코스피", int(250 * (years + 1.3)))["rows"]
    bc = [r["close"] for r in bench]
    bench_ok = {bench[i]["date"]: bc[i] > sum(bc[i - 19:i + 1]) / 20 for i in range(19, len(bench))}
    last_day = max(rows[-1]["date"] for _, rows in data)
    first = (datetime.strptime(last_day, "%Y%m%d") - timedelta(days=int(365 * years))).strftime("%Y%m%d")
    H = (1, 3, 5, 10, 20, 60)
    bsum = defaultdict(lambda: [0.0] * len(H)); bcnt = defaultdict(lambda: [0] * len(H))
    ups, downs, isl_top, isl_bot = [], [], [], []
    rows_of = {}
    for s, rows in data:
        code = s["code"]; rows_of[code] = rows
        sh = shares.get(code)
        n = len(rows)
        o = [r["open"] for r in rows]; h = [r["high"] for r in rows]; lo = [r["low"] for r in rows]; c = [r["close"] for r in rows]; v = [r["volume"] for r in rows]
        tv = [c[k] * v[k] for k in range(n)]
        for i in range(130, n):
            d = rows[i]["date"]
            if d < first:
                continue
            if sh and sh * c[i - 1] / 1e8 < MIN:
                continue
            if sum(tv[i - 20:i]) / 20 < 5e9:
                continue
            fw = [(c[i + k] / c[i] - 1) * 100 if i + k < n else None for k in H]
            for k, x in enumerate(fw):
                if x is not None:
                    bsum[d][k] += x; bcnt[d][k] += 1
            g = o[i] / c[i - 1] - 1
            up = o[i] > h[i - 1] and 0.02 <= g <= 0.31
            dn = o[i] < lo[i - 1] and -0.31 <= g <= -0.02
            if not (up or dn):
                continue
            ext = c[i - 1] / c[i - 21] - 1
            v50 = sum(v[i - 50:i]) / 50
            ma60 = sum(c[i - 60:i]) / 60
            hi60, lo60 = max(h[i - 60:i]), min(lo[i - 60:i])
            ev = {"d": d, "code": code, "name": s["name"], "gap": round(g * 100, 2), "ext": round(ext * 100, 1), "volr": round(v[i] / v50, 2) if v50 else None,
                  "mkt": bench_ok.get(d), "fw": fw, "oc": (c[i] / o[i] - 1) * 100, "day": (c[i] / c[i - 1] - 1) * 100, "i": i}
            if up:
                ev["type"] = "소진 후보(직전 20일 +40%↑)" if ext >= 0.4 else ("돌파 갭(쉬다가 60일 고가 위)" if ext < 0.15 else "진행 갭(달리는 중 60일 고가 위)") if o[i] > hi60 else "보통 갭(60일 고가 아래)"
                held = lo[i] > h[i - 1]
                ev["shape"] = ("갭런(갭 지키고 양봉)" if c[i] >= o[i] else "갭 지킨 음봉") if held else ("메웠다 회복(양봉)" if c[i] >= o[i] else "메우고 밀림(음봉)")
                ev["fill0"] = not held
                ev["fullfill0"] = lo[i] <= c[i - 1]
                ev["fill5"] = min(lo[i:i + 6]) <= h[i - 1] if i + 5 < n else None
                ev["fill20"] = min(lo[i:i + 21]) <= h[i - 1] if i + 20 < n else None
                sim = B.simulate(rows, i, R)
                if s.get("delisted") and not sim["exit"]:
                    sim["exit"] = rows[-1]["date"]
                ev["r"] = sim["r"] if sim["exit"] else None
                ev["took"] = sim["took"]
                ups.append(ev)
                for j in range(i + 1, min(n, i + 11)):                    # 섬 모양 반전(위): 갭으로 올라가 머물다 갭으로 내려옴
                    if min(lo[i:j]) <= h[i - 1]:
                        break
                    if h[j] < min(lo[i:j]):
                        isl_top.append({"d": rows[j]["date"], "code": code, "days": j - i, "ext": ev["ext"], "fw": [(c[j + k] / c[j] - 1) * 100 if j + k < n else None for k in H]})
                        break
            else:
                ev["type"] = "급등 뒤 하락 갭(직전 20일 +40%↑)" if ext >= 0.4 else "이탈 갭(60일 저가 아래)" if o[i] < lo60 else "상승 추세 중 하락 갭(60일선 위)" if c[i - 1] > ma60 else "보통 하락 갭(60일선 아래)"
                held = h[i] < lo[i - 1]
                ev["shape"] = ("갭 못 메우고 음봉" if c[i] < o[i] else "갭 못 메운 양봉") if held else ("메우고 회복(양봉)" if c[i] >= o[i] else "메웠다 다시 밀림")
                ev["fill0"] = not held
                ev["fill5"] = max(h[i:i + 6]) >= lo[i - 1] if i + 5 < n else None
                ev["fill20"] = max(h[i:i + 21]) >= lo[i - 1] if i + 20 < n else None
                downs.append(ev)
                for j in range(i + 1, min(n, i + 11)):                    # 섬 모양 반전(아래)
                    if max(h[i:j]) >= lo[i - 1]:
                        break
                    if lo[j] > max(h[i:j]):
                        isl_bot.append({"d": rows[j]["date"], "code": code, "days": j - i, "ext": ev["ext"], "fw": [(c[j + k] / c[j] - 1) * 100 if j + k < n else None for k in H]})
                        break
    base = {d: [bsum[d][k] / bcnt[d][k] if bcnt[d][k] else None for k in range(len(H))] for d in bsum}
    print(f"상승 갭 {len(ups)} · 하락 갭 {len(downs)} · 섬(위) {len(isl_top)} · 섬(아래) {len(isl_bot)} · {round(time.time() - t0)}초", flush=True)

    def agg(evs, full=True):
        if not evs:
            return {"n": 0}
        out = {"n": len(evs)}
        for k, hh in enumerate(H):
            xs = [e["fw"][k] for e in evs if e["fw"][k] is not None]
            ex = [e["fw"][k] - base[e["d"]][k] for e in evs if e["fw"][k] is not None and base.get(e["d"], [None] * 6)[k] is not None]
            if xs:
                out[f"{hh}일"] = {"avg": round(stt.mean(xs), 2), "median": round(stt.median(xs), 2), "excess": round(stt.mean(ex), 2) if ex else None,
                                 "up_pct": round(sum(1 for x in xs if x > 0) / len(xs) * 100, 1)}
        if full and "oc" in evs[0]:
            out["gap_avg"] = round(stt.mean(e["gap"] for e in evs), 2)
            out["open_to_close_avg"] = round(stt.mean(e["oc"] for e in evs), 2)
            out["open_to_close_up_pct"] = round(sum(1 for e in evs if e["oc"] > 0) / len(evs) * 100, 1)
            for key in ("fill0", "fullfill0", "fill5", "fill20"):
                xs = [e[key] for e in evs if e.get(key) is not None]
                if xs:
                    out[key + "_pct"] = round(sum(xs) / len(xs) * 100, 1)
            rs = [e for e in evs if e.get("r") is not None]
            if rs:
                st = B.stats([{"r": e["r"], "exit": e["d"], "took": e["took"], "days": 0} for e in rs])
                out["rule"] = {k: st.get(k) for k in ("n", "win_rate", "avg_r", "profit_factor", "reach_3r_pct")}
        return out

    def by(evs, key, order=None, full=True):
        g = defaultdict(list)
        for e in evs:
            g[key(e)].append(e)
        return {k: agg(g[k], full) for k in (order or sorted(g, key=str)) if g.get(k)}
    size = lambda e: "2~5%" if abs(e["gap"]) < 5 else "5~10%" if abs(e["gap"]) < 10 else "10%↑"  # noqa: E731
    volb = lambda e: "거래량 3배↑" if (e["volr"] or 0) >= 3 else "1.5~3배" if (e["volr"] or 0) >= 1.5 else "1.5배 미만"  # noqa: E731
    half = sorted(e["d"] for e in ups)[len(ups) // 2] if ups else ""
    TU = ["돌파 갭(쉬다가 60일 고가 위)", "진행 갭(달리는 중 60일 고가 위)", "소진 후보(직전 20일 +40%↑)", "보통 갭(60일 고가 아래)"]
    SU = ["갭런(갭 지키고 양봉)", "갭 지킨 음봉", "메웠다 회복(양봉)", "메우고 밀림(음봉)"]
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "define": run_gap.__doc__.strip(), "period": [first, last_day], "split": half,
           "universe": {"all": len(data), "delisted": sum(1 for s, _ in data if s.get("delisted"))},
           "limits": ["일봉만(장중 순서 모름) · 수익률은 갭 난 날 종가 기준(당일 모양은 종가에야 알 수 있음)", "초과 수익 = 같은 날 대상 전체 평균 대비", "갭 종류는 Claude가 숫자로 정한 것(글에는 정의 없음)",
                      "사건이 많아 평균이 작아도 통계로는 뚜렷해 보일 수 있음 — 크기(%)를 볼 것 · 비용(왕복 0.23%)은 rule(지금 매도 규칙 R)에만 반영", "시총은 지금 주식 수로 어림 · 업종 무관"],
           "up": {"all": agg(ups), "by_type": by(ups, lambda e: e["type"], TU), "by_shape": by(ups, lambda e: e["shape"], SU), "by_size": by(ups, size, ["2~5%", "5~10%", "10%↑"]),
                  "by_volume": by(ups, volb, ["거래량 3배↑", "1.5~3배", "1.5배 미만"]), "by_market": by(ups, lambda e: "코스피 20일선 위" if e["mkt"] else "코스피 20일선 아래"),
                  "by_half": by(ups, lambda e: "앞 절반" if e["d"] < half else "뒤 절반"),
                  "type_x_shape": {t: by([e for e in ups if e["type"] == t], lambda e: e["shape"], SU) for t in TU},
                  "type_x_half": {t: by([e for e in ups if e["type"] == t], lambda e: "앞 절반" if e["d"] < half else "뒤 절반") for t in TU},
                  "breakout_run_x_volume": by([e for e in ups if e["type"] == TU[0] and e["shape"] == SU[0]], volb, ["거래량 3배↑", "1.5~3배", "1.5배 미만"]),
                  "breakout_run_x_market": by([e for e in ups if e["type"] == TU[0] and e["shape"] == SU[0]], lambda e: "코스피 20일선 위" if e["mkt"] else "코스피 20일선 아래"),
                  "breakout_run_x_size": by([e for e in ups if e["type"] == TU[0] and e["shape"] == SU[0]], size, ["2~5%", "5~10%", "10%↑"])},
           "down": {"all": agg(downs), "by_type": by(downs, lambda e: e["type"]), "by_shape": by(downs, lambda e: e["shape"]), "by_size": by(downs, size, ["2~5%", "5~10%", "10%↑"]),
                    "type_x_shape": {t: by([e for e in downs if e["type"] == t], lambda e: e["shape"]) for t in sorted({e["type"] for e in downs})}},
           "island": {"top_all": agg(isl_top, False), "top_after_runup(직전 20일 +15%↑)": agg([e for e in isl_top if e["ext"] >= 15], False),
                      "bottom_all": agg(isl_bot, False), "bottom_after_drop(직전 20일 −15%↓)": agg([e for e in isl_bot if e["ext"] <= -15], False)}}
    # 기준가 돌파 신호: 갭으로 넘었나, 장중에 넘었나
    cf = CACHE / f"long_cand_port{_sfx(years)}.json"
    if cf.exists():
        cand = json.loads(cf.read_text())["cand"]
        ix = {}
        def kind(t):
            rows = rows_of.get(t["code"])
            if not rows:
                return None
            m = ix.setdefault(t["code"], {r["date"]: k for k, r in enumerate(rows)})
            i = m.get(t["date"])
            if not i:
                return None
            g = rows[i]["open"] / rows[i - 1]["close"] - 1
            return "갭으로 시작(시가 > 전날 고가 · +2%↑)" if rows[i]["open"] > rows[i - 1]["high"] and g >= 0.02 else "시가 +0~2%" if g >= 0 else "시가 마이너스에서 장중 돌파"
        g = defaultdict(list)
        for t in cand:
            if t["kind"] == "돌파" and t["exit"] and t.get("ia") == "동반 상승" and (t.get("vol_ratio") or 0) >= S.RULES["breakout_vol"]:
                k = kind(t)
                if k:
                    g[k].append({**t, "took": bool(t["be"]), "days": 0})
        out["breakout_signals"] = {k: {x: B.stats(v).get(x) for x in ("n", "win_rate", "avg_r", "profit_factor", "reach_3r_pct")} for k, v in g.items()}
    # 60분봉: 상승 갭 날 첫 1시간
    print("60분봉 받는 중", flush=True)
    mk = {s["code"]: s["market"] for s in load_universe()["stocks"]}
    recent = [e for e in ups if e["d"] >= "20231210" and mk.get(e["code"]) in ("KOSPI", "KOSDAQ")]
    codes = sorted({e["code"] for e in recent})
    with ThreadPoolExecutor(4) as ex:
        bars = dict(zip(codes, ex.map(lambda c: _yahoo_bars(c, mk[c], "60m"), codes)))
    hh = []
    for e in recent:
        b = sorted(bars.get(e["code"], {}).get(e["d"]) or [])
        if len(b) < 4 or b[0][0][:2] != "09":
            continue
        rows = rows_of[e["code"]]; i = e["i"]
        k = rows[i]["close"] / b[-1][4] if b[-1][4] else 1
        o1, c1, l1 = b[0][1] * k, b[0][4] * k, b[0][3] * k
        ph = rows[i - 1]["high"]
        e2 = {**e, "first": ("첫 1시간 양봉" if c1 >= o1 else "첫 1시간 음봉") + (" · 갭 지킴" if l1 > ph else " · 갭 메움"),
              "rest": (rows[i]["close"] / c1 - 1) * 100, "hi_hour": max(b, key=lambda z: z[2])[0][:2] + "시", "lo_hour": min(b, key=lambda z: z[3])[0][:2] + "시"}
        hh.append(e2)
    def agg_h(evs):
        a = agg(evs)
        a["after_10am_to_close_avg"] = round(stt.mean(e["rest"] for e in evs), 2)
        a["after_10am_up_pct"] = round(sum(1 for e in evs if e["rest"] > 0) / len(evs) * 100, 1)
        a["high_hour"] = dict(sorted(Counter(e["hi_hour"] for e in evs).items()))
        return a
    g = defaultdict(list)
    for e in hh:
        g[e["first"]].append(e)
    out["hourly"] = {"n": len(hh), "from": min((e["d"] for e in hh), default=None), "all": agg_h(hh) if hh else {}, "by_first_hour": {k: agg_h(v) for k, v in sorted(g.items())},
                     "breakout_gap_by_first_hour": {k: agg_h([e for e in v if e["type"] == TU[0]]) for k, v in sorted(g.items()) if any(e["type"] == TU[0] for e in v)}}
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / f"long_gap{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"up_n": len(ups), "down_n": len(downs), "seconds": out["seconds"]}


def _acct_by_stop(ts, risk=0.02, cr_max=0.06, seed=None):
    """계좌 하나: 종목당 위험 2%(크기 = 2% ÷ 손절폭, 계좌의 100%를 넘지 않게), 본전으로 올리기 전 위험 합 ≤ 6%, 현금 한도. 같은 날은 RS 높은 순."""
    by_day = defaultdict(list)
    for t in ts:
        by_day[t["date"]].append(t)
    alld = sorted(set(by_day) | {t["exit"] for t in ts})
    eq, peak, mdd, open_, taken, skipped = 1.0, 1.0, 0.0, [], 0, 0
    rnd = __import__("random").Random(seed) if seed is not None else None
    for d in alld:
        for p_ in [p_ for p_ in open_ if p_["exit"] <= d]:
            eq += p_["r"] * p_["amt"]; open_.remove(p_)
        peak = max(peak, eq); mdd = min(mdd, eq / peak - 1)
        for t in sorted(by_day.get(d, []), key=(lambda t: rnd.random()) if rnd else (lambda t: (-(t["rs"] or 0), t["code"]))):
            if any(p_["code"] == t["code"] for p_ in open_):
                continue
            size = risk / t["stop"]
            at_risk = sum(1 for p_ in open_ if not (p_["be"] and p_["be"] <= d))
            used = sum(p_["size"] * (0.5 if p_["be"] and p_["be"] <= d else 1.0) for p_ in open_)
            if (at_risk + 1) * risk > cr_max + 1e-9 or used + size > 1.0 + 1e-9:
                skipped += 1
                continue
            open_.append({**t, "amt": risk * eq, "size": size}); taken += 1
    yrs = max(0.5, (datetime.strptime(alld[-1], "%Y%m%d") - datetime.strptime(alld[0], "%Y%m%d")).days / 365)
    return {"taken": taken, "skipped": skipped, "total_ret_pct": round((eq - 1) * 100, 1), "cagr_pct": round((eq ** (1 / yrs) - 1) * 100, 1), "max_dd_pct": round(mdd * 100, 1)}


def run_atr(years=10):
    """ATR 배수 손절 vs 지금 규칙(−8% 고정) (2026-12-09 사용자 요청, 비교 자료 — 매매 규칙을 바꾸지 않는다. 책에는 ATR 손절이 없어 흔히 쓰는 방식으로 비교).
    같은 정식 돌파 신호(10년 · 기준가 돌파 + 거래량 1.5배 + 업종 동행)에 처음 손절폭만 바꾼다. 나머지는 지금 규칙 그대로:
    3R(= 손절폭 × 3)에 절반 익절 + 손절가 본전 → 20일선 종가 이탈 시 나머지. 종목당 위험은 늘 계좌의 2%(= 1R)라서 손절이 좁으면 더 많이, 넓으면 더 적게 산다.
    ATR = 신호일까지 20일(확인용 14일)의 하루 변동폭(고가−저가, 전날 종가와의 갭 포함) 평균 ÷ 신호일 종가. 비용 왕복 0.23%(R로 바꾸면 손절이 좁을수록 커짐)."""
    import random
    import statistics as stt
    t0 = time.time()
    R = B.rules()
    cf = CACHE / f"long_cand_port{_sfx(years)}.json"
    if cf.exists():
        cand = json.loads(cf.read_text())["cand"]
    else:
        cand, _, _ = run(years, None, True, portfolio=True)
        cf.write_text(json.dumps({"cand": cand}, ensure_ascii=False))
    sig = sorted([t for t in cand if t["kind"] == "돌파"], key=lambda t: t["date"])
    names = json.loads(NAMES.read_text()) if NAMES.exists() else {}
    have = {x["code"] for x in load_universe()["stocks"]}
    ev = []
    for t in sig:
        rows = fetch(t["code"], years)
        i = next((k for k, r in enumerate(rows) if r["date"] == t["date"]), None)
        if i is None or i < 25:
            continue
        tr = [max(rows[k]["high"] - rows[k]["low"], abs(rows[k]["high"] - rows[k - 1]["close"]), abs(rows[k]["low"] - rows[k - 1]["close"])) for k in range(i - 19, i + 1)]
        c = rows[i]["close"]
        ev.append({"t": t, "rows": rows, "i": i, "atr20": sum(tr) / 20 / c, "atr14": sum(tr[-14:]) / 14 / c, "dead": t["code"] not in have})
    days = sorted({r["date"] for e in ev[:50] for r in e["rows"] if r["date"] >= sig[0]["date"]} | {e["t"]["date"] for e in ev})
    split = ev[len(ev) // 2]["t"]["date"]
    atrs = sorted(e["atr20"] for e in ev)
    q1, q2 = atrs[len(atrs) // 3], atrs[2 * len(atrs) // 3]

    def trades(stop_of):
        out = []
        for e in ev:
            sp = stop_of(e)
            sim = B.simulate(e["rows"], e["i"], {**R, "one_r": sp})
            if e["dead"] and not sim["exit"]:
                sim["exit"] = e["rows"][-1]["date"]
            if not sim["exit"]:
                continue
            out.append({**sim, "code": e["t"]["code"], "date": e["t"]["date"], "rs": e["t"]["rs"], "kind": "돌파", "stop": sp, "atr": e["atr20"], "pct": sim["r"] * sp * 100})
        return out

    acct = _acct_by_stop

    def summ(ts):
        st = B.stats(ts)
        o = {k: st.get(k) for k in ("n", "win_rate", "avg_r", "profit_factor", "reach_3r_pct", "max_dd_r", "max_loss_streak", "avg_days")}
        sp = [t["stop"] * 100 for t in ts]
        o["stop_pct_median"] = round(stt.median(sp), 1); o["stop_pct_range"] = [round(min(sp), 1), round(max(sp), 1)]
        o["avg_trade_pct"] = round(stt.mean(t["pct"] for t in ts), 2)                         # 한 거래의 주가 기준 손익(%) — 손절폭이 달라 R과 따로 봄
        o["first_half_avg_r"] = B.stats([t for t in ts if t["date"] < split]).get("avg_r")
        o["second_half_avg_r"] = B.stats([t for t in ts if t["date"] >= split]).get("avg_r")
        for nm, f in (("변동 작은 1/3", lambda t: t["atr"] <= q1), ("가운데 1/3", lambda t: q1 < t["atr"] <= q2), ("변동 큰 1/3", lambda t: t["atr"] > q2)):
            o[nm] = B.stats([t for t in ts if f(t)]).get("avg_r")
        o["stopped_first_3days_pct"] = round(sum(1 for t in ts if t["how"] == "손절" and t["days"] <= 3) / len(ts) * 100, 1)
        o["account"] = acct(ts)                                                               # 같은 날 신호는 RS 높은 순
        rr = sorted((acct(ts, seed=k) for k in range(31)), key=lambda x: x["cagr_pct"])       # 같은 날 신호를 아무 순서로 고른 31번 — 어떤 신호를 샀느냐에 따른 흔들림
        o["account_random"] = {"cagr_min": rr[0]["cagr_pct"], "cagr_median": rr[15]["cagr_pct"], "cagr_max": rr[-1]["cagr_pct"],
                               "max_dd_median": sorted(x["max_dd_pct"] for x in rr)[15], "taken_median": sorted(x["taken"] for x in rr)[15]}
        return o
    clamp = lambda x, a, b: max(a, min(b, x))  # noqa: E731
    V = [("지금 규칙: −8% 고정", lambda e: 0.08)]
    V += [(f"고정 −{p}%", (lambda p: lambda e: p / 100)(p)) for p in (5, 6, 10, 12)]
    V += [(f"ATR20 × {k}", (lambda k: lambda e: clamp(e["atr20"] * k, 0.02, 0.3))(k)) for k in (1.0, 1.5, 2.0, 2.5, 3.0)]
    V += [(f"ATR20 × {k} (5~12% 안에서만)", (lambda k: lambda e: clamp(e["atr20"] * k, 0.05, 0.12))(k)) for k in (1.5, 2.0)]
    V += [("ATR20 × 2와 −8% 중 좁은 쪽", lambda e: min(0.08, max(0.02, e["atr20"] * 2))), ("ATR20 × 2와 −8% 중 넓은 쪽", lambda e: max(0.08, min(0.3, e["atr20"] * 2)))]
    V += [(f"ATR14 × {k}", (lambda k: lambda e: clamp(e["atr14"] * k, 0.02, 0.3))(k)) for k in (1.5, 2.0)]
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "define": run_atr.__doc__.strip(), "signals": len(ev), "period": [ev[0]["t"]["date"], ev[-1]["t"]["date"]], "split": split,
           "atr20_pct": {"min": round(atrs[0] * 100, 1), "q33": round(q1 * 100, 1), "median": round(atrs[len(atrs) // 2] * 100, 1), "q67": round(q2 * 100, 1), "max": round(atrs[-1] * 100, 1)},
           "limits": ["일봉만 · 신호일 종가 진입 · 같은 날 손절과 3R이 다 닿으면 손절", "상장폐지 종목은 업종이 없어 정식 신호에 없음(지금 상장 종목 위주) · 시총은 지금 주식 수로 어림",
                      "손절이 좁으면 한 종목 크기가 커져(예: −4% = 계좌의 50%) 실제로는 호가·갭 위험이 더 큼 — 계산에는 갭 하락 시 시가 체결만 반영", "ATR 배수 손절은 책에 없는 방식(비교용)",
                      "숫자 조합을 여럿 비교했으므로 1등 값은 실제보다 좋게 보임 — 이웃 값과 앞·뒤 절반을 함께 볼 것"],
           "variants": [{"name": nm, **summ(trades(f))} for nm, f in V]}
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / f"long_atr{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"signals": out["signals"], "atr20_pct": out["atr20_pct"], "variants": [{k: v.get(k) for k in ("name", "n", "win_rate", "avg_r", "profit_factor", "stop_pct_median")} for v in out["variants"]]}


def _sim_kq(rows, i, stop_pct, R, take=("r", 3.0), frac=0.5, ma=20):
    """신호일 종가 진입 → 손절(stop_pct) · 첫 익절(take: ("r", n) = nR 닿으면 / ("day", n) = n일째 이후 종가가 매수가 위인 첫날) frac만큼 + 손절가 본전 → 그 뒤 ma일선 종가 이탈 시 나머지.
    take=("r", 3), frac=0.5, ma=20, stop_pct=0.08이면 backtest.simulate(지금 규칙)와 같다."""
    entry = rows[i]["close"]; unit = entry * stop_pct
    stop = entry - unit
    tgt = entry + take[1] * unit if take[0] == "r" else None
    c = [r["close"] for r in rows]
    took, real, left, be = False, 0.0, 1.0, None
    fee = lambda f, px: f * px * R.get("cost", 0.0) / unit  # noqa: E731
    for j in range(i + 1, len(rows)):
        r = rows[j]
        if r["low"] <= stop:
            px = min(r["open"], stop)
            return {"r": round(real + left * (px - entry) / unit - fee(left, px), 2), "exit": r["date"], "days": j - i, "how": "본전 청산" if took else "손절", "took": took, "be": be}
        if not took:
            if tgt is not None and r["high"] >= tgt:
                px = max(r["open"], tgt)
                real += frac * (px - entry) / unit - fee(frac, px); left -= frac; took, stop, be = True, entry, r["date"]
            elif tgt is None and j - i >= take[1] and c[j] > entry:
                real += frac * (c[j] - entry) / unit - fee(frac, c[j]); left -= frac; took, stop, be = True, entry, r["date"]
        if took and j >= ma and c[j] < sum(c[j - ma + 1:j + 1]) / ma:
            return {"r": round(real + left * (c[j] - entry) / unit - fee(left, c[j]), 2), "exit": r["date"], "days": j - i, "how": f"{ma}일선 이탈", "took": True, "be": be}
    last = rows[-1]["close"]
    return {"r": round(real + left * (last - entry) / unit - fee(left, last), 2), "exit": None, "days": len(rows) - 1 - i, "how": "보유 중(평가)", "took": took, "be": be}


def run_kq(years=10):
    """쿨라매기식 손절·익절을 지금 돌파 신호에 응용 (2026-12-09 사용자 요청, 비교 자료 — 매매 규칙을 바꾸지 않는다).
    신호는 그대로(10년 정식 돌파: 기준가 종가 돌파 + 거래량 1.5배 + 업종 동행, 신호일 종가 매수). 바꾸는 것:
      손절 = −8% 고정(지금) / 신호일 저가(쿨라매기 '그날 저가', 최소 2%) / 신호일 저가인데 20일 ATR보다 넓으면 안 삼
      첫 익절 = 3R에 절반(지금) / 3일·5일째 이후 종가가 매수가 위인 첫날 절반 또는 1/3(쿨라매기 '3~5일 뒤 일부 매도') → 손절가 본전
      나머지 = 20일선 종가 이탈(지금) / 10일선 종가 이탈(쿨라매기)
    종목당 위험은 계좌의 2%(1R)로 같게. 쿨라매기의 '장중에 넘는 순간 매수'는 일봉으로 흉내 낼 수 없어 넣지 않았다(종가 매수 그대로). 비용 왕복 0.23%."""
    import statistics as stt
    t0 = time.time()
    R = B.rules()
    cand = json.loads((CACHE / f"long_cand_port{_sfx(years)}.json").read_text())["cand"] if (CACHE / f"long_cand_port{_sfx(years)}.json").exists() else run(years, None, True, portfolio=True)[0]
    sig = sorted([t for t in cand if t["kind"] == "돌파"], key=lambda t: t["date"])
    have = {x["code"] for x in load_universe()["stocks"]}
    ev, same, n_chk = [], 0, 0
    for t in sig:
        rows = fetch(t["code"], years)
        i = next((k for k, r in enumerate(rows) if r["date"] == t["date"]), None)
        if i is None or i < 25:
            continue
        tr = [max(rows[k]["high"] - rows[k]["low"], abs(rows[k]["high"] - rows[k - 1]["close"]), abs(rows[k]["low"] - rows[k - 1]["close"])) for k in range(i - 19, i + 1)]
        c = rows[i]["close"]
        ev.append({"t": t, "rows": rows, "i": i, "atr": sum(tr) / 20 / c, "lod": max(0.02, (c - rows[i]["low"]) / c), "dead": t["code"] not in have})
        if n_chk < 300:                                   # 점검: 지금 규칙을 넣으면 backtest.simulate와 같은 값이 나오는가
            n_chk += 1
            same += B.simulate(rows, i, R)["r"] == _sim_kq(rows, i, R["one_r"], R, ("r", R["take_r"]), R["take_pct"], R["trail_ma"])["r"]
    split = ev[len(ev) // 2]["t"]["date"]
    lods = sorted(e["lod"] for e in ev)

    def trades(stop_of, take, frac, ma, keep=None):
        out = []
        for e in ev:
            if keep and not keep(e):
                continue
            sp = stop_of(e)
            sim = _sim_kq(e["rows"], e["i"], sp, R, take, frac, ma)
            if e["dead"] and not sim["exit"]:
                sim["exit"] = e["rows"][-1]["date"]
            if sim["exit"]:
                out.append({**sim, "code": e["t"]["code"], "date": e["t"]["date"], "rs": e["t"]["rs"], "kind": "돌파", "stop": sp, "pct": sim["r"] * sp * 100})
        return out

    def summ(ts):
        st = B.stats(ts)
        o = {k: st.get(k) for k in ("n", "win_rate", "avg_r", "profit_factor", "max_dd_r", "max_loss_streak", "avg_days", "avg_win", "avg_loss")}
        o["took_pct"] = st.get("reach_3r_pct")                                                 # 첫 익절까지 간 비율
        o["stop_pct_median"] = round(stt.median(t["stop"] for t in ts) * 100, 1)
        o["avg_trade_pct"] = round(stt.mean(t["pct"] for t in ts), 2)
        o["big_win_5r_pct"] = round(sum(1 for t in ts if t["r"] >= 5) / len(ts) * 100, 1)
        o["stopped_first_3days_pct"] = round(sum(1 for t in ts if t["how"] == "손절" and t["days"] <= 3) / len(ts) * 100, 1)
        o["first_half_avg_r"] = B.stats([t for t in ts if t["date"] < split]).get("avg_r")
        o["second_half_avg_r"] = B.stats([t for t in ts if t["date"] >= split]).get("avg_r")
        o["rs98_avg_r"] = B.stats([t for t in ts if (t["rs"] or 0) >= 98]).get("avg_r"); o["rs98_n"] = sum(1 for t in ts if (t["rs"] or 0) >= 98)
        for nm, risk in (("account_risk2", 0.02), ("account_risk1", 0.01)):
            rr = sorted((_acct_by_stop(ts, risk=risk, seed=k) for k in range(31)), key=lambda x: x["cagr_pct"])
            o[nm] = {"cagr_min": rr[0]["cagr_pct"], "cagr_median": rr[15]["cagr_pct"], "cagr_max": rr[-1]["cagr_pct"],
                     "max_dd_median": sorted(x["max_dd_pct"] for x in rr)[15], "taken_median": sorted(x["taken"] for x in rr)[15]}
        return o
    S8 = ("−8% 고정", lambda e: R["one_r"], None)
    SL = ("신호일 저가", lambda e: e["lod"], None)
    SA = ("신호일 저가(ATR보다 넓으면 안 삼)", lambda e: e["lod"], lambda e: e["lod"] <= e["atr"])
    SM = ("신호일 저가와 −8% 중 좁은 쪽", lambda e: min(R["one_r"], e["lod"]), None)
    X0 = ("3R에 절반 · 20일선", ("r", 3.0), 0.5, 20)
    XS = [X0, ("3R에 절반 · 10일선", ("r", 3.0), 0.5, 10), ("3일 뒤 절반 · 10일선(쿨라매기)", ("day", 3), 0.5, 10), ("5일 뒤 절반 · 10일선", ("day", 5), 0.5, 10),
          ("3일 뒤 1/3 · 10일선", ("day", 3), 1 / 3, 10), ("3일 뒤 절반 · 20일선", ("day", 3), 0.5, 20), ("5일 뒤 1/3 · 20일선", ("day", 5), 1 / 3, 20)]
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "define": run_kq.__doc__.strip(), "signals": len(ev), "period": [ev[0]["t"]["date"], ev[-1]["t"]["date"]], "split": split,
           "selfcheck_same_as_simulate": f"{same}/{n_chk}",
           "lod_stop_pct": {"q10": round(lods[len(lods) // 10] * 100, 1), "median": round(lods[len(lods) // 2] * 100, 1), "q90": round(lods[9 * len(lods) // 10] * 100, 1),
                            "wider_than_8pct": round(sum(1 for x in lods if x > 0.08) / len(lods) * 100, 1), "kept_by_atr_rule": sum(1 for e in ev if e["lod"] <= e["atr"])},
           "limits": ["일봉만 · 신호일 종가 매수(쿨라매기의 장중 돌파 매수·분봉 고가 진입은 못 넣음) · 같은 날 손절과 익절이 다 닿으면 손절",
                      "손절이 좁으면 한 종목 크기가 커짐(−3% = 위험 2%일 때 계좌의 67%) → 계좌 계산은 현금 100% 안에서만 사고 못 사면 건너뜀. 위험 1% 줄도 함께",
                      "정식 신호는 업종 분류가 있는 지금 상장 종목 위주 · 시총은 지금 주식 수로 어림", "조합을 여럿 비교했으므로 1등 값은 실제보다 좋게 보임 — 이웃 조합과 앞·뒤 절반을 함께 볼 것",
                      "계좌 숫자는 같은 날 신호를 아무 순서로 고른 31번의 가운데값(무엇을 샀느냐에 따라 크게 흔들림)"],
           "variants": []}
    for sn, sf, keep in (S8, SL, SA, SM):
        for xn, take, frac, ma in XS:
            out["variants"].append({"stop": sn, "exit": xn, **summ(trades(sf, take, frac, ma, keep))})
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / f"long_kq{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"signals": out["signals"], "selfcheck": out["selfcheck_same_as_simulate"], "lod": out["lod_stop_pct"], "seconds": out["seconds"]}


def _adr_series(data, bd):
    """ADR(등락비율) = 최근 20일 오른 종목 수 합 ÷ 내린 종목 수 합 × 100. data = _load()의 (종목, 일봉) 목록, bd = 거래일 목록."""
    adv, dec = defaultdict(int), defaultdict(int)
    for s_, rows in data:
        for k in range(1, len(rows)):
            a, b = rows[k - 1]["close"], rows[k]["close"]
            if a and b:
                if b > a:
                    adv[rows[k]["date"]] += 1
                elif b < a:
                    dec[rows[k]["date"]] += 1
    adr = {}
    for i in range(20, len(bd)):
        a = sum(adv[d] for d in bd[i - 19:i + 1]); b = sum(dec[d] for d in bd[i - 19:i + 1])
        if b:
            adr[bd[i]] = a / b * 100
    return adr


def run_adr(years=10):
    """ADR(등락비율)로 장세를 나눠 신호 성적 보기 (2026-12-09 사용자 요청, 비교 자료 — 매매 규칙을 바꾸지 않는다).
    ADR = 최근 20일 동안 오른 종목 수 합 ÷ 내린 종목 수 합 × 100 (코스피·코스닥 개별 종목 전부, 상장폐지 포함). 방향 = 5일 전 ADR보다 높으면 '오르는 중'.
    장세(사용자 정의를 숫자로 옮김): 순환매 = ADR 100↑ + 오르는 중 / 쏠림 = ADR 100↑ + 내리는 중 / 하락 = ADR 100 아래 + 내리는 중 / 반등 시도 = ADR 100 아래 + 오르는 중.
    신호일 '전날'의 장세로 나눈다(당일 값은 장이 끝나야 알 수 있음). 정식 돌파 신호와 포켓피봇(참고 신호)의 지금 매도 규칙 성적(R, 비용 0.23%)."""
    import statistics as stt
    t0 = time.time()
    data, shares, names = _load(years, None, True)
    import sector_etf
    bench = sector_etf.daily("KOSPI", "코스피", int(250 * (years + 1.3)))["rows"]
    bd = [r["date"] for r in bench]; bc = [r["close"] for r in bench]
    adr = _adr_series(data, bd)
    reg, prev = {}, {}
    for i in range(26, len(bd)):
        d = bd[i]
        if d not in adr or bd[i - 5] not in adr:
            continue
        up = adr[d] > adr[bd[i - 5]]
        reg[d] = ("순환매(100↑·오르는 중)" if up else "쏠림(100↑·내리는 중)") if adr[d] >= 100 else ("반등 시도(100↓·오르는 중)" if up else "하락(100↓·내리는 중)")
        prev[bd[i]] = reg.get(bd[i - 1])
    ORDER = ["순환매(100↑·오르는 중)", "쏠림(100↑·내리는 중)", "반등 시도(100↓·오르는 중)", "하락(100↓·내리는 중)"]
    cand = json.loads((CACHE / f"long_cand_port{_sfx(years)}.json").read_text())["cand"]
    first = min(t["date"] for t in cand)
    days = [d for d in bd if d >= first and d in reg]
    split = days[len(days) // 2]
    ix = {d: i for i, d in enumerate(bd)}
    st = lambda ts: {k: B.stats([{**t, "took": bool(t["be"]), "days": 0} for t in ts]).get(k) for k in ("n", "win_rate", "avg_r", "profit_factor")} if ts else {"n": 0}  # noqa: E731

    def table(ts):
        o = {}
        for r_ in ORDER:
            g = [t for t in ts if prev.get(t["date"]) == r_]
            o[r_] = {**st(g), "first_half": st([t for t in g if t["date"] < split]).get("avg_r"), "second_half": st([t for t in g if t["date"] >= split]).get("avg_r"),
                     "업종 1~5위": st([t for t in g if (t["sec_rank"] or 99) <= 5]), "업종 6위 아래": st([t for t in g if (t["sec_rank"] or 99) > 5]),
                     "시총 1조↑": st([t for t in g if (t["cap_eok"] or 0) >= 10000]), "시총 1조 미만": st([t for t in g if (t["cap_eok"] or 0) < 10000]),
                     "RS 90↑": st([t for t in g if (t["rs"] or 0) >= 90]), "RS 90 미만": st([t for t in g if (t["rs"] or 0) < 90]),
                     "코스피 20일선 위": st([t for t in g if t["market_ok"]]), "코스피 20일선 아래": st([t for t in g if not t["market_ok"]])}
        return o
    brk = [t for t in cand if t["kind"] == "돌파" and t["exit"]]
    pp = [t for t in cand if t["kind"] == "포켓피봇" and t["exit"]]
    # 장세별 날 수·이어진 길이·그 뒤 코스피
    days_by = Counter(reg[d] for d in days)
    runs_, cur, ln = defaultdict(list), None, 0
    for d in days:
        if reg[d] == cur:
            ln += 1
        else:
            if cur:
                runs_[cur].append(ln)
            cur, ln = reg[d], 1
    fwd = defaultdict(list)
    for d in days:
        i = ix[d]
        if i + 20 < len(bc):
            fwd[reg[d]].append((bc[i + 20] / bc[i] - 1) * 100)
    bands = {}
    for nm, f in (("ADR 80 미만", lambda x: x < 80), ("80~100", lambda x: 80 <= x < 100), ("100~120", lambda x: 100 <= x < 120), ("120↑", lambda x: x >= 120)):
        g = [t for t in brk if t["date"] in ix and bd[ix[t["date"]] - 1] in adr and f(adr[bd[ix[t["date"]] - 1]])]
        bands[nm] = {**st(g), "days": sum(1 for d in days if f(adr[d]))}
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "define": run_adr.__doc__.strip(), "period": [days[0], days[-1]], "split": split,
           "adr_now": {"date": days[-1], "adr": round(adr[days[-1]], 1), "regime": reg[days[-1]], "adr_5d_ago": round(adr[bd[ix[days[-1]] - 5]], 1)},
           "adr_dist": {"min": round(min(adr[d] for d in days), 1), "median": round(stt.median(adr[d] for d in days), 1), "max": round(max(adr[d] for d in days), 1)},
           "regimes": {r_: {"days": days_by[r_], "share_pct": round(days_by[r_] / len(days) * 100, 1), "avg_run_days": round(stt.mean(runs_[r_]), 1) if runs_[r_] else None,
                            "kospi_next20d_avg": round(stt.mean(fwd[r_]), 2) if fwd[r_] else None, "kospi_next20d_up_pct": round(sum(1 for x in fwd[r_] if x > 0) / len(fwd[r_]) * 100, 1) if fwd[r_] else None} for r_ in ORDER},
           "breakout_by_regime": table(brk), "breakout_by_adr_band": bands, "pocket_pivot_by_regime": table(pp),
           "limits": ["장세 정의(100 기준 · 5일 전 대비 방향)는 Claude가 숫자로 옮긴 것 — 기준을 바꾸면 결과가 달라질 수 있음", "ADR은 받아 둔 종목(지금 상장 + 상장폐지, ETF·우선주·스팩 제외)으로 계산해 증권사 화면 값과 조금 다를 수 있음",
                      "신호 성적은 일봉 · 신호일 종가 진입 · 업종 분류와 주식 수는 지금 기준", "장세가 평균 며칠밖에 이어지지 않아 실제로는 장세 판정이 자주 바뀜"],
           "adr_series": [[d, round(adr[d], 1)] for d in days][-260:]}
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / f"long_adr{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {k: out[k] for k in ("period", "adr_now", "adr_dist", "regimes", "breakout_by_adr_band", "seconds")}


def _adr_stage(adr, days, swing=15, level=100):
    """ADR의 큰 방향으로 시장 단계를 나눈다(지난 값만 씀): 저점에서 swing포인트 넘게 오르면 '오르는 중', 고점에서 swing포인트 넘게 내리면 '내리는 중'.
    1단계 = 오르는 중 + level 아래 / 2단계 = 오르는 중 + level 이상 / 3단계 초입 = 내리는 중 + level 이상 / 3단계 후반 = 내리는 중 + level 아래."""
    st, up, ext = {}, None, None
    for d in days:
        v = adr[d]
        if ext is None:
            ext, lo0, hi0 = v, v, v
        if up is None:      # 처음 방향이 정해질 때까지
            lo0, hi0 = min(lo0, v), max(hi0, v)
            if v >= lo0 + swing:
                up, ext = True, v
            elif v <= hi0 - swing:
                up, ext = False, v
            else:
                continue
        elif up:
            ext = max(ext, v)
            if v <= ext - swing:
                up, ext = False, v
        else:
            ext = min(ext, v)
            if v >= ext + swing:
                up, ext = True, v
        st[d] = ("1단계(순환매)" if v < level else "2단계(쏠림·추세)") if up else ("3단계 초입" if v >= level else "3단계 후반(하락)")
    return st


def run_stage(years=10):
    """전황 강의의 'ADR 시장 3단계'별 정식 돌파 신호 성적 (2026-12-22 사용자 요청, 비교 자료 — 매매 규칙은 2027-01-31까지 고정, 이 결과로 바꾸지 않는다).
    강의(사용자 전달 스크립트, 2차 자료): 1단계 = ADR이 바닥에서 100으로 오르는 순환매 / 2단계 = 100에서 130으로 오르는 쏠림·추세(수익의 70%가 여기) /
    3단계 = 고점을 찍고 내려오는 하락(초입은 대장주 쏠림). --adr(12/09)은 '5일 전보다 높은가'로 방향을 봐 3~5일마다 바뀌었다.
    여기서는 고점·저점에서 15포인트 넘게 돌아서야 방향이 바뀐 것으로 본다(Claude가 정한 가정 — 10·20포인트, 경계 90도 함께 봄).
    신호일 '전날'의 단계로 나눈다. 성적 = 지금 매도 규칙의 R(비용 0.23%), 옛·최근 절반 따로, 계좌 = 같은 날 신호 무작위 31번의 가운데값."""
    import statistics as stt
    import sector_etf
    t0 = time.time()
    data, shares, names = _load(years, None, True)
    bench = sector_etf.daily("KOSPI", "코스피", 250 * 30)["rows"]
    bd = [r["date"] for r in bench]; bc = [r["close"] for r in bench]
    ix = {d: i for i, d in enumerate(bd)}
    ma120 = {bd[k]: sum(bc[k - 119:k + 1]) / 120 for k in range(119, len(bc))}
    above120 = {x: bc[ix[x]] > ma120[x] for x in ma120}
    adr = _adr_series(data, bd)
    cand = json.loads((CACHE / f"long_cand_port{_sfx(years)}.json").read_text())["cand"]
    brk = sorted([{**t, "stop": 0.08, "took": bool(t["be"]), "days": 0} for t in cand if t["kind"] == "돌파" and t["exit"]], key=lambda t: t["date"])
    split = brk[len(brk) // 2]["date"]
    adays = [d for d in bd if d in adr]
    days = [d for d in adays if d >= brk[0]["date"]]
    ORDER = ["1단계(순환매)", "2단계(쏠림·추세)", "3단계 초입", "3단계 후반(하락)"]

    def st(ts):
        if not ts:
            return {"n": 0}
        o = {k: B.stats(ts).get(k) for k in ("n", "win_rate", "avg_r", "profit_factor")}
        r = [x["r"] for x in ts]
        o["avg_r_se"] = round(stt.stdev(r) / len(r) ** 0.5, 3) if len(r) > 2 else None
        return o

    def halves(ts):
        a, b = [t for t in ts if t["date"] < split], [t for t in ts if t["date"] >= split]
        return {**st(ts), "old": {k: st(a).get(k) for k in ("n", "avg_r")}, "recent": {k: st(b).get(k) for k in ("n", "avg_r")}}

    def acct(ts):
        if len(ts) < 20:
            return None
        rr = sorted((_acct_by_stop(ts, seed=k) for k in range(31)), key=lambda x: x["cagr_pct"])
        return {"cagr_median": rr[15]["cagr_pct"], "max_dd_median": sorted(x["max_dd_pct"] for x in rr)[15], "taken_median": sorted(x["taken"] for x in rr)[15]}

    def one(swing, level, full):
        stage = _adr_stage(adr, adays, swing, level)
        prev = {bd[i]: stage.get(bd[i - 1]) for i in range(1, len(bd))}
        o = {"swing": swing, "level": level, "by_stage": {}}
        for s_ in ORDER:
            g = [t for t in brk if prev.get(t["date"]) == s_]
            row = halves(g)
            if full:
                dd = [d for d in days if stage.get(d) == s_]
                runs_, ln = [], 0
                for d in days:
                    if stage.get(d) == s_:
                        ln += 1
                    elif ln:
                        runs_.append(ln); ln = 0
                if ln:
                    runs_.append(ln)
                f20 = [(bc[ix[d] + 20] / bc[ix[d]] - 1) * 100 for d in dd if ix[d] + 20 < len(bc)]
                row.update({"days": len(dd), "share_pct": round(len(dd) / len(days) * 100, 1), "avg_run_days": round(stt.mean(runs_), 1) if runs_ else None,
                            "kospi_next20d_avg": round(stt.mean(f20), 2) if f20 else None,
                            "코스피 120일선 위": halves([t for t in g if above120.get(t["date"])]), "코스피 120일선 아래": halves([t for t in g if not above120.get(t["date"])]),
                            "시총 3조↑": halves([t for t in g if (t["cap_eok"] or 0) >= 30000]), "시총 3조 미만": halves([t for t in g if (t["cap_eok"] or 0) < 30000]),
                            "업종 1~5위": halves([t for t in g if (t["sec_rank"] or 99) <= 5]), "업종 6위 아래": halves([t for t in g if (t["sec_rank"] or 99) > 5])})
            o["by_stage"][s_] = row
        if full:
            k120 = lambda t: above120.get(t["date"], False)  # noqa: E731
            sg = lambda t: prev.get(t["date"])  # noqa: E731
            flt = [("지금 규칙", lambda t: True), ("2단계에서만", lambda t: sg(t) == ORDER[1]), ("1·2단계(ADR 오르는 중)에서만", lambda t: sg(t) in ORDER[:2]),
                   ("2단계 + 3단계 초입(강의의 '메인 구간')", lambda t: sg(t) in ORDER[1:3]), ("3단계 후반만 빼고", lambda t: sg(t) != ORDER[3]),
                   ("코스피 120일선 위에서만(견줄 기준)", k120), ("120일선 위 + ADR 오르는 중", lambda t: k120(t) and sg(t) in ORDER[:2]),
                   ("120일선 위 + 3단계 후반 빼고", lambda t: k120(t) and sg(t) != ORDER[3])]
            o["filters"] = []
            for nm, f in flt:
                keep, drop = [t for t in brk if f(t)], [t for t in brk if not f(t)]
                a, b = [t for t in keep if t["date"] < split], [t for t in keep if t["date"] >= split]
                o["filters"].append({"name": nm, **halves(keep), "account": acct(keep), "account_old": acct(a), "account_recent": acct(b),
                                     "dropped": {"n": len(drop), **({} if not drop else {"avg_r": st(drop)["avg_r"], "old_avg_r": halves(drop)["old"]["avg_r"], "recent_avg_r": halves(drop)["recent"]["avg_r"]})}})
            last = days[-1]
            o["now"] = {"date": last, "adr": round(adr[last], 1), "stage": stage.get(last), "kospi_above_120": above120.get(last)}
            o["stage_series"] = [[d, round(adr[d], 1), stage.get(d)] for d in days][-260:]
        return o
    main = one(15, 100, True)
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "define": run_stage.__doc__.strip(), "period": [brk[0]["date"], brk[-1]["date"]], "split": split, "signals": len(brk),
           "adr_dist": {"min": round(min(adr[d] for d in days), 1), "median": round(stt.median(adr[d] for d in days), 1), "max": round(max(adr[d] for d in days), 1)},
           "main": main, "variants": [one(sw, lv, False) for sw, lv in ((10, 100), (20, 100), (15, 90), (25, 100))],
           "limits": ["단계 정의(15포인트 돌아섬 · 경계 100)는 Claude가 숫자로 옮긴 가정 — 강의는 '숫자에 갇히지 말라'고 함", "ADR은 받아 둔 전 종목(상장폐지 포함)으로 계산해 네이버·증권사 값과 다름(가운데값이 100보다 낮음)",
                      "강의의 단계별 기법(눌림·분봉 리턴·종가 매수 크기 조절)은 보지 않고 '정식 돌파 신호가 단계별로 갈리는가'만 봄", "일봉 · 신호일 종가 진입 · 업종 분류는 지금 기준",
                      "여러 정의·거르기를 견줬으므로 가장 좋은 숫자는 실제보다 좋게 보임 — 옛·최근 두 기간 모두 같은 방향인 것만 의미"],
           "seconds": round(time.time() - t0)}
    (DATA / "backtest" / f"long_stage{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"period": out["period"], "split": split, "now": main["now"], "by_stage": {k: {x: v.get(x) for x in ("n", "avg_r", "old", "recent", "share_pct", "avg_run_days")} for k, v in main["by_stage"].items()},
            "filters": [{k: f.get(k) for k in ("name", "n", "avg_r", "old", "recent", "account", "account_old", "account_recent", "dropped")} for f in main["filters"]], "seconds": out["seconds"]}


def run_sector(years=10):
    """업종 단위 압축 시험 (2026-12-22 사용자 요청, 비교 자료 — 매매 규칙은 2027-01-31까지 고정, 이 결과로 바꾸지 않는다).
    종목은 가리지 않고 '돈이 몰린 업종'만 가린 뒤, 그 업종에서 나온 정식 돌파 신호를 지금 규칙대로 사고판다. 업종 고르는 잣대 5가지(모두 Claude가 정한 가정, 시총 2천억↑ 종목 · 구성 3종목↑ 업종):
      전황식 = 강한 종목(20일 수익률 > 코스피 · 종가 > 60일선 > 120일선)을 20일 평균 거래대금 큰 순 30개로 추려 업종별 거래대금 합
      거래대금 비중 = 업종의 20일 거래대금 합 / 거래대금 급증 = 업종 거래대금 비중(20일) ÷ 비중(120일) / 20일 수익률 = 구성 종목 20일 수익률 가운데값 / 강한 종목 비율 = 구성 종목 가운데 강한 종목의 비율
    5거래일(확인용 20거래일)마다 순위를 다시 매기고 **다음 거래일부터** 쓴다(그날 종가까지의 값만). 위 N개(3·5·8) 업종의 신호만 남김 ± 코스피 120일선 위.
    견줄 기준: 지금 규칙 · 120일선 위에서만 · 주도 섹터 레이더 순위(sec_rank) 1~5·1~10위. 계좌 = 종목당 위험 2% · 동시 6% · 무작위 31번 가운데값. 옛·최근 = 날짜 절반."""
    import heapq
    import statistics as stt
    import sector_etf
    from sector_map import custom_map
    t0 = time.time()
    data, shares, names = _load(years, None, True)
    rows_of = {s["code"]: rows for s, rows in data}
    dead = {s["code"] for s, _ in data if s.get("delisted")}
    cmap = custom_map()
    ind_of = {s["code"]: (cmap.get(s["code"]) or s["industry"]) for s, _ in data if s["code"] not in dead}
    idx = {c: {r["date"]: i for i, r in enumerate(rows)} for c, rows in rows_of.items()}
    pc, pt = {}, {}
    for c, rows in rows_of.items():
        a, b, sa, sb = [0.0], [0.0], 0.0, 0.0
        for r in rows:
            sa += r["close"]; sb += r["close"] * r["volume"]; a.append(sa); b.append(sb)
        pc[c], pt[c] = a, b
    bench = sector_etf.daily("KOSPI", "코스피", 250 * 30)["rows"]
    bd = [r["date"] for r in bench]; bc = [r["close"] for r in bench]; bix = {d: i for i, d in enumerate(bd)}
    cand = json.loads((CACHE / f"long_cand_port{_sfx(years)}.json").read_text())["cand"]
    brk = sorted([{**t, "took": bool(t["be"]), "days": 0, "stop": 0.08} for t in cand if t["kind"] == "돌파" and t["exit"]], key=lambda t: t["date"])
    days = [d for d in bd if d >= brk[0]["date"]]
    split = days[len(days) // 2]
    above120 = {d: bc[bix[d]] > sum(bc[bix[d] - 119:bix[d] + 1]) / 120 for d in days}
    METHODS = ("전황식", "거래대금 비중", "거래대금 급증", "20일 수익률", "강한 종목 비율")

    def rank(d):
        i0 = bix[d]; k20 = bc[i0] / bc[i0 - 20] - 1
        mem, strong = defaultdict(list), []
        for c, ix in idx.items():
            i = ix.get(d)
            if c not in ind_of or i is None or i < 120 or not shares.get(c):
                continue
            rows = rows_of[c]; cl = rows[i]["close"]
            if shares[c] * cl / 1e8 < 2000:
                continue
            tv20 = (pt[c][i + 1] - pt[c][i - 19]) / 20; tv120 = (pt[c][i + 1] - pt[c][i - 119]) / 120
            r20 = cl / rows[i - 20]["close"] - 1
            m60 = (pc[c][i + 1] - pc[c][i - 59]) / 60; m120 = (pc[c][i + 1] - pc[c][i - 119]) / 120
            ok = r20 > k20 and cl > m60 > m120
            mem[ind_of[c]].append((tv20, tv120, r20, ok))
            if ok:
                strong.append((tv20, ind_of[c]))
        t20 = sum(x[0] for v in mem.values() for x in v) or 1; t120 = sum(x[1] for v in mem.values() for x in v) or 1
        jh = defaultdict(float)
        for tv, g in heapq.nlargest(30, strong):
            jh[g] += tv
        big = {g: v for g, v in mem.items() if len(v) >= 3}
        sc = {"전황식": dict(jh),
              "거래대금 비중": {g: sum(x[0] for x in v) for g, v in big.items()},
              "거래대금 급증": {g: (sum(x[0] for x in v) / t20) / max(sum(x[1] for x in v) / t120, 1e-9) for g, v in big.items()},
              "20일 수익률": {g: stt.median(x[2] for x in v) for g, v in big.items()},
              "강한 종목 비율": {g: sum(1 for x in v if x[3]) / len(v) for g, v in big.items()}}
        return {m: {g: k + 1 for k, g in enumerate(sorted(v, key=lambda g: -v[g]))} for m, v in sc.items()}

    rk = {}
    for step in (5, 20):
        cur, m = None, {}
        for k, d in enumerate(days):
            m[d] = cur                      # 어제까지 매긴 순위를 오늘 씀
            if k % step == 0:
                cur = rank(d)
        rk[step] = m
    grp = lambda t: ind_of.get(t["code"]) or t.get("ia_group")  # noqa: E731
    pos = lambda t, m, step=5: ((rk[step].get(t["date"]) or {}).get(m) or {}).get(grp(t), 99)  # noqa: E731
    k120 = lambda t: above120.get(t["date"], False)  # noqa: E731

    def st(ts):
        if not ts:
            return {"n": 0}
        o = {k: B.stats(ts).get(k) for k in ("n", "win_rate", "avg_r", "profit_factor")}
        a, b = [t for t in ts if t["date"] < split], [t for t in ts if t["date"] >= split]
        o["old"] = {"n": len(a), "avg_r": B.stats(a).get("avg_r") if a else None}; o["recent"] = {"n": len(b), "avg_r": B.stats(b).get("avg_r") if b else None}
        return o

    def acct(ts):
        if len(ts) < 20:
            return None
        rr = sorted((_acct_by_stop(ts, seed=k) for k in range(31)), key=lambda x: x["cagr_pct"])
        return {"cagr_median": rr[15]["cagr_pct"], "max_dd_median": sorted(x["max_dd_pct"] for x in rr)[15], "taken_median": sorted(x["taken"] for x in rr)[15]}

    combos = [("지금 규칙(정식 돌파 신호 모두)", "기준", lambda t: True), ("코스피 120일선 위에서만", "기준", k120),
              ("레이더 순위 1~5위", "기준", lambda t: (t.get("sec_rank") or 99) <= 5), ("레이더 순위 1~10위", "기준", lambda t: (t.get("sec_rank") or 99) <= 10),
              ("레이더 순위 1~5위 + 120일선 위", "기준", lambda t: (t.get("sec_rank") or 99) <= 5 and k120(t)), ("레이더 순위 1~10위 + 120일선 위", "기준", lambda t: (t.get("sec_rank") or 99) <= 10 and k120(t))]
    for m in METHODS:
        for n in (3, 5, 8):
            combos.append((f"{m} 위 {n}업종", m, lambda t, m=m, n=n: pos(t, m) <= n))
            combos.append((f"{m} 위 {n}업종 + 120일선 위", m + "+120", lambda t, m=m, n=n: pos(t, m) <= n and k120(t)))
        combos.append((f"{m} 위 5업종 + 120일선 위 (20일마다 다시 매김)", m + "+120·확인", lambda t, m=m: pos(t, m, 20) <= 5 and k120(t)))
    # 두 잣대 겹치기(가장 뜻이 다른 둘: 돈이 몰림 × 종목이 고르게 강함)
    combos.append(("거래대금 비중 위 8 ∩ 강한 종목 비율 위 8 + 120일선 위", "겹침", lambda t: pos(t, "거래대금 비중") <= 8 and pos(t, "강한 종목 비율") <= 8 and k120(t)))
    combos.append(("전황식 위 5 ∩ 레이더 1~10위 + 120일선 위", "겹침", lambda t: pos(t, "전황식") <= 5 and (t.get("sec_rank") or 99) <= 10 and k120(t)))
    out = []
    for nm, kind, f in combos:
        keep, drop = [t for t in brk if f(t)], [t for t in brk if not f(t)]
        a_, b_ = [t for t in keep if t["date"] < split], [t for t in keep if t["date"] >= split]
        o = {"name": nm, "kind": kind, **st(keep), "account": acct(keep), "account_old": acct(a_), "account_recent": acct(b_), "dropped": {k: v for k, v in st(drop).items() if k in ("n", "avg_r", "old", "recent")}}
        yr = defaultdict(list)
        for t in keep:
            yr[t["date"][:4]].append(t["r"])
        o["by_year"] = {y: {"n": len(v), "avg_r": round(sum(v) / len(v), 2)} for y, v in sorted(yr.items())}
        out.append(o)
        print(f"[업종] {nm} · n {o['n']} · R {o.get('avg_r')} (옛 {o['old']['avg_r'] if o['n'] else None} · 최근 {o['recent']['avg_r'] if o['n'] else None}) · 계좌 {(o['account'] or {}).get('cagr_median')}% (옛 {(o['account_old'] or {}).get('cagr_median')} · 최근 {(o['account_recent'] or {}).get('cagr_median')}) 낙폭 {(o['account'] or {}).get('max_dd_median')} · 빠지는 R {o['dropped'].get('avg_r')}", flush=True)
    base = next(o for o in out if o["name"] == "코스피 120일선 위에서만")
    v120 = [o for o in out if o["kind"].endswith("+120") or o["kind"].endswith("확인")]
    both = [o["name"] for o in v120 if o["n"] and (o["old"]["avg_r"] or -9) > base["old"]["avg_r"] and (o["recent"]["avg_r"] or -9) > base["recent"]["avg_r"]]
    acc_both = [o["name"] for o in v120 if o["account_old"] and o["account_recent"] and o["account_old"]["cagr_median"] > base["account_old"]["cagr_median"] and o["account_recent"]["cagr_median"] > base["account_recent"]["cagr_median"]]
    last = rk[5][days[-1]] or {}
    res = {"years": years, "period": [days[0], days[-1]], "split": split, "signals": len(brk), "methods": list(METHODS), "combos": out,
           "vs_120_only": {"variants": len(v120), "avg_r_better_both_periods": both, "account_better_both_periods": acc_both},
           "now": {"date": days[-1], "top5": {m: [g for g, k in sorted(v.items(), key=lambda x: x[1])[:5]] for m, v in last.items()}},
           "note": "비교 자료 — 매매 규칙 그대로. 잣대·숫자(30개·3종목↑·5일)는 Claude 가정. 여러 조합을 견줘 1등은 부풀려짐. 업종 분류는 지금 분류를 과거에도 씀. 과거 시총은 지금 주식 수 × 그날 종가.",
           "elapsed_sec": round(time.time() - t0)}
    (DATA / "backtest" / f"long_sector{_sfx(years)}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"vs_120_only": res["vs_120_only"], "now": res["now"], "elapsed_sec": res["elapsed_sec"]}, ensure_ascii=False, indent=1))
    return res


def run_lab(years=10):
    """처음부터 다시 찾기 — 전황식 종목 선정 × 추세추종 매수·매도를 일봉 원자료에서 새로 조립 (2026-12-22 사용자 요청, 비교 자료 — 매매 규칙은 2027-01-31까지 고정, 이 결과로 바꾸지 않는다).
    기존 '정식 돌파 신호'를 쓰지 않는다. 다섯 가지 부품을 모두 곱해(4 × 2 × 5 × 5 × 4 × 3 = 2,400가지) 계좌를 굴린다:
      종목 묶음 U: A 20일 거래대금 30위·시총 1조↑ / B 20일 거래대금 50위·시총 3천억↑ / C 오늘 거래대금 20위·시총 3천억↑ / D 전황식 테마 압축(강한 종목 가운데 20일 거래대금 50위 → 거래대금이 몰린 업종 3개 × 4종목)
      추세 조건 T: 엄격(종가 > 60일선 > 120일선 · 20일 수익률 > 코스피) / 느슨(종가 > 60일선)
      매수 E: 20일 신고가 종가 돌파 / 60일 신고가 종가 돌파 / 눌림 뒤 재상승(최근 5일 저가가 20일선 2% 안 → 오늘 종가 > 어제 고가·5일선·20일선) / 장대양봉(+5%↑ · 거래대금 20일 평균의 2배↑ · 종가가 그날 범위 위쪽 25%) / 거래대금 상위 새로 진입(오늘 10위 안 · 앞 5일은 30위 밖 · +3%↑)
      매도 X(처음 손절 −8%는 공통): 10일선 종가 이탈 / 20일선 종가 이탈 / 3R 절반 익절 + 본전 + 20일선(지금 규칙 모양) / 가장 높았던 종가에서 −15% / 5일선 이탈 또는 10일
      시장 관문 M(매수만 막음): 없음 / 코스피 20일선 위 / 60일선 위 / 120일선 위
      계좌 N: 같은 비중 3 · 5 · 10종목(빚 없음). 같은 날 후보가 많으면 그날 거래대금 큰 순.
    체결: 신호 다음 날 시가에 사고(시가가 20%↑ 뛰면 안 삼), 손절은 장중 저가로(갭이면 시가), 종가 조건 매도는 다음 날 시가. 비용 한쪽 0.115%. 날마다 종가로 계좌 평가(낙폭). 상장폐지 종목 포함.
    정직하게 고르기: ① 옛 절반 성적만 보고 위 10%를 고른 뒤 최근 절반 성적을 봄(옛 성적이 이어지는가) ② 부품마다 가운데값(두 기간 모두 좋은 부품만 믿음) ③ 그 부품으로 조립한 한 가지와 이웃 조합."""
    import heapq
    import statistics as stt
    from array import array
    from collections import deque
    from itertools import product
    import sector_etf
    from sector_map import custom_map
    t0 = time.time()
    data, shares, names = _load(years, None, True)
    cmap = custom_map()
    bench = sector_etf.daily("KOSPI", "코스피", 250 * 30)["rows"]
    first = min(rows[0]["date"] for _, rows in data)
    bd = [r["date"] for r in bench if r["date"] >= first]; bc0 = {r["date"]: r["close"] for r in bench}
    allb = [r["close"] for r in bench]; alld = [r["date"] for r in bench]; aix = {d: i for i, d in enumerate(alld)}
    kma = lambda d, n: sum(allb[aix[d] - n + 1:aix[d] + 1]) / n  # noqa: E731
    days = bd[130:]
    dix = {d: k for k, d in enumerate(days)}
    gate = {"없음": {d: True for d in days}}
    for n in (20, 60, 120):
        gate[f"코스피 {n}일선 위"] = {d: bc0[d] > kma(d, n) for d in days}
    k20 = {d: allb[aix[d]] / allb[aix[d] - 20] - 1 for d in days}
    # 종목별 배열
    ST = {}
    for s_, rows in data:
        c = s_["code"]; n = len(rows)
        o, h, l, cl, tv = (array("d", (r[k] for r in rows)) for k in ("open", "high", "low", "close"))  + (array("d", (r["close"] * r["volume"] for r in rows)),) if False else (array("d", (r["open"] or r["close"] for r in rows)), array("d", (r["high"] or r["close"] for r in rows)), array("d", (r["low"] or r["close"] for r in rows)), array("d", (r["close"] for r in rows)), array("d", (r["close"] * r["volume"] for r in rows)))
        pcl, ptv = array("d", [0.0]) , array("d", [0.0])
        sa = sb = 0.0
        for i in range(n):
            sa += cl[i]; sb += tv[i]; pcl.append(sa); ptv.append(sb)
        hh = {}
        for w in (20, 60):
            out, dq = array("d", [0.0]) * n, deque()
            for i in range(n):                       # out[i] = 앞 w일(오늘 뺌) 고가의 최고
                while dq and dq[0] < i - w:
                    dq.popleft()
                out[i] = h[dq[0]] if dq else 0.0
                while dq and h[dq[-1]] <= h[i]:
                    dq.pop()
                dq.append(i)
            hh[w] = out
        ST[c] = {"d": [r["date"] for r in rows], "ix": {r["date"]: i for i, r in enumerate(rows)}, "o": o, "h": h, "l": l, "c": cl, "tv": tv, "pc": pcl, "pt": ptv, "hh": hh,
                 "sh": shares.get(c), "name": s_["name"], "sec": None if s_.get("delisted") else (cmap.get(c) or s_.get("industry") or None)}
    print(f"[lab] 자료 준비 {round(time.time() - t0)}초 · 종목 {len(ST)} · {days[0]}~{days[-1]}", flush=True)
    # 날마다 거래대금 순위
    dday, aday = defaultdict(list), defaultdict(list)
    for c, a in ST.items():
        dts, tv, pt = a["d"], a["tv"], a["pt"]
        for i in range(120, len(dts)):
            d = dts[i]
            if d in dix and tv[i] > 0:
                dday[d].append((tv[i], c)); aday[d].append(((pt[i + 1] - pt[i - 19]) / 20, c))
    dtop = {d: [c for _, c in heapq.nlargest(30, dday[d])] for d in days}
    atop = {d: [c for _, c in heapq.nlargest(50, aday[d])] for d in days}
    del dday, aday
    US = ("A 20일 거래대금 30위·1조↑", "B 20일 거래대금 50위·3천억↑", "C 오늘 거래대금 20위", "D 전황식 테마 압축")
    TS = ("엄격", "느슨")
    ES = ("20일 신고가", "60일 신고가", "눌림 뒤 재상승", "장대양봉", "거래대금 상위 진입")
    XS = ("10일선 이탈", "20일선 이탈", "3R 절반+본전+20일선", "고점 −15%", "5일선 이탈·10일")
    MS = tuple(gate); NS = (3, 5, 10)
    ma = lambda a, i, n: (a["pc"][i + 1] - a["pc"][i + 1 - n]) / n  # noqa: E731
    sig = defaultdict(list)          # (U, T, E) → [(날 번호, 종목, 그날 거래대금)]
    last30 = {}                      # 종목 → 마지막으로 오늘 거래대금 30위 안이었던 날 번호
    for k, d in enumerate(days):
        d30 = dtop[d]; d20 = set(d30[:20]); d10 = set(d30[:10]); a50 = atop[d]; a30 = set(a50[:30]); a50s = set(a50)
        feats = {}
        for c in a50s | d20:
            a = ST[c]; i = a["ix"].get(d)
            if i is None or i < 125 or i + 1 >= len(a["d"]) or not a["sh"]:
                continue
            cl = a["c"][i]; m5, m20, m60, m120 = ma(a, i, 5), ma(a, i, 20), ma(a, i, 60), ma(a, i, 120)
            strong = cl > m60 > m120 and cl / a["c"][i - 20] - 1 > k20[d]
            feats[c] = (a, i, cl, m5, m20, m60, strong, a["sh"] * cl / 1e8)
        # D 묶음: 강한 종목(20일 거래대금 50위 안, 시총 3천억↑)의 업종별 거래대금 합 위 3업종 × 4종목
        sec = defaultdict(list)
        for c in a50:
            f = feats.get(c)
            if f and f[6] and f[7] >= 3000 and f[0]["sec"]:
                sec[f[0]["sec"]].append(((f[0]["pt"][f[1] + 1] - f[0]["pt"][f[1] - 19]), c))
        best = sorted(sec, key=lambda g: -sum(x for x, _ in sec[g]))[:3]
        dset = {c for g in best for _, c in sec[g][:4]}
        for c, (a, i, cl, m5, m20, m60, strong, cap) in feats.items():
            us = []
            if c in a30 and cap >= 10000: us.append(0)
            if c in a50s and cap >= 3000: us.append(1)
            if c in d20 and cap >= 3000: us.append(2)
            if c in dset: us.append(3)
            if not us:
                continue
            ts = [1] if cl > m60 else []
            if strong: ts.append(0)
            if not ts:
                continue
            pcl_, hi, lo, tvd = a["c"][i - 1], a["h"][i], a["l"][i], a["tv"][i]
            es = []
            if cl > a["hh"][20][i]: es.append(0)
            if cl > a["hh"][60][i]: es.append(1)
            if cl > m20 and cl > m5 and cl > a["h"][i - 1] and min(a["l"][j] / ma(a, j, 20) for j in range(i - 5, i)) <= 1.02: es.append(2)
            if cl / pcl_ >= 1.05 and tvd >= 2 * (a["pt"][i] - a["pt"][i - 20]) / 20 and hi > lo and (cl - lo) / (hi - lo) >= 0.75 and cl > m20: es.append(3)
            if c in d10 and cl / pcl_ >= 1.03 and k - last30.get(c, -99) > 5: es.append(4)
            for u in us:
                for t in ts:
                    for e in es:
                        sig[(u, t, e)].append((k, c, tvd))
        for c in d30:
            last30[c] = k
    print(f"[lab] 신호 만들기 {round(time.time() - t0)}초 · 묶음 {len(sig)} · 신호 합계 {sum(len(v) for v in sig.values())}", flush=True)

    C1 = 0.00115
    tcache = {}
    def trade(c, k, x):
        """신호일 k(전체 날 번호) 다음 날 시가 매수 → 매도 규칙 x. 돌려줌: (산 날 번호, 산 값, [(판 날 번호, 비율, 판 값)])"""
        key = (c, k, x)
        if key in tcache:
            return tcache[key]
        a = ST[c]; i = a["ix"][days[k]]; e = i + 1; n = len(a["d"])
        P = a["o"][e]
        if P > a["c"][i] * 1.2 or a["d"][e] not in dix:
            tcache[key] = None
            return None
        stop, legs, left, top_c, took = P * 0.92, [], 1.0, P, False
        o, h, l, cl = a["o"], a["h"], a["l"], a["c"]
        j = e
        while True:
            if l[j] <= stop:
                legs.append((j, left, min(o[j], stop) if j > e else stop)); break
            if x == 2 and not took and h[j] >= P * 1.24:
                legs.append((j, 0.5, max(o[j], P * 1.24) if j > e else P * 1.24)); left, took, stop = 0.5, True, P
            top_c = max(top_c, cl[j])
            out = (cl[j] < ma(a, j, 10)) if x == 0 else (cl[j] < ma(a, j, 20)) if x in (1, 2) else (cl[j] < top_c * 0.85) if x == 3 else (cl[j] < ma(a, j, 5) or j - e >= 9)
            if j + 1 >= n:
                legs.append((j, left, cl[j])); break
            if out:
                legs.append((j + 1, left, o[j + 1])); break
            j += 1
        dd = a["d"]
        res = (dix[dd[e]], P, [(dix.get(dd[jj], len(days) - 1), fr, pr) for jj, fr, pr in legs])
        tcache[key] = res
        return res

    half = len(days) // 2
    yrs_all = (datetime.strptime(days[-1], "%Y%m%d") - datetime.strptime(days[0], "%Y%m%d")).days / 365
    yrs_a = (datetime.strptime(days[half], "%Y%m%d") - datetime.strptime(days[0], "%Y%m%d")).days / 365
    yrs_b = yrs_all - yrs_a

    def seg(eq, a, b, yrs):
        base = eq[a - 1] if a else 1.0
        peak, mdd = base, 0.0
        for v in eq[a:b]:
            if v > peak: peak = v
            elif v / peak - 1 < mdd: mdd = v / peak - 1
        return round(((eq[b - 1] / base) ** (1 / yrs) - 1) * 100, 1), round(mdd * 100, 1)

    def sim(trs, g, N, want_eq=False):
        """trs = 산 날 번호별 [(거래대금, 신호일 번호, 종목, 산 값, legs)]. 같은 비중 N종목 · 날마다 종가 평가."""
        cash, pos, eq, last_px, ntr, wins, rets, held = 1.0, {}, [], {}, 0, 0, 0.0, 0
        equity = 1.0
        for k, d in enumerate(days):
            for tvd, ks, c, P, legs in trs.get(k, ()):
                if len(pos) >= N or c in pos or not g[days[ks]]:
                    continue
                amt = min(equity / N, cash)
                if amt <= 0:
                    continue
                pos[c] = [amt / (P * (1 + C1)), 1.0, legs, 0, amt, 0.0]; cash -= amt; ntr += 1
            for c in list(pos):
                p_ = pos[c]
                while p_[3] < len(p_[2]) and p_[2][p_[3]][0] <= k:
                    _, fr, pr = p_[2][p_[3]]
                    got = p_[0] * fr * pr * (1 - C1); cash += got; p_[5] += got; p_[1] -= fr; p_[3] += 1
                if p_[3] >= len(p_[2]):
                    r_ = p_[5] / p_[4] - 1; rets += r_; wins += r_ > 0; del pos[c]
            v = cash
            for c, p_ in pos.items():
                a = ST[c]; i = a["ix"].get(d)
                px = a["c"][i] if i is not None else last_px.get(c, 0.0)
                last_px[c] = px; v += p_[0] * p_[1] * px
            equity = v; eq.append(v); held += len(pos)
        allr, alld_ = seg(eq, 0, len(eq), yrs_all); ar, ad = seg(eq, 0, half, yrs_a); br, bdn = seg(eq, half, len(eq), yrs_b)
        done = max(1, ntr - len(pos))
        o = {"cagr": allr, "mdd": alld_, "old": ar, "old_mdd": ad, "recent": br, "recent_mdd": bdn, "trades": ntr, "win": round(wins / done * 100, 1), "avg_ret": round(rets / done * 100, 2), "avg_pos": round(held / len(days), 2)}
        if want_eq:
            o["eq"] = eq
        return o

    keq = [bc0[d] / bc0[days[0]] for d in days]
    kall, kmdd = seg(keq, 0, len(keq), yrs_all); ka, _ = seg(keq, 0, half, yrs_a); kb, _ = seg(keq, half, len(keq), yrs_b)
    res = []
    for (u, t, e), lst in sorted(sig.items()):
        for x in range(len(XS)):
            trs = defaultdict(list)
            for k, c, tvd in lst:
                tr = trade(c, k, x)
                if tr:
                    trs[tr[0]].append((tvd, k, c, tr[1], tr[2]))
            for kk in trs:
                trs[kk].sort(key=lambda z: -z[0])
            for m in MS:
                for N in NS:
                    res.append({"U": US[u], "T": TS[t], "E": ES[e], "X": XS[x], "M": m, "N": N, **sim(trs, gate[m], N)})
        print(f"[lab] {US[u]} · {TS[t]} · {ES[e]} 끝 · {round(time.time() - t0)}초", flush=True)
    for r in res:
        r["score_old"] = round(r["old"] / max(5.0, -r["old_mdd"]), 3); r["score_recent"] = round(r["recent"] / max(5.0, -r["recent_mdd"]), 3)
    ok = [r for r in res if r["trades"] >= 100]
    med = lambda xs: round(stt.median(xs), 1) if xs else None  # noqa: E731
    # ① 옛 성적으로 고른 위 10% → 최근 성적
    by_old = sorted(ok, key=lambda r: -r["score_old"]); top = by_old[:max(1, len(ok) // 10)]
    def rankcorr(xs, ys):
        rx = {i: r for r, i in enumerate(sorted(range(len(xs)), key=lambda i: xs[i]))}; ry = {i: r for r, i in enumerate(sorted(range(len(ys)), key=lambda i: ys[i]))}
        n = len(xs); return round(1 - 6 * sum((rx[i] - ry[i]) ** 2 for i in range(n)) / (n * (n * n - 1)), 3)
    persist = {"configs": len(res), "with_100_trades": len(ok), "kospi": {"cagr": kall, "old": ka, "recent": kb, "mdd": kmdd},
               "all_median": {"old": med([r["old"] for r in ok]), "recent": med([r["recent"] for r in ok]), "mdd": med([r["mdd"] for r in ok])},
               "beat_kospi_both_pct": round(sum(1 for r in ok if r["old"] > ka and r["recent"] > kb) / len(ok) * 100, 1),
               "top10pct_by_old": {"n": len(top), "old_median": med([r["old"] for r in top]), "recent_median": med([r["recent"] for r in top]), "recent_min": min(r["recent"] for r in top), "recent_max": max(r["recent"] for r in top),
                                   "recent_beat_kospi_pct": round(sum(1 for r in top if r["recent"] > kb) / len(top) * 100, 1), "recent_mdd_median": med([r["recent_mdd"] for r in top])},
               "rank_corr_old_vs_recent": rankcorr([r["score_old"] for r in ok], [r["score_recent"] for r in ok])}
    # ② 부품마다 가운데값
    parts = {}
    for dim, vals in (("U", US), ("T", TS), ("E", ES), ("X", XS), ("M", MS), ("N", NS)):
        parts[dim] = [{"value": v, "n": len(g), "old": med([r["old"] for r in g]), "recent": med([r["recent"] for r in g]), "cagr": med([r["cagr"] for r in g]), "mdd": med([r["mdd"] for r in g]),
                       "beat_both_pct": round(sum(1 for r in g if r["old"] > ka and r["recent"] > kb) / max(1, len(g)) * 100, 1)} for v in vals for g in [[r for r in ok if r[dim] == v]]]
    # ③ 두 기간 모두 가운데값이 가장 좋은 부품(두 기간 순위 합이 가장 작은 값)으로 조립
    pick = {}
    for dim, rows in parts.items():
        ro = {r["value"]: k for k, r in enumerate(sorted(rows, key=lambda r: -(r["old"] or -99)))}; rr = {r["value"]: k for k, r in enumerate(sorted(rows, key=lambda r: -(r["recent"] or -99)))}
        pick[dim] = min(rows, key=lambda r: (ro[r["value"]] + rr[r["value"]], -(r["beat_both_pct"])))["value"]
    find = lambda **kw: [r for r in res if all(r[k] == v for k, v in kw.items())]  # noqa: E731
    built = find(**pick)[0]
    neigh = []
    for dim, vals in (("U", US), ("T", TS), ("E", ES), ("X", XS), ("M", MS), ("N", NS)):
        for v in vals:
            if v != pick[dim]:
                r = find(**{**pick, dim: v})[0]
                neigh.append({"changed": dim, "to": v, **{k: r[k] for k in ("cagr", "mdd", "old", "recent", "trades")}})
    # 조립한 것 자세히: 해마다 · 베타
    u, t, e, x = US.index(pick["U"]), TS.index(pick["T"]), ES.index(pick["E"]), XS.index(pick["X"])
    trs = defaultdict(list); tl = []
    for k, c, tvd in sig[(u, t, e)]:
        tr = trade(c, k, x)
        if tr:
            trs[tr[0]].append((tvd, k, c, tr[1], tr[2])); tl.append((k, c, tr))
    for kk in trs:
        trs[kk].sort(key=lambda z: -z[0])
    det = sim(trs, gate[pick["M"]], pick["N"], True); eq = det.pop("eq")
    by_year = {}
    for y in sorted({d[:4] for d in days}):
        ks = [k for k, d in enumerate(days) if d[:4] == y]
        b0 = eq[ks[0] - 1] if ks[0] else 1.0; kb0 = keq[ks[0] - 1] if ks[0] else 1.0
        by_year[y] = {"system": round((eq[ks[-1]] / b0 - 1) * 100, 1), "kospi": round((keq[ks[-1]] / kb0 - 1) * 100, 1)}
    xr = [keq[k] / keq[k - 1] - 1 for k in range(1, len(days))]; yr_ = [eq[k] / eq[k - 1] - 1 for k in range(1, len(days))]
    mx, my = sum(xr) / len(xr), sum(yr_) / len(yr_)
    beta = sum((a - mx) * (b - my) for a, b in zip(xr, yr_)) / sum((a - mx) ** 2 for a in xr)
    recent_sig = [{"date": days[k], "stock": ST[c]["name"], "gate_ok": gate[pick["M"]][days[k]]} for k, c, _ in sorted(tl)[-12:]]
    built_out = {"pick": pick, **{k: built[k] for k in ("cagr", "mdd", "old", "old_mdd", "recent", "recent_mdd", "trades", "win", "avg_ret", "avg_pos")}, "trades_per_year": round(built["trades"] / yrs_all, 1),
                 "beta": round(beta, 2), "alpha_yr_pct": round((my - beta * mx) * 250 * 100, 1), "by_year": by_year, "neighbours": neigh, "recent_signals": recent_sig}
    best_both = sorted(ok, key=lambda r: -min(r["score_old"], r["score_recent"]))[:15]
    out = {"years": years, "period": [days[0], days[-1]], "split": days[half], "persistence": persist, "parts": parts, "built": built_out,
           "top_by_worse_half": [{k: r[k] for k in ("U", "T", "E", "X", "M", "N", "cagr", "mdd", "old", "recent", "trades")} for r in best_both],
           "top_by_old": [{k: r[k] for k in ("U", "T", "E", "X", "M", "N", "cagr", "mdd", "old", "recent", "trades")} for r in by_old[:15]],
           "all": [{k: r[k] for k in ("U", "T", "E", "X", "M", "N", "cagr", "mdd", "old", "old_mdd", "recent", "recent_mdd", "trades", "win", "avg_ret", "avg_pos")} for r in res],
           "note": "비교 자료 — 매매 규칙 그대로. 2,400가지를 견줬으므로 'top_by_worse_half'·'top_by_old'의 숫자는 부풀려져 있음(믿을 것은 persistence와 parts). 업종 분류는 지금 것을 과거에도 씀 · 과거 시총은 어림값 · 일봉만(장중 순서 모름: 손절을 먼저 봄) · 상·하한가로 못 사고 못 파는 날은 반영 못 함.",
           "elapsed_sec": round(time.time() - t0)}
    (DATA / "backtest" / f"long_lab{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: out[k] for k in ("period", "split", "persistence", "parts", "built", "top_by_worse_half", "elapsed_sec")}, ensure_ascii=False, indent=1))
    return out


def run_lab_deep(years=10):
    """--lab에서 두 기간 모두 좋았던 한 무리('돈이 몰린 날의 신고가')를 흔들어 보기 (2026-12-22, 비교 자료 — 매매 규칙 그대로).
    기본형: 오늘 거래대금 20위 안 · 시총 3천억↑ · 종가 > 60일선 > 120일선 · 20일 수익률 > 코스피 · 종가가 앞 60일 고가를 넘음 · 코스피 120일선 위 → 다음 날 시가 매수,
            처음 손절 −8%(장중) · 20일선 종가 이탈 시 다음 날 시가 매도 · 같은 비중 5종목 · 비용 한쪽 0.115%.
    ① 한 가지씩 바꿔 봄(순위 폭·시총·신고가 기간·손절·매도·관문·종목 수·체결·비용·순서) ② 재료 빼 보기(무엇이 효과를 만드나) ③ 세 토막·해마다·거래 통계·큰 수익 5건 빼기·코스피 대비 베타."""
    import heapq
    import random
    import statistics as stt
    from array import array
    from collections import deque
    import sector_etf
    t0 = time.time()
    data, shares, names = _load(years, None, True)
    bench = sector_etf.daily("KOSPI", "코스피", 250 * 30)["rows"]
    first = min(rows[0]["date"] for _, rows in data)
    bd = [r["date"] for r in bench if r["date"] >= first]; bc0 = {r["date"]: r["close"] for r in bench}
    allb = [r["close"] for r in bench]; aix = {r["date"]: i for i, r in enumerate(bench)}
    kma = lambda d, n: sum(allb[aix[d] - n + 1:aix[d] + 1]) / n  # noqa: E731
    days = bd[130:]; dix = {d: k for k, d in enumerate(days)}
    gate = {0: {d: True for d in days}, **{n: {d: bc0[d] > kma(d, n) for d in days} for n in (20, 60, 120)}}
    k20 = {d: allb[aix[d]] / allb[aix[d] - 20] - 1 for d in days}
    ST = {}
    for s_, rows in data:
        n = len(rows)
        o, h, l, cl = (array("d", (r[k] or r["close"] for r in rows)) for k in ("open", "high", "low", "close"))
        tv = array("d", (r["close"] * r["volume"] for r in rows))
        pcl = array("d", [0.0]); sa = 0.0
        for i in range(n):
            sa += cl[i]; pcl.append(sa)
        hh = {}
        for w in (20, 60, 120):
            out, dq = array("d", [0.0]) * n, deque()
            for i in range(n):
                while dq and dq[0] < i - w:
                    dq.popleft()
                out[i] = h[dq[0]] if dq else 0.0
                while dq and h[dq[-1]] <= h[i]:
                    dq.pop()
                dq.append(i)
            hh[w] = out
        ST[s_["code"]] = {"d": [r["date"] for r in rows], "ix": {r["date"]: i for i, r in enumerate(rows)}, "o": o, "h": h, "l": l, "c": cl, "tv": tv, "pc": pcl, "hh": hh, "sh": shares.get(s_["code"]), "name": s_["name"]}
    ma = lambda a, i, n: (a["pc"][i + 1] - a["pc"][i + 1 - n]) / n  # noqa: E731
    dday = defaultdict(list)
    for c, a in ST.items():
        for i in range(125, len(a["d"]) - 1):
            if a["d"][i] in dix and a["tv"][i] > 0 and a["sh"]:
                dday[a["d"][i]].append((a["tv"][i], c))
    KMAX = 300
    rows_ = []       # (날 번호, 종목, 거래대금 순위, 시총, 엄격, 느슨, 신고가20, 60, 120, 거래대금)
    for k, d in enumerate(days):
        for rank, (tvd, c) in enumerate(heapq.nlargest(KMAX, dday[d]), 1):
            a = ST[c]; i = a["ix"][d]; cl = a["c"][i]; m60, m120 = ma(a, i, 60), ma(a, i, 120)
            if cl <= m60:
                continue
            nh = tuple(cl > a["hh"][w][i] for w in (20, 60, 120))
            if not nh[0]:
                continue
            lo, hi = a["l"], a["h"]
            r20 = (max(hi[i - 20:i]) - min(lo[i - 20:i])) / cl; r60 = (max(hi[i - 60:i]) - min(lo[i - 60:i])) / cl
            rows_.append((k, c, rank, a["sh"] * cl / 1e8, m60 > m120 and cl / a["c"][i - 20] - 1 > k20[d], nh, tvd, r20, r20 / r60 if r60 else 1.0))
    del dday
    print(f"[deep] 준비 {round(time.time() - t0)}초 · 후보 {len(rows_)}", flush=True)
    tcache = {}
    def trade(c, k, x, stop_pct, fill, lowd=None, maxd=None, fail=None, W=60):
        """lowd = 최근 lowd일(신호일 포함) 저가를 손절가로, maxd = 그 손절까지 거리가 이보다 멀면 안 삼, fail = 산 뒤 fail일 안에 종가가 넘은 선(앞 W일 고가) 아래로 돌아오면 다음 날 시가 매도"""
        key = (c, k, x, stop_pct, fill, lowd, maxd, fail, W)
        if key in tcache:
            return tcache[key]
        a = ST[c]; i = a["ix"][days[k]]; n = len(a["d"]); o, h, l, cl = a["o"], a["h"], a["l"], a["c"]
        if fill == "close":
            e, P, j0 = i, cl[i], i + 1          # 그날 종가에 삼 → 손절·매도 판단은 다음 날부터
        else:
            e, P, j0 = i + 1, o[i + 1], i + 1
        if a["d"][i + 1] not in dix:
            tcache[key] = None; return None
        stop, legs, left, top_c, took = P * (1 - stop_pct), [], 1.0, P, False
        if lowd:
            stop = min(l[i - lowd + 1:i + 1])
            if stop >= P or (maxd and 1 - stop / P > maxd):
                tcache[key] = None; return None
            stop_pct = 1 - stop / P
        level = a["hh"][W][i]
        j = j0
        while True:
            first_bar = (j == e)
            if l[j] <= stop:
                legs.append((j, left, stop if first_bar else min(o[j], stop))); break
            if x == "3R" and not took and h[j] >= P * (1 + 3 * stop_pct):
                legs.append((j, 0.5, P * (1 + 3 * stop_pct) if first_bar else max(o[j], P * (1 + 3 * stop_pct)))); left, took, stop = 0.5, True, P
            top_c = max(top_c, cl[j])
            out = (cl[j] < ma(a, j, 10)) if x == "10" else (cl[j] < top_c * 0.85) if x == "hi15" else (cl[j] < ma(a, j, 20))
            if fail and j - j0 < fail and cl[j] < level:
                out = True
            if j + 1 >= n:
                legs.append((j, left, cl[j])); break
            if out:
                legs.append((j + 1, left, o[j + 1])); break
            j += 1
        dd = a["d"]
        res = (dix[dd[e]], P, [(dix.get(dd[jj], len(days) - 1), fr, pr) for jj, fr, pr in legs], o[i + 1] / cl[i] - 1, stop_pct)
        tcache[key] = res
        return res

    def seg(eq, a, b):
        base = eq[a - 1] if a else 1.0
        yrs = max(0.3, (datetime.strptime(days[b - 1], "%Y%m%d") - datetime.strptime(days[a], "%Y%m%d")).days / 365)
        peak, mdd = base, 0.0
        for v in eq[a:b]:
            if v > peak: peak = v
            elif v / peak - 1 < mdd: mdd = v / peak - 1
        return round(((eq[b - 1] / base) ** (1 / yrs) - 1) * 100, 1), round(mdd * 100, 1)
    half = len(days) // 2; third = len(days) // 3
    keq = [bc0[d] / bc0[days[0]] for d in days]

    BASE = dict(K=20, cap=3000, strict=True, W=60, x="20", stop=0.08, g=120, N=5, fill="open", cost=0.00115, seed=None, gap=None, exit_gate=False, lowd=None, maxd=None, fail=None, r20=None, squeeze=None, risk=None, capw=0.3)
    def run_one(detail=False, **kw):
        p = {**BASE, **kw}; wi = {20: 0, 60: 1, 120: 2}[p["W"]]
        trs = defaultdict(list)
        for k, c, rank, cap, strict, nh, tvd, r20, sq in rows_:
            if rank > p["K"] or cap < p["cap"] or (p["strict"] and not strict) or not nh[wi] or not gate[p["g"]][days[k]]:
                continue
            if (p["r20"] and r20 > p["r20"]) or (p["squeeze"] and sq > p["squeeze"]):
                continue
            tr = trade(c, k, p["x"], p["stop"], p["fill"], p["lowd"], p["maxd"], p["fail"], p["W"])
            if tr and (p["gap"] is None or tr[3] <= p["gap"]) and tr[3] <= 0.2:
                trs[tr[0]].append((tvd, c, tr[1], tr[2], tr[4]))
        rnd = random.Random(p["seed"]) if p["seed"] is not None else None
        C1 = p["cost"]; N = p["N"]
        cash, pos, eq, last_px, equity, log, held = 1.0, {}, [], {}, 1.0, [], 0
        for k, d in enumerate(days):
            if p["exit_gate"] and pos and k and not gate[p["g"]][days[k - 1]]:      # 어제 코스피가 관문 아래로 마감 → 오늘 시가에 모두 정리
                for c in list(pos):
                    a = ST[c]; i = a["ix"].get(d)
                    if i is None:
                        continue
                    p_ = pos.pop(c); got = p_[0] * p_[1] * a["o"][i] * (1 - C1); cash += got; p_[5] += got
                    log.append((p_[6], k, c, p_[5] / p_[4] - 1))
            lst = trs.get(k, ())
            for tvd, c, P, legs, dist in (sorted(lst, key=lambda z: rnd.random()) if rnd else sorted(lst, key=lambda z: -z[0])):
                if len(pos) >= N or c in pos:
                    continue
                amt = min(equity * min(p["capw"], p["risk"] / max(dist, 0.005)), cash) if p["risk"] else min(equity / N, cash)
                if amt <= 0:
                    continue
                pos[c] = [amt / (P * (1 + C1)), 1.0, legs, 0, amt, 0.0, k]; cash -= amt
            for c in list(pos):
                p_ = pos[c]
                while p_[3] < len(p_[2]) and p_[2][p_[3]][0] <= k:
                    _, fr, pr = p_[2][p_[3]]
                    got = p_[0] * fr * pr * (1 - C1); cash += got; p_[5] += got; p_[1] -= fr; p_[3] += 1
                if p_[3] >= len(p_[2]):
                    log.append((p_[6], k, c, p_[5] / p_[4] - 1)); del pos[c]
            v = cash
            for c, p_ in pos.items():
                a = ST[c]; i = a["ix"].get(d)
                px = a["c"][i] if i is not None else last_px.get(c, 0.0)
                last_px[c] = px; v += p_[0] * p_[1] * px
            equity = v; eq.append(v); held += len(pos)
        allr, mdd = seg(eq, 0, len(eq)); a_, _ = seg(eq, 0, half); b_, _ = seg(eq, half, len(eq))
        rr = [x[3] for x in log]
        o = {"cagr": allr, "mdd": mdd, "old": a_, "recent": b_, "trades": len(log), "win": round(sum(1 for r in rr if r > 0) / max(1, len(rr)) * 100, 1), "avg_ret": round(sum(rr) / max(1, len(rr)) * 100, 2), "avg_pos": round(held / len(days), 2)}
        if detail:
            o["thirds"] = [seg(eq, 0, third)[0], seg(eq, third, 2 * third)[0], seg(eq, 2 * third, len(eq))[0]]
            by_year = {}
            for y in sorted({d[:4] for d in days}):
                ks = [k for k, d in enumerate(days) if d[:4] == y]; b0 = eq[ks[0] - 1] if ks[0] else 1.0; kb0 = keq[ks[0] - 1] if ks[0] else 1.0
                ty = [x[3] for x in log if days[x[0]][:4] == y]
                by_year[y] = {"system": round((eq[ks[-1]] / b0 - 1) * 100, 1), "kospi": round((keq[ks[-1]] / kb0 - 1) * 100, 1), "trades": len(ty), "avg_ret": round(sum(ty) / len(ty) * 100, 2) if ty else None, "win": round(sum(1 for r in ty if r > 0) / len(ty) * 100) if ty else None}
            o["by_year"] = by_year
            xr = [keq[k] / keq[k - 1] - 1 for k in range(1, len(days))]; yr_ = [eq[k] / eq[k - 1] - 1 for k in range(1, len(days))]
            mx, my = sum(xr) / len(xr), sum(yr_) / len(yr_)
            beta = sum((a - mx) * (b - my) for a, b in zip(xr, yr_)) / sum((a - mx) ** 2 for a in xr)
            o["beta"] = round(beta, 2); o["alpha_yr_pct"] = round((my - beta * mx) * 250 * 100, 1)
            sd = stt.stdev(rr); o["t_stat"] = round(sum(rr) / len(rr) / (sd / len(rr) ** 0.5), 2)
            for nm, sub in (("old", [x[3] for x in log if x[0] < half]), ("recent", [x[3] for x in log if x[0] >= half])):
                o["t_" + nm] = round(sum(sub) / len(sub) / (stt.stdev(sub) / len(sub) ** 0.5), 2); o["avg_ret_" + nm] = round(sum(sub) / len(sub) * 100, 2)
            srt = sorted(rr); o["avg_ret_without_top5"] = round(sum(srt[:-5]) / (len(srt) - 5) * 100, 2); o["avg_ret_without_top5pct"] = round(sum(srt[:int(len(srt) * 0.95)]) / int(len(srt) * 0.95) * 100, 2)
            o["avg_win_pct"] = round(stt.mean([r for r in rr if r > 0]) * 100, 1); o["avg_loss_pct"] = round(stt.mean([r for r in rr if r <= 0]) * 100, 1)
            o["hold_days_median"] = stt.median([x[1] - x[0] for x in log]); o["trades_per_year"] = round(len(log) / ((datetime.strptime(days[-1], "%Y%m%d") - datetime.strptime(days[0], "%Y%m%d")).days / 365), 1)
            streak = cur = 0
            for r in rr:
                cur = cur + 1 if r <= 0 else 0; streak = max(streak, cur)
            o["max_losing_streak"] = streak
            uw = cur = 0; peak = 0.0
            for v in eq:
                if v >= peak: peak, cur = v, 0
                else: cur += 1; uw = max(uw, cur)
            o["longest_underwater_days"] = uw
            o["last_trades"] = [{"buy": days[x[0]], "sell": days[x[1]], "stock": ST[x[2]]["name"], "ret_pct": round(x[3] * 100, 1)} for x in log[-15:]]
            o["open_now"] = [{"stock": ST[c]["name"], "bought": days[p_[6]]} for c, p_ in pos.items()]
        return o
    base = run_one(True)
    print("[deep] 기본형", {k: v for k, v in base.items() if k not in ("by_year", "last_trades")}, flush=True)
    sens = []
    def add(label, **kw):
        r = run_one(**kw); sens.append({"change": label, **{k: r[k] for k in ("cagr", "mdd", "old", "recent", "trades", "win", "avg_ret")}})
        print(f"[deep] {label} · 연 {r['cagr']}% (옛 {r['old']} · 최근 {r['recent']}) 낙폭 {r['mdd']} · 거래 {r['trades']}", flush=True)
    for K in (5, 10, 15, 30, 50, 100, 300): add(f"거래대금 순위 {K}위 안", K=K)
    for cap in (2000, 10000, 30000): add(f"시총 {cap}억↑", cap=cap)
    for W in (20, 120): add(f"{W}일 신고가", W=W)
    for st_ in (0.05, 0.06, 0.10, 0.12, 0.15): add(f"손절 −{int(st_ * 100)}%", stop=st_)
    for x, nm in (("10", "10일선 이탈"), ("3R", "3R 절반+본전+20일선"), ("hi15", "고점 −15%")): add(f"매도 {nm}", x=x)
    for g in (0, 20, 60): add(f"관문 {'없음' if not g else f'코스피 {g}일선'}", g=g)
    add("관문 120일선 + 깨지면 다음 날 모두 정리", exit_gate=True); add("관문 60일선 + 깨지면 다음 날 모두 정리", g=60, exit_gate=True)
    for N in (3, 4, 8, 10): add(f"{N}종목", N=N)
    add("그날 종가에 삼", fill="close"); add("비용 2배(한쪽 0.23%)", cost=0.0023); add("비용 4배(한쪽 0.46%)", cost=0.0046)
    add("다음 날 시가가 +5% 넘게 뛰면 안 삼", gap=0.05); add("다음 날 시가가 +3% 넘게 뛰면 안 삼", gap=0.03)
    add("추세 조건 느슨(60일선 위만)", strict=False)
    add("재료 빼기: 거래대금 순위 없음(300위) + 관문 없음", K=300, g=0); add("재료 빼기: 추세 느슨 + 관문 없음", strict=False, g=0)
    rs = sorted((run_one(seed=k) for k in range(41)), key=lambda r: r["cagr"])
    order = {"random_order_41": {"cagr_min": rs[0]["cagr"], "cagr_median": rs[20]["cagr"], "cagr_max": rs[-1]["cagr"], "old_median": sorted(r["old"] for r in rs)[20], "recent_median": sorted(r["recent"] for r in rs)[20], "mdd_median": sorted(r["mdd"] for r in rs)[20]}}
    print("[deep] 같은 날 후보 순서를 무작위로", order, flush=True)
    # 블로그(알바트로스) 글의 세 가지를 얹어 봄 (2026-12-24 사용자 요청): 가까운 손절 자리 · 돌파 실패 빨리 자르기 · 좁아진 뒤 돌파. 잡음이 커서 '같은 날 후보 순서 무작위 15번의 가운데값'도 함께.
    alba = []
    def addm(label, **kw):
        r = run_one(**kw); rs_ = [run_one(seed=k, **kw) for k in range(15)]
        md = lambda key: sorted(x[key] for x in rs_)[7]  # noqa: E731
        o = {"change": label, **{k: r[k] for k in ("cagr", "mdd", "old", "recent", "trades", "win", "avg_ret", "avg_pos")}, "rand_median": {k: md(k) for k in ("cagr", "old", "recent", "mdd")}, "rand_min": min(x["cagr"] for x in rs_), "rand_max": max(x["cagr"] for x in rs_)}
        alba.append(o)
        print(f"[alba] {label} · 연 {r['cagr']}% (옛 {r['old']} · 최근 {r['recent']}) 낙폭 {r['mdd']} · 거래 {r['trades']} 승 {r['win']}% 평균 {r['avg_ret']}% || 무작위 가운데 {o['rand_median']['cagr']}% (옛 {o['rand_median']['old']} · 최근 {o['rand_median']['recent']}) 낙폭 {o['rand_median']['mdd']} [{o['rand_min']}~{o['rand_max']}]", flush=True)
    addm("기본형(손절 −8% · 5종목)")
    for L in (3, 5, 10):
        addm(f"① 손절 = 최근 {L}일 저가(거리 제한 없음)", lowd=L)
        for mx in (0.04, 0.06, 0.08):
            addm(f"① 손절 = 최근 {L}일 저가 · {int(mx * 100)}% 안일 때만", lowd=L, maxd=mx)
    for L, mx in ((3, 0.06), (5, 0.06), (5, 0.08), (10, 0.08)):
        addm(f"①′ 같은 위험으로 크게: 최근 {L}일 저가 손절 · {int(mx * 100)}% 안 · 한 건 위험 1.5% · 한 종목 30%까지 · 10종목까지", lowd=L, maxd=mx, risk=0.015, N=10)
    addm("①′ 견줄 기준: −8% 손절 · 한 건 위험 1.5%(= 한 종목 19%) · 10종목까지", risk=0.015, N=10)
    for M in (2, 3, 5, 10):
        addm(f"② 산 뒤 {M}일 안에 종가가 넘은 선 아래로 돌아오면 매도", fail=M)
    for th in (0.15, 0.20, 0.30):
        addm(f"③ 돌파 전 20일 움직임 폭 {int(th * 100)}% 안", r20=th)
    for th in (0.5, 0.7):
        addm(f"③ 돌파 전 20일 폭이 60일 폭의 {int(th * 100)}% 안", squeeze=th)
    addm("①+② 최근 5일 저가 손절(8% 안) + 3일 안 실패 매도", lowd=5, maxd=0.08, fail=3)
    addm("①+②+③ 위 + 20일 폭 30% 안", lowd=5, maxd=0.08, fail=3, r20=0.30)
    kall, kmdd = seg(keq, 0, len(keq)); ka, _ = seg(keq, 0, half); kb, _ = seg(keq, half, len(keq))
    out = {"years": years, "period": [days[0], days[-1]], "split": days[half], "kospi": {"cagr": kall, "mdd": kmdd, "old": ka, "recent": kb}, "base_rule": {k: v for k, v in BASE.items()}, "base": base, "sensitivity": sens, "alba": alba, **order,
           "note": "비교 자료 — 매매 규칙 그대로. 이 기본형은 2,400가지(--lab) 가운데 두 기간 모두 좋았던 무리에서 고른 것이라 숫자가 부풀려져 있음. 일봉만 · 상·하한가 체결 불가 반영 못 함 · 과거 시총 어림값.", "elapsed_sec": round(time.time() - t0)}
    (DATA / "backtest" / f"long_lab_deep{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"by_year": base["by_year"], "last_trades": base["last_trades"], "open_now": base["open_now"], "kospi": out["kospi"], "elapsed_sec": out["elapsed_sec"]}, ensure_ascii=False))
    return out


def run_align(years=10, earn="q"):
    """이익이 받쳐 주는 종목 가운데 주봉 정배열(4·13·26·52주선)이 완성된 종목 (2026-12-26 사용자 요청 — 책 원고 「주도주 교체의 법칙」 1~3장 확인, 비교 자료 · 매매 규칙 그대로).
    책은 연 100%↑ 오른 60종목을 먼저 고른 뒤 정배열·이익을 봤다. 여기서는 그때 알 수 있던 값으로 앞에서부터 본다(시총 2천억↑, 상장폐지 포함).
    이익 ○ = 그날까지 발표된 가장 최근 분기 영업이익이 1년 전 같은 분기보다 +20%↑이거나 흑자 전환(DART 분기·반기·사업보고서, 받아 둔 것 data/cache/dart_fin — 접수일부터 앎, 늦은 정정은 법정 기한으로).
    정배열 ○ = 주봉 종가의 4주 > 13주 > 26주 > 52주 평균.
    ① 네 칸(4주에 한 번 뽑은 모든 종목·주): 이익 ○✕ × 정배열 ○✕ ② 사건 = 두 조건이 처음 함께 갖춰진 주(앞 13주 동안 함께인 적 없음) → 다음 거래일 시가에 산 것으로 보고 65·130·250거래일 뒤, 코스피 대비, 1년 안에 2배 비율
    ③ 그 위에: 이익 세기(+50%↑ · 가속 · 2분기 연속) · 업종 13주 수익률 10위 안 · 준비 기간(앞 52주 최저가 주 → 정배열 주) · 코스피 120일선 · 시총 ④ 미래를 안다면(그 뒤 4분기 영업이익 합 ÷ 1년 전 합)
    ⑤ 계좌: 같은 비중 10종목, 주봉 종가가 26주선을 깨면 다음 날 시가 매도, 비용 한쪽 0.115%, 주마다 평가, 같은 주 후보 순서 무작위 15번의 가운데값."""
    import random
    import statistics as stt
    import sector_etf
    from sector_map import custom_map
    t0 = time.time()
    data, shares, names = _load(years, None, True)
    cmap = custom_map()
    bench = sector_etf.daily("KOSPI", "코스피", 250 * 30)["rows"]
    bcl = {r["date"]: r["close"] for r in bench}; bds = [r["date"] for r in bench]; bix = {d: i for i, d in enumerate(bds)}; bcs = [r["close"] for r in bench]
    k120 = lambda d: d in bix and bcs[bix[d]] > sum(bcs[bix[d] - 119:bix[d] + 1]) / 120  # noqa: E731
    # 분기 실적 줄 세우기: 종목 → [(알 수 있게 된 날, 분기, 영업이익, 1년 전 영업이익)]
    FD = CACHE / "dart_fin"
    rep = {f.stem: json.loads(f.read_text()) for f in FD.glob("*_*.json")}
    DL = {"11013": lambda y: f"{y}0515", "11012": lambda y: f"{y}0814", "11014": lambda y: f"{y}1114", "11011": lambda y: f"{y + 1}0331"}
    QN = {"11013": 1, "11012": 2, "11014": 3, "11011": 4}
    tl = defaultdict(list)
    for key, m in rep.items():
        y, rc = key.split("_"); y = int(y)
        for code, r in (m or {}).items():
            if not r or r.get("o") is None or r.get("po") is None:
                continue
            if rc == "11011":
                q3 = (rep.get(f"{y}_11014") or {}).get(code) or {}
                if q3.get("oa") is None or q3.get("poa") is None:
                    continue
                o_, po_ = r["o"] - q3["oa"], r["po"] - q3["poa"]
            else:
                o_, po_ = r["o"], r["po"]
            dl = DL[rc](y); late = (datetime.strptime(dl, "%Y%m%d") + timedelta(days=10)).strftime("%Y%m%d")
            known = r["filed"] if r.get("filed") and r["filed"] <= late else dl
            tl[code].append((known, y * 10 + QN[rc], o_, po_))
    for c in tl:
        tl[c].sort(key=lambda x: (x[1], x[0]))
    def cls(o_, po_):
        return "흑자 전환" if po_ <= 0 < o_ else "적자" if o_ <= 0 else "+20%↑" if o_ >= po_ * 1.2 else "+20% 미만"
    def fin_at(code, day):
        """그날 알 수 있던 가장 최근 분기: (분류, 이익 ○?, +50%↑·흑전?, 가속?, 2분기 연속?, 미래 분류). 자료 없으면 None."""
        q = tl.get(code)
        if not q:
            return None
        k = max((i for i, x in enumerate(q) if x[0] <= day), default=None)
        if k is None or (datetime.strptime(day, "%Y%m%d") - datetime.strptime(q[k][0], "%Y%m%d")).days > 200:
            return None
        if earn == "ttm":      # 최근 4분기 합 ÷ 그 1년 전 4분기 합 (2026-12-27 사용자 요청 — 책은 연간 이익을 봄). 분기가 이어져 있어야 함
            def ttm(e):
                if e < 3 or any(q[i][1] - q[i - 1][1] not in (1, 7) for i in range(e - 2, e + 1)):
                    return None
                return sum(x[2] for x in q[e - 3:e + 1]), sum(x[3] for x in q[e - 3:e + 1])
            t_ = ttm(k)
            if not t_:
                return None
            o_, po_ = t_; c_ = cls(o_, po_); ok = c_ in ("+20%↑", "흑자 전환")
            strong = c_ == "흑자 전환" or (po_ > 0 and o_ >= po_ * 1.5)
            pt = ttm(k - 1) if q[k][1] - q[k - 1][1] in (1, 7) else None
            pok = bool(pt) and cls(*pt) in ("+20%↑", "흑자 전환")
            accel = ok and (c_ == "흑자 전환" or (pt is not None and pt[1] > 0 and po_ > 0 and o_ / po_ > pt[0] / pt[1]))
        else:
            _, _, o_, po_ = q[k]; c_ = cls(o_, po_); ok = c_ in ("+20%↑", "흑자 전환")
            strong = c_ == "흑자 전환" or (po_ > 0 and o_ >= po_ * 1.5)
            prev = q[k - 1] if k and q[k - 1][1] in (q[k][1] - 1, q[k][1] - 7) else None
            pok = bool(prev) and cls(prev[2], prev[3]) in ("+20%↑", "흑자 전환")
            accel = ok and (c_ == "흑자 전환" or (prev is not None and prev[3] > 0 and po_ > 0 and o_ / po_ > prev[2] / prev[3]))
        fut = None
        nx = q[k + 1:k + 5]
        if len(nx) == 4:
            a_, b_ = sum(x[2] for x in nx), sum(x[3] for x in nx)
            fut = "흑자 전환" if b_ <= 0 < a_ else "적자" if a_ <= 0 else "+50%↑" if a_ >= b_ * 1.5 else "0~+50%" if a_ >= b_ else "감소"
        return c_, ok, strong, accel, ok and pok, fut
    # 주봉
    W = {}
    for s_, rows in data:
        if len(rows) < 400 or not shares.get(s_["code"]):
            continue
        wk, cur = [], None
        for i, r in enumerate(rows):
            d = datetime.strptime(r["date"], "%Y%m%d").isocalendar()[:2]
            if d != cur:
                wk.append([d, i, i, r["low"] or r["close"]]); cur = d
            else:
                wk[-1][2] = i; wk[-1][3] = min(wk[-1][3], r["low"] or r["close"])
        cl = [rows[w[2]]["close"] for w in wk]
        pre = [0.0]
        for v in cl:
            pre.append(pre[-1] + v)
        ma = lambda j, n: (pre[j + 1] - pre[j + 1 - n]) / n  # noqa: E731
        al = [j >= 51 and ma(j, 4) > ma(j, 13) > ma(j, 26) > ma(j, 52) for j in range(len(wk))]
        code = s_["code"]
        fa = [fin_at(code, rows[w[2]]["date"]) if j >= 51 else None for j, w in enumerate(wk)]
        W[code] = {"wk": wk, "cl": cl, "al": al, "fa": fa, "ma26": [ma(j, 26) if j >= 25 else None for j in range(len(wk))], "rows": rows, "sh": shares[code], "name": s_["name"],
                   "wix": {w[0]: j for j, w in enumerate(wk)}, "sec": None if s_.get("delisted") else (cmap.get(code) or s_.get("industry") or None)}
    secw = defaultdict(lambda: defaultdict(list))
    for c, a in W.items():
        if not a["sec"]:
            continue
        for j in range(13, len(a["wk"])):
            if a["sh"] * a["cl"][j] / 1e8 >= 2000:
                secw[a["wk"][j][0]][a["sec"]].append(a["cl"][j] / a["cl"][j - 13] - 1)
    secrank = {}
    for wkey, m in secw.items():
        med = {g: stt.median(v) for g, v in m.items() if len(v) >= 3}
        secrank[wkey] = {g: k + 1 for k, g in enumerate(sorted(med, key=lambda g: -med[g]))}
    del secw
    print(f"[정배열] 준비 {round(time.time() - t0)}초 · 종목 {len(W)} · 실적 있는 종목 {len(tl)} · 보고서 파일 {len(rep)}", flush=True)

    def outcome(a, j):
        rows = a["rows"]; i = a["wk"][j][2]; e = i + 1
        if e >= len(rows):
            return None
        P = rows[e]["open"] or rows[e]["close"]; d0 = rows[e]["date"]
        o = {"date": d0, "P": P, "j": j}
        gone = rows[-1]["date"] < bds[-6]
        for nm, h in (("r3", 65), ("r6", 130), ("r12", 250)):
            x = e + h
            if x < len(rows) or gone:
                x = min(x, len(rows) - 1); d1 = rows[x]["date"]
                o[nm] = rows[x]["close"] / P - 1
                if d0 in bcl and d1 in bcl:
                    o[nm + "x"] = o[nm] - (bcl[d1] / bcl[d0] - 1)
        if "r12" in o:
            sg = rows[e:min(e + 251, len(rows))]
            o["dbl"] = max(r["close"] for r in sg) >= 2 * P; o["dd20"] = min(r["close"] for r in sg) <= 0.8 * P
        jj = j + 1
        while jj < len(a["wk"]) and not (a["cl"][jj] < a["ma26"][jj]):
            jj += 1
        if jj < len(a["wk"]):
            x = a["wk"][jj][2] + 1
            o["xp"] = (rows[x]["open"] or rows[x]["close"]) if x < len(rows) else rows[-1]["close"]; o["xj"] = min(jj + 1, len(a["wk"]) - 1)
            o["tr"] = o["xp"] / P - 1 - 0.0023; o["tr_w"] = jj - j
        return o

    cells = defaultdict(list); ev = []
    for c, a in W.items():
        wk, al, cl, fa = a["wk"], a["al"], a["cl"], a["fa"]
        both = [al[j] and bool(fa[j]) and fa[j][1] for j in range(len(wk))]
        for j in range(65, len(wk)):
            cap = a["sh"] * cl[j] / 1e8
            if cap < 2000:
                continue
            f = fa[j]
            fresh_al = al[j] and not any(al[j - 13:j])
            fresh_both = both[j] and not any(both[j - 13:j])
            samp = j % 4 == 0
            if not (fresh_al or fresh_both or samp):
                continue
            o = outcome(a, j)
            if not o:
                continue
            if samp:
                cells["자료 없음" if not f else f"이익 {'○' if f[1] else '✕'} · 정배열 {'○' if al[j] else '✕'}"].append(o)
            if fresh_al or fresh_both:
                lows = [w[3] for w in wk[j - 51:j + 1]]
                since = next((n for n in range(1, 53) if j - n < 0 or not al[j - n]), 52)      # 정배열이 이어진 주 수(이익이 뒤에 확인된 경우)
                ev.append({**o, "code": c, "name": a["name"], "wkey": wk[j][0], "prep": 51 - lows.index(min(lows)), "rise": cl[j] / min(lows) - 1, "cap": cap, "sec_rank": (secrank.get(wk[j][0]) or {}).get(a["sec"]),
                           "k120": k120(o["date"]), "f": f, "fresh_al": fresh_al, "fresh_both": fresh_both, "al_weeks": since})
    main = [e for e in ev if e["fresh_both"]]
    dts = sorted(e["date"] for e in main); split = dts[len(dts) // 2]
    # 사건 전부를 캐시에 남김(커밋 안 함) — "그때 그 종목이 목록에 떴나"를 찾아볼 때 씀
    (CACHE / f"long_align_events{'_ttm' if earn == 'ttm' else ''}_{years:g}y.json").write_text(json.dumps(
        [{k: (round(e[k], 4) if isinstance(e.get(k), float) else e.get(k)) for k in ("date", "code", "name", "P", "r3", "r6", "r12", "tr", "tr_w", "prep", "rise", "cap", "sec_rank", "k120")}
         for e in sorted(main, key=lambda e: e["date"])], ensure_ascii=False), encoding="utf-8")

    def st(xs):
        o = {"n": len(xs)}
        for k in ("r3", "r6", "r12"):
            v = [x[k] for x in xs if k in x]; vx = [x[k + "x"] for x in xs if k + "x" in x]
            if v:
                o[k] = {"n": len(v), "median": round(stt.median(v) * 100, 1), "mean": round(stt.mean(v) * 100, 1), "up_pct": round(sum(1 for z in v if z > 0) / len(v) * 100), "vs_kospi_median": round(stt.median(vx) * 100, 1) if vx else None, "vs_kospi_mean": round(stt.mean(vx) * 100, 1) if vx else None}
        d = [x["dbl"] for x in xs if "dbl" in x]
        if d:
            o["doubled_1y_pct"] = round(sum(d) / len(d) * 100, 1); o["down20_1y_pct"] = round(sum(1 for x in xs if x.get("dd20")) / len(d) * 100, 1)
        t = [x["tr"] for x in xs if "tr" in x]
        if t:
            o["trade"] = {"n": len(t), "avg": round(stt.mean(t) * 100, 1), "median": round(stt.median(t) * 100, 1), "win_pct": round(sum(1 for z in t if z > 0) / len(t) * 100), "hold_weeks_median": stt.median([x["tr_w"] for x in xs if "tr" in x])}
        return o
    out = {}
    def add(group, nm, xs):
        o = {**st(xs), "old": st([x for x in xs if x["date"] < split]), "recent": st([x for x in xs if x["date"] >= split])}
        out.setdefault(group, {})[nm] = o
        g = lambda h, k, f: ((o.get(h) or {}).get(k) or {}).get(f) if h else (o.get(k) or {}).get(f)  # noqa: E731
        print(f"[정배열] {group} | {nm} · n {o['n']} · 1년 코스피 대비 가운데 {g(None, 'r12', 'vs_kospi_median')}%p (옛 {g('old', 'r12', 'vs_kospi_median')} · 최근 {g('recent', 'r12', 'vs_kospi_median')}) 평균 {g(None, 'r12', 'vs_kospi_mean')}%p (옛 {g('old', 'r12', 'vs_kospi_mean')} · 최근 {g('recent', 'r12', 'vs_kospi_mean')}) · 2배 {o.get('doubled_1y_pct')}% · −20% {o.get('down20_1y_pct')}% · 매매 평균 {(o.get('trade') or {}).get('avg')}% 승 {(o.get('trade') or {}).get('win_pct')}%", flush=True)
    for k in ("이익 ○ · 정배열 ○", "이익 ○ · 정배열 ✕", "이익 ✕ · 정배열 ○", "이익 ✕ · 정배열 ✕", "자료 없음"):
        add("① 네 칸(모든 종목·주)", k, cells[k])
    fa_ = [e for e in ev if e["fresh_al"]]
    add("② 사건", "이익 ○ + 정배열이 처음 함께 갖춰진 주 (책의 전략)", main)
    add("② 사건", "└ 정배열이 새로 된 주에 이익이 이미 ○", [e for e in main if e["fresh_al"]])
    add("② 사건", "└ 정배열이 먼저, 이익 확인이 뒤에(정배열 12주 안)", [e for e in main if not e["fresh_al"] and e["al_weeks"] <= 12])
    add("② 사건", "└ 정배열이 먼저, 이익 확인이 뒤에(정배열 13주↑)", [e for e in main if not e["fresh_al"] and e["al_weeks"] > 12])
    add("② 사건", "견줄 것: 정배열이 새로 됐는데 이익 ✕", [e for e in fa_ if e["f"] and not e["f"][1]])
    add("② 사건", "견줄 것: 정배열이 새로 됨(이익 안 봄)", fa_)
    add("③ 이익 세기", "+50%↑·흑자 전환", [e for e in main if e["f"][2]]); add("③ 이익 세기", "가속(성장률이 앞 분기보다 높음)", [e for e in main if e["f"][3]])
    add("③ 이익 세기", "2분기 연속 이익 ○", [e for e in main if e["f"][4]]); add("③ 이익 세기", "흑자 전환만", [e for e in main if e["f"][0] == "흑자 전환"])
    add("③ 업종", "13주 수익률 10위 안", [e for e in main if e["sec_rank"] and e["sec_rank"] <= 10]); add("③ 업종", "11위 밖", [e for e in main if e["sec_rank"] and e["sec_rank"] > 10])
    for lo, hi, nm in ((0, 15, "15주 미만"), (15, 25, "15~25주"), (25, 45, "25~45주(책이 말한 자리)"), (45, 99, "45주↑")):
        add("③ 준비 기간", nm, [e for e in main if lo <= e["prep"] < hi])
    for lo, hi, nm in ((0, 0.4, "저점에서 +40% 미만"), (0.4, 0.8, "+40~80%"), (0.8, 99, "+80%↑")):
        add("③ 저점 대비 오른 폭", nm, [e for e in main if lo <= e["rise"] < hi])
    add("③ 시장", "코스피 120일선 위", [e for e in main if e["k120"]]); add("③ 시장", "코스피 120일선 아래", [e for e in main if not e["k120"]])
    add("③ 시총", "1조↑", [e for e in main if e["cap"] >= 10000]); add("③ 시총", "2천억~1조", [e for e in main if e["cap"] < 10000])
    add("③ 겹치기", "업종 10위 안 + 코스피 120일선 위", [e for e in main if e["sec_rank"] and e["sec_rank"] <= 10 and e["k120"]])
    add("③ 겹치기", "업종 10위 안 + 준비 25~45주", [e for e in main if e["sec_rank"] and e["sec_rank"] <= 10 and 25 <= e["prep"] < 45])
    add("③ 겹치기", "가속 + 업종 10위 안 + 코스피 120일선 위", [e for e in main if e["f"][3] and e["sec_rank"] and e["sec_rank"] <= 10 and e["k120"]])
    for v in ("+50%↑", "흑자 전환", "0~+50%", "감소", "적자"):
        add("④ 미래를 안다면(정배열이 새로 된 주, 그 뒤 4분기 영업이익)", v, [e for e in fa_ if e["f"] and e["f"][5] == v])
    # ⑤ 계좌
    wkeys = sorted({w[0] for a in W.values() for w in a["wk"]}); wpos = {k: n for n, k in enumerate(wkeys)}
    wend = {}
    for d in bds:
        wend[datetime.strptime(d, "%Y%m%d").isocalendar()[:2]] = d
    kw = [bcl.get(wend.get(k)) for k in wkeys]
    def acct(xs, N=10, seed=0):
        rnd = random.Random(seed)
        by = defaultdict(list)
        for e in xs:
            if "xp" in e or True:
                by[wpos[e["wkey"]] + 1].append(e)
        cash, pos, eq, equity, n_tr = 1.0, {}, [], 1.0, 0
        for n, k in enumerate(wkeys):
            for c in list(pos):
                p_ = pos[c]; a = W[c]
                if p_["xw"] is not None and a["wk"][p_["xw"]][0] <= k:
                    cash += p_["sh"] * p_["xp"] * (1 - 0.00115); del pos[c]
            cand = by.get(n, [])
            rnd.shuffle(cand)
            for e in cand:
                if len(pos) >= N or e["code"] in pos:
                    continue
                amt = min(equity / N, cash)
                if amt <= 0:
                    break
                pos[e["code"]] = {"sh": amt / (e["P"] * 1.00115), "xw": e.get("xj"), "xp": e.get("xp")}; cash -= amt; n_tr += 1
            v = cash
            for c, p_ in pos.items():
                a = W[c]; j = a["wix"].get(k)
                if j is None:
                    j = max((jj for kk, jj in a["wix"].items() if kk <= k), default=0)
                v += p_["sh"] * a["cl"][j]
            equity = v; eq.append(v)
        return eq, n_tr
    first = wpos[min(e["wkey"] for e in main)]; mid = wpos[min((e["wkey"] for e in main if e["date"] >= split))]
    def summ(eq):
        def sg(a_, b_):
            yrs = max(0.3, (b_ - a_) / 52); base_ = eq[a_ - 1] if a_ else 1.0
            peak, mdd = base_, 0.0
            for v in eq[a_:b_]:
                peak = max(peak, v); mdd = min(mdd, v / peak - 1)
            return round(((eq[b_ - 1] / base_) ** (1 / yrs) - 1) * 100, 1), round(mdd * 100, 1)
        return {"cagr": sg(first, len(eq))[0], "mdd": sg(first, len(eq))[1], "old": sg(first, mid)[0], "recent": sg(mid, len(eq))[0]}
    kk = [v for v in kw]
    for n in range(len(kk)):
        if kk[n] is None:
            kk[n] = kk[n - 1] if n else next(v for v in kk if v)
    keq = [v / kk[first] for v in kk]
    acc = {"kospi": summ(keq)}
    def addacct(nm, xs, N=10):
        rs = [acct(xs, N, sd) for sd in range(15)]
        sm = [summ(r[0]) for r in rs]
        md = lambda key: sorted(x[key] for x in sm)[7]  # noqa: E731
        acc[nm] = {"n_events": len(xs), "trades_median": sorted(r[1] for r in rs)[7], "cagr": md("cagr"), "old": md("old"), "recent": md("recent"), "mdd": md("mdd"), "cagr_min": min(x["cagr"] for x in sm), "cagr_max": max(x["cagr"] for x in sm)}
        print(f"[계좌] {nm} · 사건 {len(xs)} · 연 {acc[nm]['cagr']}% (옛 {acc[nm]['old']} · 최근 {acc[nm]['recent']}) 낙폭 {acc[nm]['mdd']}% [{acc[nm]['cagr_min']}~{acc[nm]['cagr_max']}]", flush=True)
    print(f"[계좌] 코스피 {acc['kospi']}", flush=True)
    addacct("책의 전략(이익 ○ + 정배열 처음 함께) · 10종목", main)
    addacct("+ 코스피 120일선 위에서만", [e for e in main if e["k120"]])
    addacct("+ 업종 10위 안", [e for e in main if e["sec_rank"] and e["sec_rank"] <= 10])
    addacct("+ 업종 10위 안 + 코스피 120일선 위", [e for e in main if e["sec_rank"] and e["sec_rank"] <= 10 and e["k120"]])
    addacct("+ 가속", [e for e in main if e["f"][3]])
    addacct("견줄 것: 정배열이 새로 됨(이익 안 봄)", fa_)
    addacct("견줄 것: 정배열이 새로 됐는데 이익 ✕", [e for e in fa_ if e["f"] and not e["f"][1]])
    addacct("책의 전략 · 5종목", main, 5); addacct("책의 전략 · 20종목", main, 20)
    win = [e for e in main if e.get("dbl")]; lose = [e for e in main if "dbl" in e and not e["dbl"]]
    rev = {"doubled": {"n": len(win), "prep_mean": round(stt.mean(e["prep"] for e in win), 1), "prep_median": stt.median(e["prep"] for e in win)},
           "not_doubled": {"n": len(lose), "prep_mean": round(stt.mean(e["prep"] for e in lose), 1), "prep_median": stt.median(e["prep"] for e in lose)}} if win and lose else {}
    print("[정배열] 2배가 된 것 / 안 된 것의 준비 기간", rev, flush=True)
    recent = sorted(({"date": e["date"], "stock": e["name"], "fin": e["f"][0], "prep_weeks": e["prep"], "sec_rank": e["sec_rank"], "kospi_above_120": e["k120"]} for e in main if e["date"] >= bds[-45]), key=lambda x: x["date"])
    res = {"years": years, "earn": "최근 4분기 합 ÷ 1년 전 4분기 합" if earn == "ttm" else "최근 한 분기 ÷ 1년 전 같은 분기", "period": [dts[0], dts[-1]], "split": split, "groups": out, "account": acc, "reverse": rev, "recent_events": recent,
           "note": "비교 자료 — 매매 규칙 그대로. 주봉 52주선이 필요해 첫 1년은 사건이 없음. 1년 수익률은 250거래일이 지난 사건만. 실적은 DART 발표값(추정치 아님), 시총 2천억↑였던 해의 종목만 받음. 업종 분류는 지금 것을 과거에도 씀 · 과거 시총은 어림값 · '미래를 안다면'은 그때 알 수 없던 값 · 계좌는 주마다 평가(주중 낙폭은 더 큼).",
           "elapsed_sec": round(time.time() - t0)}
    (DATA / "backtest" / f"long_align{'_ttm' if earn == 'ttm' else ''}{_sfx(years)}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"period": res["period"], "split": split, "recent_events": recent[-15:], "elapsed_sec": res["elapsed_sec"]}, ensure_ascii=False))
    return res


def run_focus(years=10):
    """전황식 '종목 압축' 시험 (2026-12-22 사용자 요청, 비교 자료 — 매매 규칙은 2027-01-31까지 고정, 이 결과로 바꾸지 않는다).
    사용자 설명: 대장 테마 2~3개 × 테마마다 3~4종목 = 관심 종목 10개 이내, 그 가운데 거래대금 상위 5~10위 안에 든 것만 매매. 숫자는 Claude가 정한 가정:
    관심 종목 = 5거래일마다 다시 고름. 시총 3조↑(또는 1조↑) · 20일 수익률이 코스피보다 높음 · 종가 > 60일선 > 120일선인 종목을 20일 평균 거래대금 큰 순 30개로 추린 뒤,
      업종(sector_map → 네이버 업종)별 거래대금 합이 큰 업종 3개에서 업종마다 거래대금 큰 순 4종목씩, 모두 10종목까지.
    매매 대상 = 관심 종목 가운데 그날 전 종목 거래대금(종가 × 거래량) 5위/10위 안.
    (가) 타점 있음: 그 종목이 그날 정식 돌파 신호를 냈을 때만(지금 매도 규칙의 R). (나) 타점 없음: 매매 대상인 동안 같은 비중으로 들고 감(그날 종가 → 다음 날 종가, 비용 한쪽 0.115%).
    베타 가르기 = 날마다 수익률을 코스피 수익률에 견줘(회귀) 민감도(베타)와 나머지(알파, 연율)로 나눔. 지수 구간(전황 1·2·3번)과 ADR 단계(_adr_stage)별 하루 평균 수익도 함께."""
    import heapq
    import statistics as stt
    import sector_etf
    from sector_map import custom_map
    t0 = time.time()
    data, shares, names = _load(years, None, True)
    rows_of = {s["code"]: rows for s, rows in data}
    name_of = {s["code"]: s["name"] for s, _ in data}
    dead = {s["code"] for s, _ in data if s.get("delisted")}
    cmap = custom_map()
    ind_of = {s["code"]: (cmap.get(s["code"]) or "네이버:" + s["industry"]) for s, _ in data if s["code"] not in dead}
    idx = {c: {r["date"]: i for i, r in enumerate(rows)} for c, rows in rows_of.items()}
    pc, pt = {}, {}      # 종가·거래대금 누적합(이동평균용)
    for c, rows in rows_of.items():
        a, b, sa, sb = [0.0], [0.0], 0.0, 0.0
        for r in rows:
            sa += r["close"]; sb += r["close"] * r["volume"]; a.append(sa); b.append(sb)
        pc[c], pt[c] = a, b
    bench = sector_etf.daily("KOSPI", "코스피", 250 * 30)["rows"]
    bd = [r["date"] for r in bench]; bc = [r["close"] for r in bench]; bix = {d: i for i, d in enumerate(bd)}
    cand = json.loads((CACHE / f"long_cand_port{_sfx(years)}.json").read_text())["cand"]
    brk = sorted([{**t, "took": bool(t["be"]), "days": 0} for t in cand if t["kind"] == "돌파" and t["exit"]], key=lambda t: t["date"])
    days = [d for d in bd if d >= brk[0]["date"]]
    split = days[len(days) // 2]
    bma = lambda i, n: sum(bc[i - n + 1:i + 1]) / n  # noqa: E731
    zone, above120 = {}, {}
    for d in days:
        i = bix[d]
        zone[d] = "3번(20일선 아래)" if bc[i] < bma(i, 20) else "2번(20일선 위·5일선 아래)" if bc[i] < bma(i, 5) else "1번(20일선·5일선 위)"
        above120[d] = bc[i] > bma(i, 120)
    adr = _adr_series(data, bd)
    stage = _adr_stage(adr, [d for d in bd if d in adr])
    # 날마다 전 종목 거래대금 순위(상위 10)
    by_day = defaultdict(list)
    for c, rows in rows_of.items():
        for r in rows:
            if r["date"] >= days[0] and r["volume"]:
                by_day[r["date"]].append((r["close"] * r["volume"], c))
    top = {d: [c for _, c in heapq.nlargest(10, by_day[d])] for d in days}

    def watch(d, min_cap):
        i0 = bix[d]; k20 = bc[i0] / bc[i0 - 20] - 1
        pool = []
        for c, ix in idx.items():
            i = ix.get(d)
            if c in dead or i is None or i < 120 or not shares.get(c):
                continue
            rows = rows_of[c]; cl = rows[i]["close"]
            if shares[c] * cl / 1e8 < min_cap or cl / rows[i - 20]["close"] - 1 <= k20:
                continue
            m60 = (pc[c][i + 1] - pc[c][i - 59]) / 60; m120 = (pc[c][i + 1] - pc[c][i - 119]) / 120
            if not cl > m60 > m120:
                continue
            pool.append(((pt[c][i + 1] - pt[c][i - 19]) / 20, c))
        pool = heapq.nlargest(30, pool)
        sec = defaultdict(list)
        for tv, c in pool:
            sec[ind_of[c]].append((tv, c))
        best = sorted(sec, key=lambda g: -sum(tv for tv, _ in sec[g]))[:3]
        out = [c for g in best for _, c in sec[g][:4]][:10]
        return out, best

    wl = {}
    for min_cap in (30000, 10000, 2000):
        cur, m = ([], []), {}
        for k, d in enumerate(days):
            if k % 5 == 0:
                cur = watch(d, min_cap)
            m[d] = cur
        wl[min_cap] = m

    def curve(pick, ok=None):
        """pick(d) = 그날 종가에 들고 갈 종목 목록. 같은 비중 · 날마다 맞춤 · 비용 = 바뀐 비중 × 0.115%."""
        eq, peak, mdd, w, out = 1.0, 1.0, 0.0, {}, []
        for k, d in enumerate(days[:-1]):
            hold = pick(d) if (ok is None or ok(d)) else []
            nw = {c: 1 / len(hold) for c in hold}
            cost = sum(abs(nw.get(c, 0) - w.get(c, 0)) for c in set(nw) | set(w)) * 0.00115
            nd, ret = days[k + 1], 0.0
            for c in hold:
                i, j = idx[c].get(d), idx[c].get(nd)
                if i is not None and j is not None:
                    ret += (rows_of[c][j]["close"] / rows_of[c][i]["close"] - 1) / len(hold)
            r_ = ret - cost
            eq *= 1 + r_; peak = max(peak, eq); mdd = min(mdd, eq / peak - 1); w = nw
            out.append((nd, r_, bc[bix[nd]] / bc[bix[d]] - 1, len(hold), cost, d))
        return out, mdd

    def cagr(rs):
        e = 1.0
        for x in rs:
            e *= 1 + x
        return round((e ** (250 / max(1, len(rs))) - 1) * 100, 1)

    def beta(xs):
        if len(xs) < 60:
            return None
        s_ = [x[1] for x in xs]; b_ = [x[2] for x in xs]
        ms, mb = stt.mean(s_), stt.mean(b_)
        vb = sum((y - mb) ** 2 for y in b_); cv = sum((x - ms) * (y - mb) for x, y in zip(s_, b_)); vs = sum((x - ms) ** 2 for x in s_)
        be = cv / vb if vb else 0
        return {"beta": round(be, 2), "alpha_pct_per_year": round((ms - be * mb) * 250 * 100, 1), "r2": round(cv * cv / (vb * vs), 2) if vb and vs else None}

    def summ(name, pick, ok=None):
        xs, mdd = curve(pick, ok)
        a, b = [x for x in xs if x[0] < split], [x for x in xs if x[0] >= split]
        yrs = {}
        for y in sorted({x[0][:4] for x in xs}):
            g = [x for x in xs if x[0][:4] == y]
            e1 = e2 = 1.0
            for x in g:
                e1 *= 1 + x[1]; e2 *= 1 + x[2]
            yrs[y] = [round((e1 - 1) * 100, 1), round((e2 - 1) * 100, 1)]
        inv = [x for x in xs if x[3]]
        byz = {}
        for nm, key in (("zone", zone), ("stage", stage)):
            byz[nm] = {}
            for z in sorted({key.get(x[5]) for x in xs if key.get(x[5])}):
                g = [x for x in xs if key.get(x[5]) == z]
                byz[nm][z] = {"days": len(g), "invested_days": sum(1 for x in g if x[3]), "strategy_pct_per_day": round(stt.mean(x[1] for x in g) * 100, 3),
                              "kospi_pct_per_day": round(stt.mean(x[2] for x in g) * 100, 3),
                              "old_new": [round(stt.mean(x[1] for x in h) * 100, 3) if h else None for h in ([x for x in g if x[0] < split], [x for x in g if x[0] >= split])]}
        o = {"name": name, "cagr_pct": cagr([x[1] for x in xs]), "max_dd_pct": round(mdd * 100, 1), "old_cagr": cagr([x[1] for x in a]), "recent_cagr": cagr([x[1] for x in b]),
             "invested_days_pct": round(len(inv) / len(xs) * 100, 1), "avg_holdings": round(stt.mean(x[3] for x in inv), 1) if inv else 0,
             "cost_pct_per_year": round(sum(x[4] for x in xs) / len(xs) * 250 * 100, 1), "beta_all": beta(xs), "beta_old": beta(a), "beta_recent": beta(b),
             "beta_invested_days": beta(inv), "by_year_strategy_vs_kospi": yrs, "by_zone": byz["zone"], "by_adr_stage": byz["stage"],
             "years_beating_kospi": sum(1 for v in yrs.values() if v[0] > v[1])}
        print(f"{name} · 연 {o['cagr_pct']}% · 낙폭 {o['max_dd_pct']}% · 옛 {o['old_cagr']} 최근 {o['recent_cagr']} · 베타 {(o['beta_all'] or {}).get('beta')} · {round(time.time() - t0)}초", flush=True)
        return o

    def big10(d):       # 견줄 대상: 관심 종목 없이 그날 거래대금 상위 10 가운데 시총 3조↑
        return [c for c in top[d] if c not in dead and shares.get(c) and idx[c].get(d) is not None and shares[c] * rows_of[c][idx[c][d]]["close"] / 1e8 >= 30000]

    P = lambda cap_, n: (lambda d: [c for c in wl[cap_][d][0] if n is None or c in top[d][:n]])  # noqa: E731
    kospi_xs = [(days[k + 1], bc[bix[days[k + 1]]] / bc[bix[d]] - 1) for k, d in enumerate(days[:-1])]
    hold = [summ("관심 10종목 ∩ 거래대금 10위 (시총 3조↑)", P(30000, 10)), summ("관심 10종목 ∩ 거래대금 5위 (시총 3조↑)", P(30000, 5)),
            summ("관심 10종목 모두 (시총 3조↑, 거래대금 순위 조건 없음)", P(30000, None)),
            summ("관심 10종목 ∩ 거래대금 10위 (시총 1조↑)", P(10000, 10)), summ("관심 10종목 모두 (시총 1조↑)", P(10000, None)),
            summ("견줄 대상: 거래대금 10위 안 시총 3조↑ 그냥 보유(압축 없음)", big10),
            summ("관심 ∩ 10위 + 코스피 20일선 위에서만", P(30000, 10), lambda d: not zone[d].startswith("3")),
            summ("관심 ∩ 10위 + 코스피 120일선 위에서만", P(30000, 10), lambda d: above120[d]),
            summ("관심 ∩ 10위 + ADR 2단계·3단계 초입에서만", P(30000, 10), lambda d: (stage.get(d) or "").startswith(("2", "3단계 초입")))]

    def st(ts):
        if not ts:
            return {"n": 0}
        o = {k: B.stats(ts).get(k) for k in ("n", "win_rate", "avg_r", "profit_factor")}
        a, b = [t for t in ts if t["date"] < split], [t for t in ts if t["date"] >= split]
        o["old"] = {"n": len(a), "avg_r": B.stats(a).get("avg_r") if a else None}; o["recent"] = {"n": len(b), "avg_r": B.stats(b).get("avg_r") if b else None}
        return o
    inwl = lambda t, cap_: t["date"] in wl[cap_] and t["code"] in wl[cap_][t["date"]][0]  # noqa: E731
    intop = lambda t, n: t["code"] in top.get(t["date"], [])[:n]  # noqa: E731
    sig = {"정식 돌파 신호 모두": st(brk), "시총 3조↑ 신호(압축 없음)": st([t for t in brk if (t["cap_eok"] or 0) >= 30000]),
           "그날 거래대금 10위 안(관심 종목 무관)": st([t for t in brk if intop(t, 10)]),
           "관심 10종목(시총 3조↑)에서 나온 신호": st([t for t in brk if inwl(t, 30000)]), "관심 10종목(3조↑) ∩ 거래대금 10위": st([t for t in brk if inwl(t, 30000) and intop(t, 10)]),
           "관심 10종목(시총 1조↑)에서 나온 신호": st([t for t in brk if inwl(t, 10000)]), "관심 10종목(1조↑) ∩ 거래대금 10위": st([t for t in brk if inwl(t, 10000) and intop(t, 10)])}
    sig_list = [{k: t.get(k) for k in ("date", "stock", "r", "how", "cap_eok", "sec_rank")} for t in brk if inwl(t, 30000)]
    # 묶음 시스템(전황식 종목 선정 + 깡토식 매매 = 지금 규칙)을 계좌 하나로 굴림: 종목당 위험 2% · 동시 위험 6% · 같은 날 신호 무작위 31번의 가운데값
    def acct(ts):
        ts = [{**t, "stop": 0.08} for t in ts]
        if len(ts) < 20:
            return None
        rr = sorted((_acct_by_stop(ts, seed=k) for k in range(31)), key=lambda x: x["cagr_pct"])
        return {"cagr_median": rr[15]["cagr_pct"], "cagr_min": rr[0]["cagr_pct"], "cagr_max": rr[-1]["cagr_pct"], "max_dd_median": sorted(x["max_dd_pct"] for x in rr)[15], "taken_median": sorted(x["taken"] for x in rr)[15]}
    k120 = lambda t: above120.get(t["date"], False)  # noqa: E731
    z3 = lambda t: zone.get(t["date"], "").startswith("3")  # noqa: E731
    combos = [("지금 규칙(정식 돌파 신호 모두)", lambda t: True), ("견줄 기준: 코스피 120일선 위에서만", k120), ("견줄 기준: 업종 순위 1~5위만", lambda t: (t.get("sec_rank") or 99) <= 5),
              ("포커스(시총 3조↑)", lambda t: inwl(t, 30000)), ("포커스(시총 1조↑)", lambda t: inwl(t, 10000)), ("포커스(시총 2천억↑)", lambda t: inwl(t, 2000)),
              ("포커스(3조↑) ∩ 거래대금 10위", lambda t: inwl(t, 30000) and intop(t, 10)), ("포커스(2천억↑) ∩ 거래대금 10위", lambda t: inwl(t, 2000) and intop(t, 10)),
              ("포커스(3조↑) + 120일선 위", lambda t: inwl(t, 30000) and k120(t)), ("포커스(1조↑) + 120일선 위", lambda t: inwl(t, 10000) and k120(t)), ("포커스(2천억↑) + 120일선 위", lambda t: inwl(t, 2000) and k120(t)),
              ("포커스(2천억↑) + 20일선 위(3번 구간 쉼)", lambda t: inwl(t, 2000) and not z3(t)),
              ("포커스 업종의 신호 모두(종목은 안 가림, 2천억↑ 기준 업종)", lambda t: t["date"] in wl[2000] and t.get("ia_group") in wl[2000][t["date"]][1]),
              ("포커스 업종의 신호 + 120일선 위", lambda t: t["date"] in wl[2000] and t.get("ia_group") in wl[2000][t["date"]][1] and k120(t))]
    system = []
    for nm, f in combos:
        keep, drop = [t for t in brk if f(t)], [t for t in brk if not f(t)]
        a_, b_ = [t for t in keep if t["date"] < split], [t for t in keep if t["date"] >= split]
        o = {"name": nm, **st(keep), "account": acct(keep), "account_old": acct(a_), "account_recent": acct(b_), "dropped": {k: v for k, v in st(drop).items() if k in ("n", "avg_r", "old", "recent")}}
        system.append(o)
        print(f"[묶음] {nm} · n {o['n']} · R {o.get('avg_r')} · 옛 {o['old']['avg_r'] if o['n'] else None} 최근 {o['recent']['avg_r'] if o['n'] else None} · 계좌 {(o['account'] or {}).get('cagr_median')}% (옛 {(o['account_old'] or {}).get('cagr_median')} · 최근 {(o['account_recent'] or {}).get('cagr_median')}) 낙폭 {(o['account'] or {}).get('max_dd_median')} · 빠지는 신호 R {o['dropped'].get('avg_r')}", flush=True)
    last = days[-1]
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "define": run_focus.__doc__.strip(), "period": [days[0], days[-1]], "split": split,
           "kospi": {"cagr_pct": cagr([x[1] for x in kospi_xs]), "old_cagr": cagr([x[1] for x in kospi_xs if x[0] < split]), "recent_cagr": cagr([x[1] for x in kospi_xs if x[0] >= split])},
           "hold": hold, "signals": sig, "system": system, "signals_in_watch_3jo": sig_list,
           "watch_now": {"date": last, "groups": wl[30000][last][1], "stocks": [name_of[c] for c in wl[30000][last][0]], "in_top10_today": [name_of[c] for c in wl[30000][last][0] if c in top[last]]},
           "watch_samples": {d: {"groups": wl[30000][d][1], "stocks": [name_of[c] for c in wl[30000][d][0]]} for d in days[::125]},
           "limits": ["관심 종목 고르는 법(업종 3 × 4종목 · 3조 · 정배열 · 20일 상대강도 · 5일마다)은 Claude가 숫자로 옮긴 가정 — 전황은 뉴스·재료·시나리오로 직접 고름", "거래대금 = 종가 × 거래량 어림 · 업종 분류와 주식 수는 지금 기준(과거 시총은 어림) · 상장폐지 종목은 업종이 없어 관심 종목에서 빠짐",
                      "(나)는 일봉 종가 → 다음 날 종가로 들고 간 것 — 전황의 분봉 타점·종가 매수 뒤 아침 매도·불타기·예수금 1.5~2.5배는 넣지 않음", "빚을 쓰면 수익과 낙폭이 함께 커짐(예: 2배면 낙폭도 약 2배, 이자 별도)",
                      "(가)는 건수가 적어 평균 R이 크게 흔들림", "여러 조합을 견줬으므로 가장 좋은 숫자는 실제보다 좋게 보임 — 옛·최근 두 기간을 함께 볼 것"],
           "seconds": round(time.time() - t0)}
    (DATA / "backtest" / f"long_focus{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"period": out["period"], "split": split, "kospi": out["kospi"], "signals": sig, "watch_now": out["watch_now"], "seconds": out["seconds"]}


def run_anatomy(years=10):
    """실패한 돌파 해부 (2026-12-09 사용자 요청, 비교 자료 — 매매 규칙을 바꾸지 않는다).
    10년 정식 돌파 신호를 신호일에 알 수 있는 특징별로 5등분해, 지금 매도 규칙 성적(R) · 3일 안 손절 비율 · 3R 도달 비율이 어떻게 다른지 본다.
    특징: 그날 상승폭 · 시가 갭 · 종가 위치(하루 범위 안) · 윗꼬리 · 몸통÷ATR · 거래량 배수 · 거래대금 · 20일선/60일선과의 거리 · 직전 20일/60일 상승 · 60일 고가 대비 · 52주 고가 대비 ·
    ATR(20일 평균 변동폭) · RS · 시총 · 업종 순위 · 전날 ADR · 코스피 20일선 대비. 앞·뒤 절반에서 방향이 같은지 함께 본다."""
    import statistics as stt
    t0 = time.time()
    R = B.rules()
    cand = json.loads((CACHE / f"long_cand_port{_sfx(years)}.json").read_text())["cand"]
    sig = sorted([t for t in cand if t["kind"] == "돌파" and t["exit"]], key=lambda t: t["date"])
    data, _, _ = _load(years, None, True)
    import sector_etf
    bench = sector_etf.daily("KOSPI", "코스피", int(250 * (years + 1.3)))["rows"]
    bd = [r["date"] for r in bench]; bc = [r["close"] for r in bench]; bix = {d: i for i, d in enumerate(bd)}
    adr = _adr_series(data, bd)
    rows_of = {s_["code"]: rows for s_, rows in data}
    ev = []
    for t in sig:
        rows = rows_of.get(t["code"]) or fetch(t["code"], years)
        i = next((k for k, r in enumerate(rows) if r["date"] == t["date"]), None)
        if i is None or i < 250:
            continue
        r, p = rows[i], rows[i - 1]
        c = [x["close"] for x in rows[i - 250:i + 1]]
        hi = [x["high"] for x in rows[i - 250:i]]
        tr = [max(rows[k]["high"] - rows[k]["low"], abs(rows[k]["high"] - rows[k - 1]["close"]), abs(rows[k]["low"] - rows[k - 1]["close"])) for k in range(i - 19, i + 1)]
        atr = sum(tr) / 20
        rng = r["high"] - r["low"]
        sim = B.simulate(rows, i, R)
        b = bix.get(t["date"])
        ev.append({"date": t["date"], "r": t["r"], "early": sim["how"] == "손절" and sim["days"] <= 3, "took": bool(t["be"]), "big": t["r"] >= 3,
                   "f": {"그날 상승폭(%)": (r["close"] / p["close"] - 1) * 100, "시가 갭(%)": (r["open"] / p["close"] - 1) * 100,
                         "종가 위치(0=저가, 1=고가)": (r["close"] - r["low"]) / rng if rng else 1.0, "윗꼬리(하루 범위 대비)": (r["high"] - r["close"]) / rng if rng else 0.0,
                         "몸통 ÷ ATR": (r["close"] - r["open"]) / atr if atr else 0, "거래량 배수(50일 평균 대비)": t["vol_ratio"], "거래대금(억)": r["close"] * r["volume"] / 1e8,
                         "20일선과의 거리(%)": (r["close"] / (sum(c[-20:]) / 20) - 1) * 100, "60일선과의 거리(%)": (r["close"] / (sum(c[-60:]) / 60) - 1) * 100,
                         "직전 20일 상승(%, 전날까지)": (p["close"] / rows[i - 21]["close"] - 1) * 100, "직전 60일 상승(%, 전날까지)": (p["close"] / rows[i - 61]["close"] - 1) * 100,
                         "60일 고가 대비 종가(%)": (r["close"] / max(hi[-60:]) - 1) * 100, "52주 고가 대비 종가(%)": (r["close"] / max(hi) - 1) * 100,
                         "ATR(주가 대비 %)": atr / r["close"] * 100, "RS": t["rs"], "시총(억)": t["cap_eok"], "업종 순위": t["sec_rank"],
                         "전날 ADR": adr.get(bd[b - 1]) if b else None, "코스피의 20일선 대비(%)": (bc[b] / (sum(bc[b - 19:b + 1]) / 20) - 1) * 100 if b and b >= 19 else None}})
    split = ev[len(ev) // 2]["date"]
    avg = lambda xs: round(stt.mean(xs), 2) if xs else None  # noqa: E731
    base = {"n": len(ev), "avg_r": avg([e["r"] for e in ev]), "early_stop_pct": round(sum(e["early"] for e in ev) / len(ev) * 100, 1), "took_pct": round(sum(e["took"] for e in ev) / len(ev) * 100, 1),
            "big_win_pct": round(sum(e["big"] for e in ev) / len(ev) * 100, 1)}
    feats = {}
    for name in ev[0]["f"]:
        xs = sorted([e for e in ev if e["f"][name] is not None], key=lambda e: e["f"][name])
        if len(xs) < 500:
            continue
        q = [xs[len(xs) * k // 5:len(xs) * (k + 1) // 5] for k in range(5)]
        rows_ = [{"range": [round(g[0]["f"][name], 2), round(g[-1]["f"][name], 2)], "n": len(g), "avg_r": avg([e["r"] for e in g]),
                  "early_stop_pct": round(sum(e["early"] for e in g) / len(g) * 100, 1), "took_pct": round(sum(e["took"] for e in g) / len(g) * 100, 1),
                  "first_half": avg([e["r"] for e in g if e["date"] < split]), "second_half": avg([e["r"] for e in g if e["date"] >= split])} for g in q]
        d_all = rows_[4]["avg_r"] - rows_[0]["avg_r"]; d1 = (rows_[4]["first_half"] or 0) - (rows_[0]["first_half"] or 0); d2 = (rows_[4]["second_half"] or 0) - (rows_[0]["second_half"] or 0)
        best = max(range(5), key=lambda k: rows_[k]["avg_r"]); worst = min(range(5), key=lambda k: rows_[k]["avg_r"])
        feats[name] = {"quintiles": rows_, "top_minus_bottom_r": round(d_all, 2), "first_half_diff": round(d1, 2), "second_half_diff": round(d2, 2), "same_direction": d1 * d2 > 0,
                       "early_stop_top_minus_bottom": round(rows_[4]["early_stop_pct"] - rows_[0]["early_stop_pct"], 1), "best_quintile": best + 1, "worst_quintile": worst + 1,
                       "median_early_stopped": round(stt.median(e["f"][name] for e in xs if e["early"]), 2), "median_big_winner": round(stt.median(e["f"][name] for e in xs if e["big"]), 2),
                       "median_all": round(stt.median(e["f"][name] for e in xs), 2)}
    order = sorted(feats, key=lambda k: -abs(feats[k]["top_minus_bottom_r"]))
    # 점검표 후보: 한 가지씩 걸렀을 때와 겹쳤을 때 (결과를 본 뒤 고른 기준 — 실제보다 좋게 보임)
    F = lambda e, k: e["f"][k]  # noqa: E731
    RULES_ = [("그날 상승폭 15% 미만", lambda e: F(e, "그날 상승폭(%)") < 15), ("20일선과의 거리 25% 미만", lambda e: F(e, "20일선과의 거리(%)") < 25),
              ("직전 20일 상승 30% 미만", lambda e: F(e, "직전 20일 상승(%, 전날까지)") < 30), ("ATR 7% 미만", lambda e: F(e, "ATR(주가 대비 %)") < 7),
              ("종가 위치 0.7 이상", lambda e: F(e, "종가 위치(0=저가, 1=고가)") >= 0.7), ("거래량 배수 5배 미만", lambda e: (F(e, "거래량 배수(50일 평균 대비)") or 0) < 5),
              ("업종 1~5위", lambda e: (F(e, "업종 순위") or 99) <= 5), ("전날 ADR 80 이상", lambda e: (F(e, "전날 ADR") or 0) >= 80), ("RS 90 이상", lambda e: (F(e, "RS") or 0) >= 90)]

    def rs_(g):
        return {"n": len(g), "avg_r": avg([e["r"] for e in g]), "early_stop_pct": round(sum(e["early"] for e in g) / len(g) * 100, 1) if g else None,
                "first_half": avg([e["r"] for e in g if e["date"] < split]), "second_half": avg([e["r"] for e in g if e["date"] >= split])}
    checks = {nm: {"kept": rs_([e for e in ev if f(e)]), "dropped": rs_([e for e in ev if not f(e)])} for nm, f in RULES_}
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "define": run_anatomy.__doc__.strip(), "period": [ev[0]["date"], ev[-1]["date"]], "split": split, "base": base,
           "ranking_by_r_spread": [{"feature": k, **{x: feats[k][x] for x in ("top_minus_bottom_r", "first_half_diff", "second_half_diff", "same_direction", "early_stop_top_minus_bottom", "best_quintile", "worst_quintile",
                                                                              "median_early_stopped", "median_big_winner", "median_all")}} for k in order],
           "features": {k: feats[k]["quintiles"] for k in order}, "checklist_one_by_one": checks,
           "limits": ["특징을 19가지 한꺼번에 봤으므로 우연히 크게 나온 차이가 섞여 있음 — 앞·뒤 절반 방향이 같은 것만 볼 것", "5등분 경계와 점검표 기준은 결과를 본 뒤 정한 값(실제보다 좋게 보임)",
                      "일봉 · 신호일 종가 진입 · 업종 분류와 주식 수는 지금 기준 · 비용 0.23% 반영"]}
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / f"long_anatomy{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"base": base, "ranking": [(x["feature"], x["top_minus_bottom_r"], x["same_direction"]) for x in out["ranking_by_r_spread"]], "seconds": out["seconds"]}


def _sim_pyr(rows, i, R, adds=(), stop_mode="keep", be_mode="entry"):
    """불타기 시뮬레이션. adds = ((몇 R에서, 처음 물량의 몇 배를 더 삼), …). 처음 물량 1 = −8% 손절이 1R인 크기. 손익은 처음 위험(1R) 단위.
    stop_mode: keep = 손절가 그대로 / risk1 = 더 살 때마다 전체 손실이 −1R을 넘지 않게 손절가를 올림 / entry = 처음 더 살 때 손절가를 처음 매수가로.
    3R(처음 매수가 기준)에 전체의 절반 익절 → 손절가 = 처음 매수가(be_mode=entry, 책) 또는 평균 단가(avg) → 20일선 종가 이탈 시 나머지.
    하루 안 순서는 모른다: 먼저 (어제까지의) 손절가를 보고, 그다음 낮은 가격부터 추가 매수·익절을 처리, 올린 손절가는 다음 날부터."""
    E = rows[i]["close"]; unit = E * R["one_r"]
    S = E - unit; tgt = E + R["take_r"] * unit
    c = [r["close"] for r in rows]
    Q, C, real, took, be, done, maxq = 1.0, E, 0.0, False, None, 0, 1.0
    fee = lambda q, px: q * px * R.get("cost", 0.0) / unit  # noqa: E731
    for j in range(i + 1, len(rows)):
        r = rows[j]
        if r["low"] <= S:
            px = min(r["open"], S)
            return {"r": round(real + (Q * px - C) / unit - fee(Q, px), 2), "exit": r["date"], "days": j - i, "how": "본전 청산" if took else "손절", "took": took, "be": be, "adds": done, "maxq": maxq}
        newS = S
        while done < len(adds) and not took and r["high"] >= E + adds[done][0] * unit:
            px = max(r["open"], E + adds[done][0] * unit)
            Q += adds[done][1]; C += adds[done][1] * px; done += 1; maxq = max(maxq, Q)
            if stop_mode == "risk1":
                newS = max(newS, (C - unit) / Q)
            elif stop_mode == "entry":
                newS = max(newS, E)
        if not took and r["high"] >= tgt:
            px = max(r["open"], tgt); f = R["take_pct"]
            real += (f * Q * px - f * C) / unit - fee(f * Q, px); Q *= 1 - f; C *= 1 - f
            took, be = True, r["date"]
            newS = max(newS, E if be_mode == "entry" else C / Q)
        S = newS
        if took and j >= R["trail_ma"] and c[j] < sum(c[j - R["trail_ma"] + 1:j + 1]) / R["trail_ma"]:
            return {"r": round(real + (Q * c[j] - C) / unit - fee(Q, c[j]), 2), "exit": r["date"], "days": j - i, "how": "20일선 이탈", "took": True, "be": be, "adds": done, "maxq": maxq}
    last = rows[-1]["close"]
    return {"r": round(real + (Q * last - C) / unit - fee(Q, last), 2), "exit": None, "days": len(rows) - 1 - i, "how": "보유 중(평가)", "took": took, "be": be, "adds": done, "maxq": maxq}


def run_pyramid(years=10):
    """불타기(피라미딩) 비교 (2026-12-09 사용자 요청, 비교 자료 — 매매 규칙을 바꾸지 않는다). 책 Ch.04 '수익 극대화 전략'의 예시를 숫자로 옮김:
    처음 물량 1(−8% 손절 = 1R = 계좌의 2%)에, 1R·2R에 닿을 때 처음 물량의 30%·15%(책 예시) 또는 50%·25%를 더 산다. 3R은 처음 매수가 기준(책).
    손절가는 그대로 / 더 살 때마다 전체 손실이 −1R을 넘지 않게 올림(책: '사이즈에 맞춰 손절매 라인도 높여야') / 처음 더 살 때 본전으로. 비용 왕복 0.23%."""
    import statistics as stt
    t0 = time.time()
    R = B.rules()
    cand = json.loads((CACHE / f"long_cand_port{_sfx(years)}.json").read_text())["cand"]
    sig = sorted([t for t in cand if t["kind"] == "돌파"], key=lambda t: t["date"])
    have = {x["code"] for x in load_universe()["stocks"]}
    ev, same = [], 0
    for t in sig:
        rows = fetch(t["code"], years)
        i = next((k for k, r in enumerate(rows) if r["date"] == t["date"]), None)
        if i is None:
            continue
        ev.append((t, rows, i))
        if len(ev) <= 300:
            same += B.simulate(rows, i, R)["r"] == _sim_pyr(rows, i, R)["r"]
    split = ev[len(ev) // 2][0]["date"]
    # 1R·2R에 닿은 뒤 어디로 갔나
    path = {"n": 0, "hit1": 0, "hit2": 0, "hit3": 0, "hit1_then_stop": 0, "hit2_then_stop": 0}
    for t, rows, i in ev:
        E = rows[i]["close"]; u = E * R["one_r"]; h1 = h2 = False
        path["n"] += 1
        for j in range(i + 1, len(rows)):
            r = rows[j]
            if r["low"] <= E - u:
                path["hit1_then_stop"] += h1; path["hit2_then_stop"] += h2
                break
            if not h1 and r["high"] >= E + u:
                h1 = True; path["hit1"] += 1
            if not h2 and r["high"] >= E + 2 * u:
                h2 = True; path["hit2"] += 1
            if r["high"] >= E + 3 * u:
                path["hit3"] += 1
                break

    def trades(**kw):
        out = []
        for t, rows, i in ev:
            sim = _sim_pyr(rows, i, R, **kw)
            if t["code"] not in have and not sim["exit"]:
                sim["exit"] = rows[-1]["date"]
            if sim["exit"]:
                out.append({**sim, "code": t["code"], "date": t["date"], "rs": t["rs"], "kind": "돌파", "stop": R["one_r"] / max(1.0, 1 + sum(a[1] for a in kw.get("adds", ())))})   # stop은 계좌 계산의 현금 한도용(가장 커졌을 때 크기)
        return out

    def summ(ts):
        st = B.stats(ts)
        o = {k: st.get(k) for k in ("n", "win_rate", "avg_r", "profit_factor", "max_dd_r", "max_loss_streak", "avg_win", "avg_loss")}
        o["big_win_5r_pct"] = round(sum(1 for t in ts if t["r"] >= 5) / len(ts) * 100, 1)
        o["worst_r"] = min(t["r"] for t in ts); o["loss_over_1r_pct"] = round(sum(1 for t in ts if t["r"] < -1.1) / len(ts) * 100, 1)
        o["added_pct"] = round(sum(1 for t in ts if t["adds"]) / len(ts) * 100, 1); o["avg_max_size"] = round(stt.mean(t["maxq"] for t in ts), 2)
        o["first_half_avg_r"] = B.stats([t for t in ts if t["date"] < split]).get("avg_r"); o["second_half_avg_r"] = B.stats([t for t in ts if t["date"] >= split]).get("avg_r")
        rr = sorted((_acct_by_stop(ts, seed=k) for k in range(31)), key=lambda x: x["cagr_pct"])
        o["account"] = {"cagr_min": rr[0]["cagr_pct"], "cagr_median": rr[15]["cagr_pct"], "cagr_max": rr[-1]["cagr_pct"], "max_dd_median": sorted(x["max_dd_pct"] for x in rr)[15], "taken_median": sorted(x["taken"] for x in rr)[15]}
        return o
    A1, A2, A3 = ((1, 0.3), (2, 0.15)), ((1, 0.5), (2, 0.25)), ((1, 0.3),)
    V = [("지금 규칙(불타기 없음)", {}), ("1R +30% · 2R +15% (책 예시) · 손절가 그대로", {"adds": A1}), ("1R +30% · 2R +15% · 전체 손실 −1R 안으로 손절가 올림", {"adds": A1, "stop_mode": "risk1"}),
         ("1R +30% · 2R +15% · 처음 더 살 때 손절가 본전", {"adds": A1, "stop_mode": "entry"}), ("1R +30%만 · 손절가 그대로", {"adds": A3}),
         ("1R +50% · 2R +25% · 손절가 그대로", {"adds": A2}), ("1R +50% · 2R +25% · 전체 손실 −1R 안으로 손절가 올림", {"adds": A2, "stop_mode": "risk1"}),
         ("2R +30%만 · 손절가 그대로", {"adds": ((2, 0.3),)}), ("1R +30% · 2R +15% · 손절가 그대로 · 3R 뒤 손절가 = 평균 단가", {"adds": A1, "be_mode": "avg"})]
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "define": run_pyramid.__doc__.strip(), "signals": len(ev), "period": [ev[0][0]["date"], ev[-1][0]["date"]], "split": split,
           "selfcheck_same_as_simulate": f"{same}/300",
           "after_reaching": {"reach_1r_pct": round(path["hit1"] / path["n"] * 100, 1), "reach_2r_pct": round(path["hit2"] / path["n"] * 100, 1), "reach_3r_pct": round(path["hit3"] / path["n"] * 100, 1),
                              "of_1r_then_3r_pct": round(path["hit3"] / path["hit1"] * 100, 1), "of_1r_then_stopped_pct": round(path["hit1_then_stop"] / path["hit1"] * 100, 1),
                              "of_2r_then_3r_pct": round(path["hit3"] / path["hit2"] * 100, 1), "of_2r_then_stopped_pct": round(path["hit2_then_stop"] / path["hit2"] * 100, 1)},
           "limits": ["일봉만 · 하루 안 순서는 모름(먼저 어제까지의 손절가, 그다음 추가 매수·익절, 올린 손절가는 다음 날부터)", "R은 처음 위험(계좌의 2%) 단위 — 불타기를 하면 한 거래의 최대 손실이 −1R보다 커질 수 있음(loss_over_1r_pct)",
                      "계좌 계산은 종목 크기를 '가장 커졌을 때'로 잡아 현금 한도를 봄(조금 보수적) · 같은 날 신호 무작위 31번 가운데값", "책의 '추가 셋업·신고가 갱신 때 더 사기'는 넣지 않음(가격이 R에 닿을 때만)"],
           "variants": [{"name": nm, **summ(trades(**kw))} for nm, kw in V]}
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / f"long_pyramid{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"selfcheck": out["selfcheck_same_as_simulate"], "after_reaching": out["after_reaching"], "variants": [{k: v.get(k) for k in ("name", "avg_r", "win_rate", "profit_factor", "max_dd_r")} for v in out["variants"]]}


def _rsi(c, n=14):
    """와일더 방식 RSI. 값이 없는 앞부분은 None."""
    out = [None] * len(c)
    if len(c) <= n:
        return out
    g = sum(max(c[k] - c[k - 1], 0) for k in range(1, n + 1)) / n
    l_ = sum(max(c[k - 1] - c[k], 0) for k in range(1, n + 1)) / n
    out[n] = 100 - 100 / (1 + g / l_) if l_ else 100.0
    for k in range(n + 1, len(c)):
        d = c[k] - c[k - 1]
        g = (g * (n - 1) + max(d, 0)) / n; l_ = (l_ * (n - 1) + max(-d, 0)) / n
        out[k] = 100 - 100 / (1 + g / l_) if l_ else 100.0
    return out


def _sim_ev(rows, i, R, bad=None, events=(), add=0.3, max_adds=2, stop_mode="keep", ok_day=None, after_take=False, at=None):
    """지금 매도 규칙 + ① 지수 조건이 깨진 날(bad[날짜] = True) 종가에 전량 정리 ② 수익 중에 '사건'이 나오면 추가 매수.
    사건: gap = 시가가 전날 고가와 직전 60일 고가를 모두 넘고 전날 종가 대비 +2%↑(시가에 삼) / brk = 종가가 직전 60일 고가를 넘고 거래량이 50일 평균의 1.5배↑(종가에 삼).
    add = 처음 물량 대비 추가 비율. stop_mode: keep / risk1(전체 손실이 −1R 안에 들게 손절가를 올림, 다음 날부터). ok_day[날짜]가 거짓이면 그날은 추가 매수 안 함.
    at = 봉 번호 모음을 주면 그 날 종가에 추가 매수(계기를 밖에서 정할 때, run_pyr_trig). bad·events·at이 비면 backtest.simulate(지금 규칙)와 같다."""
    E = rows[i]["close"]; unit = E * R["one_r"]
    S = E - unit; tgt = E + R["take_r"] * unit
    c = [r["close"] for r in rows]
    Q, C, real, took, be, done, add_days = 1.0, E, 0.0, False, None, 0, []
    fee = lambda q, px: q * px * R.get("cost", 0.0) / unit  # noqa: E731
    res = lambda r_, d, j, how: {"r": round(r_, 2), "exit": d, "days": j - i, "how": how, "took": took, "be": be, "adds": done, "add_days": add_days}  # noqa: E731
    for j in range(i + 1, len(rows)):
        r, p = rows[j], rows[j - 1]
        if r["low"] <= S:
            px = min(r["open"], S)
            return res(real + (Q * px - C) / unit - fee(Q, px), r["date"], j, "본전 청산" if took else "손절")
        newS = S
        can = events and done < max_adds and (after_take or not took) and j >= 60 and (ok_day is None or ok_day.get(r["date"]))
        if can and "gap" in events:
            hi60 = max(x["high"] for x in rows[j - 60:j])
            if r["open"] > p["high"] and r["open"] > hi60 and r["open"] / p["close"] - 1 >= 0.02 and r["open"] > E:
                Q += add; C += add * r["open"]; done += 1; add_days.append(j - i)
                if stop_mode == "risk1":
                    newS = max(newS, (C - unit) / Q)
                can = done < max_adds
        if not took and r["high"] >= tgt:
            px = max(r["open"], tgt); f = R["take_pct"]
            real += (f * Q * px - f * C) / unit - fee(f * Q, px); Q *= 1 - f; C *= 1 - f
            took, be = True, r["date"]; newS = max(newS, E)
        if can and "brk" in events and (after_take or not took):
            hi60 = max(x["high"] for x in rows[j - 60:j]); v50 = sum(x["volume"] for x in rows[j - 50:j]) / 50
            if c[j] > hi60 and c[j] > E and v50 and r["volume"] >= 1.5 * v50 and not (add_days and add_days[-1] == j - i):
                Q += add; C += add * c[j]; done += 1; add_days.append(j - i)
                if stop_mode == "risk1":
                    newS = max(newS, (C - unit) / Q)
        if at and j in at and done < max_adds:
            Q += add; C += add * c[j]; done += 1; add_days.append(j - i)
            if stop_mode == "risk1":
                newS = max(newS, (C - unit) / Q)
        S = newS
        if bad and bad.get(r["date"]):
            return res(real + (Q * c[j] - C) / unit - fee(Q, c[j]), r["date"], j, "지수 이탈 정리")
        if took and j >= R["trail_ma"] and c[j] < sum(c[j - R["trail_ma"] + 1:j + 1]) / R["trail_ma"]:
            return res(real + (Q * c[j] - C) / unit - fee(Q, c[j]), r["date"], j, "20일선 이탈")
    last = rows[-1]["close"]
    return res(real + (Q * last - C) / unit - fee(Q, last), None, len(rows) - 1, "보유 중(평가)")


def run_alba(years=10):
    """블로그 '알바트로스의 파생 이야기'의 주식 방식 세 가지를 과거 자료로 확인 (2026-12-10 사용자 요청, 비교 자료 — 매매 규칙을 바꾸지 않는다. 블로그는 2차 자료·글쓴이 개인 의견).
    ① 지수 120일선 필터: 지수가 이동평균선 위일 때만 정식 돌파 신호를 삼(코스피·코스닥 × 20·35·60·120·240일선) + 지수가 120일선을 깨면 보유분도 정리.
    ② 120일선 아래 + RSI 25 근처 매수: 지수(30년) 종가가 120일선 아래이고 RSI(14일)가 25·30 이하인 날에 지수를 샀을 때 그 뒤 수익률. 글에 RSI 기간·대상이 없어 14일·지수로 가정.
    ③ 사건이 있을 때만 불타기: 수익 중에 '갭으로 최근 60일 가격 범위를 넘음' 또는 '거래량 실린 60일 고가 돌파'가 나오면 처음 물량의 30%를 더 삼(최대 2번). 글에 기간·배수가 없어 60일·1.5배·+2% 갭으로 가정."""
    import statistics as stt
    import sector_etf
    t0 = time.time()
    R = B.rules()
    cand = json.loads((CACHE / f"long_cand_port{_sfx(years)}.json").read_text())["cand"]
    sig = sorted([t for t in cand if t["kind"] == "돌파"], key=lambda t: t["date"])
    have = {x["code"] for x in load_universe()["stocks"]}
    IDX = {}
    for code, nm in (("KOSPI", "코스피"), ("KOSDAQ", "코스닥")):
        rows = sector_etf.daily(code, nm, 250 * 30)["rows"]
        d = [r["date"] for r in rows]; c = [r["close"] for r in rows]
        ma = {n: {d[k]: sum(c[k - n + 1:k + 1]) / n for k in range(n - 1, len(c))} for n in (20, 35, 60, 120, 240)}
        IDX[nm] = {"d": d, "c": c, "ma": ma, "above": {n: {x: c[k] > ma[n][x] for k, x in enumerate(d) if x in ma[n]} for n in ma}}
    ev = []
    same = 0
    for t in sig:
        rows = fetch(t["code"], years)
        i = next((k for k, r in enumerate(rows) if r["date"] == t["date"]), None)
        if i is None or i < 60:
            continue
        ev.append((t, rows, i))
        if len(ev) <= 300:
            same += B.simulate(rows, i, R)["r"] == _sim_ev(rows, i, R)["r"]
    split = ev[len(ev) // 2][0]["date"]

    def trades(keep=None, **kw):
        out = []
        for t, rows, i in ev:
            if keep and not keep(t):
                continue
            sim = _sim_ev(rows, i, R, **kw)
            if t["code"] not in have and not sim["exit"]:
                sim["exit"] = rows[-1]["date"]
            if sim["exit"]:
                mult = 1 + kw.get("add", 0.3) * kw.get("max_adds", 2) if kw.get("events") else 1
                out.append({**sim, "code": t["code"], "date": t["date"], "rs": t["rs"], "kind": "돌파", "stop": R["one_r"] / mult, "sec": t["sec_rank"]})
        return out

    def summ(ts):
        st = B.stats(ts)
        o = {k: st.get(k) for k in ("n", "win_rate", "avg_r", "profit_factor", "max_dd_r", "avg_days")}
        o["first_half_avg_r"] = B.stats([t for t in ts if t["date"] < split]).get("avg_r"); o["second_half_avg_r"] = B.stats([t for t in ts if t["date"] >= split]).get("avg_r")
        o["loss_over_1r_pct"] = round(sum(1 for t in ts if t["r"] < -1.1) / len(ts) * 100, 1); o["big_win_5r_pct"] = round(sum(1 for t in ts if t["r"] >= 5) / len(ts) * 100, 1)
        o["added_pct"] = round(sum(1 for t in ts if t["adds"]) / len(ts) * 100, 1)
        hows = Counter(t["how"] for t in ts); o["idx_exit_pct"] = round(hows.get("지수 이탈 정리", 0) / len(ts) * 100, 1)
        rr = sorted((_acct_by_stop(ts, seed=k) for k in range(31)), key=lambda x: x["cagr_pct"])
        o["account"] = {"cagr_min": rr[0]["cagr_pct"], "cagr_median": rr[15]["cagr_pct"], "cagr_max": rr[-1]["cagr_pct"], "max_dd_median": sorted(x["max_dd_pct"] for x in rr)[15], "taken_median": sorted(x["taken"] for x in rr)[15]}
        # 앞·뒤 절반 계좌(가운데값)
        for nm, f in (("account_first_half_cagr", lambda t: t["date"] < split), ("account_second_half_cagr", lambda t: t["date"] >= split)):
            sub = [t for t in ts if f(t)]
            o[nm] = sorted(_acct_by_stop(sub, seed=k)["cagr_pct"] for k in range(15))[7] if len(sub) > 30 else None
        return o
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "define": run_alba.__doc__.strip(), "signals": len(ev), "period": [ev[0][0]["date"], ev[-1][0]["date"]], "split": split,
           "selfcheck_same_as_simulate": f"{same}/300",
           "limits": ["블로그에 없는 숫자(RSI 기간 14일, 갭·고가 기간 60일, 거래량 1.5배, 갭 +2%, 추가 물량 30%)는 Claude가 정한 가정", "일봉 · 신호일 종가 진입 · 하루 안 순서는 모름(먼저 어제까지의 손절가 → 갭 추가 매수 → 익절 → 종가 사건 → 지수 정리)",
                      "계좌는 같은 날 신호를 아무 순서로 고른 31번의 가운데값 · 종목당 위험 2% · 동시 위험 6% · 비용 0.23%", "지수 30년 자료의 ②는 지수 자체를 산 결과(배당·비용 제외) — 사건 날이 며칠씩 붙어 있어 건수만큼 독립적이지 않음",
                      "여러 조합을 비교했으므로 1등 값은 실제보다 좋게 보임 — 앞·뒤 절반을 함께 볼 것"]}
    # ① 지수 이동평균선 필터
    base = trades()
    p1 = {"지금 규칙(필터 없음)": summ(base)}
    for nm in IDX:
        for n in (20, 35, 60, 120, 240):
            ab = IDX[nm]["above"][n]
            p1[f"{nm} {n}일선 위일 때만 매수"] = summ(trades(keep=lambda t, ab=ab: ab.get(t["date"])))
        ab = IDX[nm]["above"][120]
        bad = {d: not v for d, v in ab.items()}
        p1[f"{nm} 120일선 위일 때만 매수 + 120일선 깨지면 전량 정리"] = summ(trades(keep=lambda t, ab=ab: ab.get(t["date"]), bad=bad))
        p1[f"(매수 필터 없이) {nm} 120일선 깨지면 전량 정리만"] = summ(trades(bad=bad))
        # 신호별 성적: 위/아래
        for lab, f in ((f"[신호별] {nm} 120일선 위", lambda t, ab=ab: ab.get(t["date"])), (f"[신호별] {nm} 120일선 아래", lambda t, ab=ab: ab.get(t["date"]) is False)):
            g = [t for t in base if f(t)]
            st = B.stats(g) if g else {}
            p1[lab] = {"n": len(g), "avg_r": st.get("avg_r"), "win_rate": st.get("win_rate"), "first_half_avg_r": B.stats([t for t in g if t["date"] < split]).get("avg_r"), "second_half_avg_r": B.stats([t for t in g if t["date"] >= split]).get("avg_r")}
        days10 = [x for x in IDX[nm]["d"] if x >= ev[0][0]["date"]]
        p1[f"[참고] {nm} 120일선 위였던 날 비율(%)"] = round(sum(1 for x in days10 if ab.get(x)) / len(days10) * 100, 1)
    out["part1_index_ma_filter"] = p1
    # ② 120일선 아래 + RSI
    H = (5, 10, 20, 60, 120)
    p2 = {}
    for nm, X in IDX.items():
        d, c = X["d"], X["c"]; rsi = _rsi(c, 14); ma120 = X["ma"][120]
        fw = lambda k: [(c[k + h] / c[k] - 1) * 100 if k + h < len(c) else None for h in H]  # noqa: E731

        def agg(ks):
            o = {"days": len(ks)}
            for a, h in enumerate(H):
                xs = [fw(k)[a] for k in ks if fw(k)[a] is not None]
                if xs:
                    o[f"{h}일 뒤"] = {"avg": round(stt.mean(xs), 2), "median": round(stt.median(xs), 2), "up_pct": round(sum(1 for x in xs if x > 0) / len(xs) * 100, 1), "worst": round(min(xs), 1)}
            return o
        allk = [k for k in range(260, len(c)) if d[k] in ma120 and rsi[k] is not None]
        below = [k for k in allk if c[k] < ma120[d[k]]]
        res = {"기간": [d[allk[0]], d[-1]], "모든 날": agg(allk), "120일선 위 모든 날": agg([k for k in allk if c[k] >= ma120[d[k]]]), "120일선 아래 모든 날": agg(below)}
        for th in (25, 30):
            ks = [k for k in below if rsi[k] <= th]
            firsts = [k for a, k in enumerate(ks) if a == 0 or k - ks[a - 1] > 20]              # 20거래일 넘게 떨어져 있으면 새 사건
            res[f"120일선 아래 + RSI {th} 이하인 날"] = agg(ks)
            res[f"120일선 아래 + RSI {th} 이하 — 사건의 첫날만"] = {**agg(firsts), "dates": [d[k] for k in firsts]}
            # 첫날에 사서 견딘 최대 손실(그 뒤 60일 안 최저 종가)
            dd = [min(c[k:k + 61]) / c[k] - 1 for k in firsts if k + 60 < len(c)]
            res[f"120일선 아래 + RSI {th} 이하 — 사건의 첫날만"]["산 뒤 60일 안 최대 하락(가운데값·최악)"] = [round(stt.median(dd) * 100, 1), round(min(dd) * 100, 1)] if dd else None
        res["120일선 아래 + RSI 30 초과인 날(비교)"] = agg([k for k in below if rsi[k] > 30])
        res["지금"] = {"date": d[-1], "close": c[-1], "ma120": round(ma120[d[-1]], 1), "rsi14": round(rsi[-1], 1)}
        p2[nm] = res
    out["part2_rsi_below_ma120"] = p2
    # ③ 사건 불타기
    okk = IDX["코스피"]["above"][120]
    V = [("지금 규칙(불타기 없음)", {}), ("갭 사건에만 +30% (최대 2번) · 손절 그대로", {"events": ("gap",)}), ("거래량 실린 60일 고가 돌파에만 +30% · 손절 그대로", {"events": ("brk",)}),
         ("갭 또는 돌파 +30% · 손절 그대로", {"events": ("gap", "brk")}), ("갭 또는 돌파 +30% · 전체 손실 −1R 안으로 손절 올림", {"events": ("gap", "brk"), "stop_mode": "risk1"}),
         ("갭 또는 돌파 +50% · 손절 그대로", {"events": ("gap", "brk"), "add": 0.5}), ("갭 또는 돌파 +30% · 코스피 120일선 위일 때만", {"events": ("gap", "brk"), "ok_day": okk}),
         ("갭 또는 돌파 +30% · 3R 익절 뒤에도 허용", {"events": ("gap", "brk"), "after_take": True}), ("갭 사건에만 +30% · 손절 올림", {"events": ("gap",), "stop_mode": "risk1"})]
    p3 = {}
    for nm, kw in V:
        ts = trades(**kw)
        o = summ(ts)
        ad = [t for t in ts if t["adds"]]
        if ad:
            o["added_trades"] = {"n": len(ad), "avg_r": round(stt.mean(t["r"] for t in ad), 2), "took_pct": round(sum(t["took"] for t in ad) / len(ad) * 100, 1),
                                 "stopped_pct": round(sum(1 for t in ad if t["how"] == "손절") / len(ad) * 100, 1), "first_add_day_median": stt.median(t["add_days"][0] for t in ad)}
        p3[nm] = o
    # 같은 거래를 불타기 없이 했을 때(사건이 나온 거래만) — 사건이 '좋은 거래'를 골라내는지
    ad_keys = {(t["code"], t["date"]) for t in trades(events=("gap", "brk")) if t["adds"]}
    g = [t for t in base if (t["code"], t["date"]) in ad_keys]; ng = [t for t in base if (t["code"], t["date"]) not in ad_keys]
    p3["[참고] 사건이 나온 거래를 불타기 없이 했을 때"] = {"n": len(g), "avg_r": B.stats(g).get("avg_r"), "win_rate": B.stats(g).get("win_rate")}
    p3["[참고] 사건이 안 나온 거래"] = {"n": len(ng), "avg_r": B.stats(ng).get("avg_r"), "win_rate": B.stats(ng).get("win_rate")}
    out["part3_event_pyramid"] = p3
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / f"long_alba{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"selfcheck": out["selfcheck_same_as_simulate"], "seconds": out["seconds"]}


def _lot_tied(rows, j, end, end_px, R):
    """더 산 물량만 따로: j일 종가에 사서 손절은 그 가격의 −8%, 처음 물량이 다 팔리는 날(end, 가격 end_px)에 함께 판다. R 단위 = 이 물량의 손절폭."""
    P = rows[j]["close"]; u = P * R["one_r"]; st = P - u
    for k in range(j + 1, len(rows) if end is None else end + 1):
        r = rows[k]
        if r["low"] <= st and not (k == end and end_px > st):
            px = min(r["open"], st)
            return round((px - P) / u - px * R.get("cost", 0.0) / u, 2), k
        if k == end:
            return round((end_px - P) / u - end_px * R.get("cost", 0.0) / u, 2), k
    px = rows[-1]["close"]
    return round((px - P) / u - px * R.get("cost", 0.0) / u, 2), None


def _sim_trend(rows, i, R, stop, ma=20):
    """3R 절반 익절·본전 없이: 처음 손절(종가 대비 stop) 아니면 종가가 ma일선 아래로 마감한 날 전부 매도. R = 처음 손절폭 단위. 비용 왕복 반영."""
    E = rows[i]["close"]; unit = E * stop; S = E - unit
    c = [r["close"] for r in rows]
    cost = lambda px: px * R.get("cost", 0.0) / unit  # noqa: E731
    for j in range(i + 1, len(rows)):
        r = rows[j]
        if r["low"] <= S:
            px = min(r["open"], S)
            return {"r": round((px - E) / unit - cost(px), 2), "exit": r["date"], "days": j - i, "how": "손절", "took": False, "be": None, "adds": 0}
        if j >= ma and c[j] < sum(c[j - ma + 1:j + 1]) / ma:
            return {"r": round((c[j] - E) / unit - cost(c[j]), 2), "exit": r["date"], "days": j - i, "how": f"{ma}일선 이탈", "took": False, "be": None, "adds": 0}
    return {"r": round((c[-1] - E) / unit - cost(c[-1]), 2), "exit": None, "days": len(rows) - 1 - i, "how": "보유 중(평가)", "took": False, "be": None, "adds": 0}


def run_review(years=10):
    """1월 말 규칙 재검토 자료 (2026-12-22 사용자 요청, 비교 자료 — 매매 규칙은 2027-01-31까지 고정, 이 결과로 바로 바꾸지 않는다).
    같은 10년 정식 돌파 신호에 '바꿀 후보'를 하나씩 얹어 지금 규칙과 견준다. 판단은 앞 절반(옛 기간)과 뒤 절반(최근)을 따로 본다:
    한쪽 기간에서만 좋은 후보는 우연이거나 그 시기 장세 덕일 수 있어서다. 계좌 성적은 같은 날 신호를 아무 순서로 고른 31번의 가운데값
    (종목당 위험 2% · 동시 위험 6% · 비용 왕복 0.23%). '빠지는 신호'의 평균 R도 함께 낸다 — 거르는 후보라면 빠지는 쪽이 뚜렷이 나빠야 한다."""
    import statistics as stt
    import sector_etf
    t0 = time.time()
    R = B.rules()
    cf = CACHE / f"long_cand_port{_sfx(years)}.json"
    cand = json.loads(cf.read_text())["cand"]
    sig = sorted([t for t in cand if t["kind"] == "돌파"], key=lambda t: t["date"])
    have = {x["code"] for x in load_universe()["stocks"]}
    rows = sector_etf.daily("KOSPI", "코스피", 250 * 30)["rows"]
    d = [r["date"] for r in rows]; c = [r["close"] for r in rows]
    ma120 = {d[k]: sum(c[k - 119:k + 1]) / 120 for k in range(119, len(c))}
    above120 = {x: c[k] > ma120[x] for k, x in enumerate(d) if x in ma120}
    bad120 = {x: not v for x, v in above120.items()}
    ev = []
    for t in sig:
        rr = fetch(t["code"], years)
        i = next((k for k, r in enumerate(rr) if r["date"] == t["date"]), None)
        if i is None or i < 60:
            continue
        ev.append((t, rr, i))
    split = ev[len(ev) // 2][0]["date"]

    def trades(keep=None, stop=None, bad=None, trend=False):
        out = []
        for t, rr, i in ev:
            if keep and not keep(t):
                continue
            RR = {**R, "one_r": stop} if stop else R
            sim = _sim_trend(rr, i, R, stop or R["one_r"]) if trend else _sim_ev(rr, i, RR, bad=bad) if bad else B.simulate(rr, i, RR)
            if t["code"] not in have and not sim["exit"]:
                sim["exit"] = rr[-1]["date"]
            if sim["exit"]:
                out.append({**sim, "code": t["code"], "date": t["date"], "rs": t["rs"], "kind": "돌파", "stop": RR["one_r"]})
        return out

    def acct(ts):
        if len(ts) < 20:
            return None
        rr = sorted((_acct_by_stop(ts, seed=k) for k in range(31)), key=lambda x: x["cagr_pct"])
        return {"cagr_median": rr[15]["cagr_pct"], "cagr_min": rr[0]["cagr_pct"], "cagr_max": rr[-1]["cagr_pct"],
                "max_dd_median": sorted(x["max_dd_pct"] for x in rr)[15], "taken_median": sorted(x["taken"] for x in rr)[15]}

    def half(ts, first):
        return [x for x in ts if (x["date"] < split) == first]

    def se(ts):
        r = [x["r"] for x in ts]
        return round(stt.stdev(r) / len(r) ** 0.5, 3) if len(r) > 2 else None

    def summ(ts, keep=None):
        st = B.stats(ts)
        o = {k: st.get(k) for k in ("n", "win_rate", "avg_r", "profit_factor", "max_dd_r", "avg_days")}
        o["avg_r_se"] = se(ts)
        for nm, first in (("old", True), ("recent", False)):
            h = half(ts, first)
            o[nm] = {"n": len(h), "avg_r": B.stats(h).get("avg_r") if h else None, "avg_r_se": se(h), "account": acct(h)}
        o["account"] = acct(ts)
        if keep:      # 빠지는 신호(지금 규칙에서는 샀을 것)
            out_ = [x for x, k in zip(base, base_keys) if not keep(k)]
            o["dropped"] = {"n": len(out_), "avg_r": B.stats(out_).get("avg_r") if out_ else None, "avg_r_se": se(out_),
                            "old_avg_r": B.stats(half(out_, True)).get("avg_r") if half(out_, True) else None,
                            "recent_avg_r": B.stats(half(out_, False)).get("avg_r") if half(out_, False) else None}
        return o

    base = trades()
    tk = {(t["code"], t["date"]): t for t, _, _ in ev}
    base_keys = [tk[(x["code"], x["date"])] for x in base]
    k120 = lambda t: above120.get(t["date"], False)  # noqa: E731
    cands = [
        ("지금 규칙", {}, None),
        ("[진입] 코스피 20일선 위일 때만", {"keep": lambda t: bool(t.get("market_ok"))}, "entry"),
        ("[진입] 코스피 120일선 위일 때만", {"keep": k120}, "entry"),
        ("[진입] 업종 순위 1~5위만", {"keep": lambda t: (t.get("sec_rank") or 99) <= 5}, "entry"),
        ("[진입] 업종 순위 1~10위만", {"keep": lambda t: (t.get("sec_rank") or 99) <= 10}, "entry"),
        ("[진입] 시총 1조↑만", {"keep": lambda t: (t.get("cap_eok") or 0) >= 10000}, "entry"),
        ("[진입] RS 90↑만", {"keep": lambda t: (t.get("rs") or 0) >= 90}, "entry"),
        ("[진입] 거래량 2배↑만", {"keep": lambda t: (t.get("vol_ratio") or 0) >= 2}, "entry"),
        ("[진입] 코스피 120일선 위 + 업종 1~10위", {"keep": lambda t: k120(t) and (t.get("sec_rank") or 99) <= 10}, "entry"),
        ("[진입] 코스피 120일선 위 + 시총 1조↑", {"keep": lambda t: k120(t) and (t.get("cap_eok") or 0) >= 10000}, "entry"),
        ("[손절] −5% 고정", {"stop": 0.05}, "exit"),
        ("[손절] −6% 고정", {"stop": 0.06}, "exit"),
        ("[청산] −8% · 3R 익절 없이 20일선 이탈까지", {"trend": True}, "exit"),
        ("[청산] −5% · 3R 익절 없이 20일선 이탈까지", {"trend": True, "stop": 0.05}, "exit"),
        ("[청산] 코스피 120일선 깨지면 전량 정리", {"bad": bad120}, "exit"),
        ("[묶음] 120일선 위에서만 사고 깨지면 정리", {"keep": k120, "bad": bad120}, "exit"),
    ]
    out_rows = []
    for nm, kw, kind in cands:
        ts = base if not kw else trades(**kw)
        o = {"name": nm, "kind": kind or "base", **summ(ts, kw.get("keep") if kind == "entry" else None)}
        out_rows.append(o)
        print(f"{nm} · n {o['n']} · R {o['avg_r']} · 옛 {o['old']['avg_r']} 최근 {o['recent']['avg_r']} · {round(time.time() - t0)}초", flush=True)
    b = out_rows[0]

    def verdict(o):
        if o is b:
            return "기준"
        if min(o["old"]["n"], o["recent"]["n"]) < 100:
            return "근거 부족(한쪽 기간 신호 100건 미만)"
        dr = [o[h]["avg_r"] - b[h]["avg_r"] for h in ("old", "recent")]
        ac = [((o[h]["account"] or {}).get("cagr_median") or -99) - ((b[h]["account"] or {}).get("cagr_median") or -99) for h in ("old", "recent")]
        dd = ((o["account"] or {}).get("max_dd_median") or -99) - ((b["account"] or {}).get("max_dd_median") or -99)
        if all(x >= 0.05 for x in dr) and all(x >= 0 for x in ac) and dd >= -5:
            return "두 기간 모두 좋아짐"
        if all(x <= -0.03 for x in dr):
            return "두 기간 모두 나빠짐"
        if any(x >= 0.05 for x in dr) and any(x < 0 for x in dr + ac):
            return "한쪽 기간만 좋아짐"
        return "차이 작음"
    for o in out_rows:
        o["verdict"] = verdict(o)
    res = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "define": run_review.__doc__.strip().split("\n")[0],
           "period": [ev[0][0]["date"], ev[-1][0]["date"]], "split": split, "signals": len(ev),
           "verdict_rule": "두 기간 모두 좋아짐 = 앞·뒤 절반 모두 평균 R +0.05↑ · 두 기간 계좌 연수익(가운데값) 지금 규칙 이상 · 전체 최대 낙폭이 5%p 넘게 나빠지지 않음",
           "limits": ["일봉 · 신호일 종가 진입 · 하루 안 순서 모름", "업종 분류는 지금 기준 · 상장폐지 종목은 업종 동행 확인 불가로 정식 신호에서 빠짐",
                      "여러 후보를 견주면 1등은 실제보다 좋게 보임 — 두 기간 모두 좋은 것만 후보로", "계좌 = 같은 날 신호 무작위 31번의 가운데값"],
           "rows": out_rows, "seconds": round(time.time() - t0)}
    (DATA / "backtest" / f"review{_sfx(years)}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    return res


def _path(rows, i, R, stop, trend=False, bad=None, ma=20):
    """신호일 종가 진입 한 거래의 날마다 가치(진입 금액 = 1, 판 돈 + 남은 물량 평가, 비용 반영)와 청산일, 본전 날.
    trend = 3R 절반 익절 없이 처음 손절 아니면 ma일선 종가 이탈. bad = {날짜: True}면 그날 종가에 전량 정리(지수 120일선 이탈)."""
    E = rows[i]["close"]; S = E * (1 - stop); T = E * (1 + R["take_r"] * stop)
    c = [r["close"] for r in rows]; cost = R.get("cost", 0.0)
    left, cash, took, be, val = 1.0, 0.0, False, None, {}
    for j in range(i + 1, len(rows)):
        r = rows[j]; d = r["date"]
        if r["low"] <= S:
            px = min(r["open"], S); cash += left * px / E * (1 - cost)
            val[d] = cash; return val, d, be
        if not trend and not took and r["high"] >= T:
            px = max(r["open"], T); cash += R["take_pct"] * px / E * (1 - cost); left -= R["take_pct"]
            took, S, be = True, E, d
        below = j >= ma and c[j] < sum(c[j - ma + 1:j + 1]) / ma
        if (below and (took or trend)) or (bad and bad.get(d)):
            cash += left * c[j] / E * (1 - cost); val[d] = cash; return val, d, be
        val[d] = cash + left * c[j] / E
    return val, None, be


def run_edge(years=10):
    """코스피보다 나은 전략 찾기 (2026-12-22 사용자 요청 — 깡토·찐쌤(채널 강의 노트)·알바트로스(블로그) 뷰를 숫자로 옮김, 비교 자료 — 매매 규칙은 고정, 바로 바꾸지 않는다).
    지금 계좌 비교(_acct_by_stop)는 판 날에만 손익을 셈해서 '쉬는 현금'이나 시장 대비를 못 본다. 여기서는 날마다 계좌 가치를 따라간다:
    계좌 = 현금 + (지수에 둔 돈) + 보유 종목 평가. 같은 10년 정식 돌파 신호, 신호일 종가 진입, 같은 날 신호는 무작위 순서 31번의 가운데값.
    종목당 크기 = 계좌 × 위험 ÷ 손절폭(한 종목 계좌의 30%까지 — 알바트로스 '확신이 있어도 30% 안팎'), 본전 전 위험 합 ≤ 한도.
    견줄 것: 코스피 들고 있기(배당 빼고 가격 지수) · 지금 규칙 · 120일선 묶음(알바트로스) · 신호등에 따라 노출 바꾸기(깡토 '권장 노출') ·
    3R 익절 없이 20일선까지(찐쌤 '맞은 걸 끝까지') · 트리거가 모이면 크게(깡토 '베이지안': 업종 1~5위 + 120일선 위면 위험 1.5배) ·
    쉬는 현금을 지수에 두기(코스피가 120일선 위일 때만) · 그 조합 ·
    전황 방식(사용자 설명: 대형주 주도장이면 대형주, 순환매장이면 돌파) — 쏠림 잣대 = 코스피 60일 수익률 − 시총 2천억↑ 종목 같은 비중 평균 60일 수익률, +5%p↑면 대형장."""
    import random
    import statistics as stt
    import sector_etf
    from common import regime_light
    t0 = time.time()
    R = B.rules()
    cand = json.loads((CACHE / f"long_cand_port{_sfx(years)}.json").read_text())["cand"]
    sig = sorted([t for t in cand if t["kind"] == "돌파"], key=lambda t: t["date"])
    have = {x["code"] for x in load_universe()["stocks"]}
    kr = sector_etf.daily("KOSPI", "코스피", 250 * 30)["rows"]
    kd = [r["date"] for r in kr]; kc = [r["close"] for r in kr]
    ma = lambda n, k: sum(kc[k - n + 1:k + 1]) / n  # noqa: E731
    above120, light = {}, {}
    for k in range(125, len(kr)):
        above120[kd[k]] = kc[k] > ma(120, k)
        light[kd[k]] = regime_light(kc[k] > ma(20, k), ma(20, k) > ma(60, k) > ma(120, k), ma(20, k) / ma(20, k - 5) - 1)
    bad120 = {d: not v for d, v in above120.items()}
    ev = []
    for t in sig:
        rr = fetch(t["code"], years)
        i = next((k for k, r in enumerate(rr) if r["date"] == t["date"]), None)
        if i is not None and i >= 60:
            ev.append((t, rr, i))
    start, split = ev[0][0]["date"], ev[len(ev) // 2][0]["date"]
    days = [d for d in kd if d >= start]
    kpx = dict(zip(kd, kc))
    paths = {}

    def trades(trend=False, bad=None, stop=None):
        key = (trend, bad is not None, stop)
        if key not in paths:
            out = []
            for t, rr, i in ev:
                val, ex, be = _path(rr, i, R, stop or R["one_r"], trend, bad)
                if ex is None and t["code"] not in have and val:   # 상장폐지 — 마지막 값에 정리
                    ex = max(val)
                out.append({"t": t, "val": val, "exit": ex, "be": be, "stop": stop or R["one_r"]})
            paths[key] = out
        return paths[key]

    def account(ts, seed, keep=None, risk_of=None, park=None):
        rnd = random.Random(seed)
        by_day = defaultdict(list)
        for x in ts:
            if keep is None or keep(x["t"]):
                by_day[x["t"]["date"]].append(x)
        cash, idx, open_, curve, expo, hk = 1.0, 0.0, [], [], [], None
        last = {}
        for n, d in enumerate(days):
            if n and idx:
                idx *= 1 + asset[hk].get(d, 0.0)
            for p in [p for p in open_ if p["x"]["exit"] == d]:
                cash += p["amt"] * p["x"]["val"][d]; open_.remove(p)
            for p in open_:
                if d in p["x"]["val"]:
                    last[id(p)] = p["x"]["val"][d]
            held = sum(p["amt"] * last.get(id(p), 1.0) for p in open_)
            eq = cash + idx + held
            risk, cr = risk_of(d) if risk_of else (0.02, 0.06)
            for x in sorted(by_day.get(d, []), key=lambda _: rnd.random()):
                if risk <= 0 or any(p["x"]["t"]["code"] == x["t"]["code"] for p in open_):
                    continue
                rk = risk * (x.get("mult") or 1.0)
                at_risk = sum(p["risk"] for p in open_ if not (p["x"]["be"] and p["x"]["be"] <= d))
                amt = min(eq * rk / x["stop"], eq * 0.30)
                if at_risk + rk > cr + 1e-9 or amt > cash + idx + 1e-9:
                    continue
                if amt > cash:
                    idx -= amt - cash; cash = 0.0
                else:
                    cash -= amt
                p = {"x": x, "amt": amt, "risk": rk}; open_.append(p); last[id(p)] = 1.0
            k = park(d) if park else None
            if k:
                idx += cash; cash = 0.0; hk = k
            elif idx:
                cash += idx; idx = 0.0; hk = None
            held = sum(p["amt"] * last.get(id(p), 1.0) for p in open_)
            eq = cash + idx + held
            curve.append(eq); expo.append((held + idx) / eq)
        return curve, expo

    def stats(curve, lo=None, hi=None):
        ix = [k for k, d in enumerate(days) if (lo is None or d >= lo) and (hi is None or d < hi)]
        seg = [curve[k] for k in ix]
        yrs = (datetime.strptime(days[ix[-1]], "%Y%m%d") - datetime.strptime(days[ix[0]], "%Y%m%d")).days / 365.25
        pk, mdd = seg[0], 0.0
        for v in seg:
            pk = max(pk, v); mdd = min(mdd, v / pk - 1)
        return round(((seg[-1] / seg[0]) ** (1 / yrs) - 1) * 100, 1), round(mdd * 100, 1)

    def yearly(curve):
        out, prev = {}, None
        for k, d in enumerate(days):
            y = d[:4]
            if prev and prev[0] != y:
                out[prev[0]] = prev[1]
            prev = (y, curve[k])
        out[prev[0]] = curve[-1]
        ys = sorted(out); res = {}; base = curve[0]
        for y in ys:
            res[y] = round((out[y] / base - 1) * 100, 1); base = out[y]
        return res

    kos = [kpx[d] / kpx[days[0]] for d in days]
    kos120 = [1.0]
    for n in range(1, len(days)):
        kos120.append(kos120[-1] * (kpx[days[n]] / kpx[days[n - 1]] if above120.get(days[n - 1]) else 1.0))
    k120 = lambda t: above120.get(t["date"], False)  # noqa: E731
    expo_k = {"green": (0.025, 0.12), "yellow": (0.02, 0.06), "red": (0.0, 0.0)}
    expo_k1 = {"green": (0.025, 0.12), "yellow": (0.02, 0.06), "red": (0.01, 0.02)}
    kexpo = lambda tbl: (lambda d: tbl[light.get(d, "red")])  # noqa: E731
    park120 = lambda d: "idx" if above120.get(d) else None  # noqa: E731
    asset = {"idx": {days[n]: kpx[days[n]] / kpx[days[n - 1]] - 1 for n in range(1, len(days))}}
    # ── 전황 방식: 대형주 주도장 vs 순환매장 (2026-12-22 사용자 설명) ──
    # 쏠림 잣대 = 코스피 60일 수익률 − 시총 2천억↑ 종목 동일 비중 평균의 60일 수익률(%p). 크면 큰 종목이 시장을 끄는 장.
    # 대형 주도주 바구니 = 그날 시총 상위 30 가운데 60일 수익률 상위 5(코스피보다 강한 것만), 5거래일마다 다시 고름, 같은 비중.
    data, shares, _ = _load(years, None, True)
    dset = set(days)
    px = {}
    for s_, rr in data:
        px[s_["code"]] = {r["date"]: r["close"] for r in rr if r["close"]}
    ew, prevd = {}, None
    allk = [d for d in kd if d >= days[0] or d >= kd[max(0, kd.index(days[0]) - 70)]]
    for n in range(1, len(allk)):
        a, b = allk[n - 1], allk[n]; rs_ = []
        for c_, m in px.items():
            if a in m and b in m and shares.get(c_) and m[a] * shares[c_] >= 2e11:
                rs_.append(max(-0.3, min(0.3, m[b] / m[a] - 1)))
        ew[b] = sum(rs_) / len(rs_) if rs_ else 0.0
    ewi, v = {}, 1.0
    for d in allk[1:]:
        v *= 1 + ew[d]; ewi[d] = v
    ewk = [d for d in allk if d in ewi]
    spread = {}
    for n in range(60, len(ewk)):
        d, d0 = ewk[n], ewk[n - 60]
        spread[d] = ((kpx[d] / kpx[d0] - 1) - (ewi[d] / ewi[d0] - 1)) * 100
    lead_ret, basket, picks = {}, [], {}
    for n, d in enumerate(days):
        if n and basket:
            rr_ = [px[c_][d] / px[c_][days[n - 1]] - 1 for c_ in basket if d in px[c_] and days[n - 1] in px[c_]]
            lead_ret[d] = sum(rr_) / len(basket) if rr_ else 0.0
        if n % 5 == 0 and n >= 60:
            d0 = days[n - 60]
            caps = sorted(((px[c_][d] * shares[c_], c_) for c_ in px if d in px[c_] and shares.get(c_)), reverse=True)[:30]
            k60 = kpx[d] / kpx[d0] - 1
            mom = sorted(((px[c_][d] / px[c_][d0] - 1, c_) for _, c_ in caps if d0 in px[c_]), reverse=True)
            basket = [c_ for m_, c_ in mom[:5] if m_ > k60]
            picks[d] = basket
    asset["lead"] = lead_ret
    reg = lambda d, th: "weak" if not above120.get(d) else "big" if spread.get(d, 0) >= th else "rot"  # noqa: E731

    def mult(ts):       # 트리거가 모이면 위험 1.5배 (업종 1~5위 + 코스피 120일선 위)
        return [{**x, "mult": 1.5 if (x["t"].get("sec_rank") or 99) <= 5 and k120(x["t"]) else 1.0} for x in ts]
    cands = [
        ("지금 규칙", lambda: trades(), {}),
        ("① 120일선 묶음(위에서만 사고 깨지면 정리) — 알바트로스", lambda: trades(bad=bad120), {"keep": k120}),
        ("② 신호등 노출(초록 2.5%·12% / 노랑 지금 / 빨강 쉼) — 깡토", lambda: trades(), {"risk_of": kexpo(expo_k)}),
        ("②' 신호등 노출(빨강 1%·2%)", lambda: trades(), {"risk_of": kexpo(expo_k1)}),
        ("③ 3R 익절 없이 20일선까지 — 찐쌤", lambda: trades(trend=True), {}),
        ("④ 쉬는 현금을 지수에(120일선 위일 때만)", lambda: trades(), {"park": park120}),
        ("①+③ 120일선 묶음 + 20일선까지", lambda: trades(trend=True, bad=bad120), {"keep": k120}),
        ("①+④ 120일선 묶음 + 현금 지수", lambda: trades(bad=bad120), {"keep": k120, "park": park120}),
        ("①+②+④", lambda: trades(bad=bad120), {"keep": k120, "risk_of": kexpo(expo_k), "park": park120}),
        ("①+③+④", lambda: trades(trend=True, bad=bad120), {"keep": k120, "park": park120}),
        ("①+②+③+④", lambda: trades(trend=True, bad=bad120), {"keep": k120, "risk_of": kexpo(expo_k), "park": park120}),
        ("①+④ + 트리거 모이면 1.5배 — 깡토 '베이지안'", lambda: mult(trades(bad=bad120)), {"keep": k120, "park": park120}),
        ("① 크기 1.5배(위험 3% · 한도 9% — 한 종목 30% 상한에 걸려 2배도 같음)", lambda: trades(bad=bad120), {"keep": k120, "risk_of": lambda d: (0.03, 0.09)}),
        ("⑤ 대형 주도주 바구니만(120일선 위일 때)", lambda: [], {"park": lambda d: "lead" if above120.get(d) else None}),
        ("⑥ 전황: 대형장 = 지수 · 순환장 = 돌파(대형장엔 새 돌파 안 삼)", lambda: trades(bad=bad120), {"keep": lambda t: reg(t["date"], 5) == "rot", "park": lambda d: "idx" if reg(d, 5) == "big" else None}),
        ("⑦ 전황: 대형장 = 주도주 바구니 · 순환장 = 돌파", lambda: trades(bad=bad120), {"keep": lambda t: reg(t["date"], 5) == "rot", "park": lambda d: "lead" if reg(d, 5) == "big" else None}),
        ("⑧ 돌파는 늘(①) + 대형장일 때만 남는 돈을 지수에", lambda: trades(bad=bad120), {"keep": k120, "park": lambda d: "idx" if reg(d, 5) == "big" else None}),
        ("⑨ 돌파는 늘(①) + 대형장일 때만 남는 돈을 주도주 바구니에", lambda: trades(bad=bad120), {"keep": k120, "park": lambda d: "lead" if reg(d, 5) == "big" else None}),
        ("⑨' 같은데 쏠림 잣대 +3%p", lambda: trades(bad=bad120), {"keep": k120, "park": lambda d: "lead" if reg(d, 3) == "big" else None}),
        ("⑨'' 같은데 쏠림 잣대 +10%p", lambda: trades(bad=bad120), {"keep": k120, "park": lambda d: "lead" if reg(d, 10) == "big" else None}),
        ("⑩ 돌파는 늘(①) + 남는 돈은 늘 주도주 바구니에(120일선 위)", lambda: trades(bad=bad120), {"keep": k120, "park": lambda d: "lead" if above120.get(d) else None}),
    ]
    rows_out = [{"name": "코스피 들고 있기(가격 지수)", "cagr": stats(kos)[0], "mdd": stats(kos)[1], "old": stats(kos, None, split), "recent": stats(kos, split),
                 "yearly": yearly(kos), "expo": 100.0},
                {"name": "코스피를 120일선 위에서만 들기", "cagr": stats(kos120)[0], "mdd": stats(kos120)[1], "old": stats(kos120, None, split), "recent": stats(kos120, split),
                 "yearly": yearly(kos120), "expo": round(100 * sum(1 for d in days if above120.get(d)) / len(days), 1)}]
    for nm, mk, kw in cands:
        ts = mk()
        runs = []
        for s in range(31):
            cv, ex = account(ts, s, **kw)
            runs.append((stats(cv)[0], cv, ex))
        runs.sort(key=lambda x: x[0])
        cagr, cv, ex = runs[15]
        o = {"name": nm, "cagr": cagr, "cagr_range": [runs[0][0], runs[-1][0]], "mdd": stats(cv)[1], "old": stats(cv, None, split), "recent": stats(cv, split),
             "yearly": yearly(cv), "expo": round(100 * stt.mean(ex), 1)}
        ky = rows_out[0]["yearly"]
        o["beat_years"] = f"{sum(1 for y in o['yearly'] if o['yearly'][y] > ky.get(y, 0))}/{len(o['yearly'])}"
        rows_out.append(o)
        print(f"{nm}: 연 {cagr}% ({runs[0][0]}~{runs[-1][0]}) · 낙폭 {o['mdd']}% · 옛 {o['old']} · 최근 {o['recent']} · 노출 {o['expo']}% · 코스피보다 나은 해 {o['beat_years']} · {round(time.time() - t0)}초", flush=True)
    res = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "define": run_edge.__doc__.strip(), "period": [days[0], days[-1]], "split": split, "signals": len(ev),
           "limits": ["코스피는 가격 지수(배당 약 연 1.5~2% 빠짐) — 지수에 둔 돈도 같은 값이라 서로는 공정, 실제 ETF는 배당만큼 더 좋음", "현금 이자 0 · 체결 미끄러짐 0 · 지수 사고팔기 비용 0",
                      "일봉 · 신호일 종가 진입 · 업종 분류는 지금 기준", "여러 조합을 견주면 1등은 실제보다 좋게 보임 — 옛·최근 두 기간을 함께 볼 것",
                      "깡토·찐쌤 뷰는 채널에 올라온 강의 노트(2차 자료), 알바트로스는 블로그(2차 자료) — 숫자(위험 2.5%, 1.5배 등)는 Claude가 정한 가정"],
           "rows": rows_out, "regime_share": {k: round(100 * sum(1 for d in days if reg(d, 5) == k) / len(days), 1) for k in ("big", "rot", "weak")},
           "regime_now": {"date": days[-1], "spread60": round(spread.get(days[-1], 0), 1), "regime": reg(days[-1], 5), "basket": picks[max(picks)] if picks else []},
           "spread_series": [[d, round(spread[d], 1)] for d in days[-260:] if d in spread], "seconds": round(time.time() - t0)}
    (DATA / "backtest" / f"long_edge{_sfx(years)}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    return res


def run_pyr_trig(years=10):
    """불타기 계기 견주기 (2026-12-10 사용자 요청 — '보유 종목에 더 살 조건이 채워지면 알림'을 만들기 전 시험, 비교 자료 — 매매 규칙을 바꾸지 않는다).
    책 Ch.04가 든 여덟 계기를 지금 도구로 옮겨, 10년 정식 돌파 신호로 산 거래의 보유 기간에 그 계기가 뜬 날 종가에 '더 산 물량만' 따로 성적을 매긴다.
    공통 조건: 수익 중(종가 > 처음 매수가) · 계기 사이 5거래일 이상 · 한 거래에 최대 3번. 더 산 물량의 1R = 그 매수가의 8%.
    ind = 그 물량을 지금 규칙 그대로 따로 굴림(−8% · 3R 절반 · 20일선) / tied = 손절 −8%, 처음 물량이 다 팔릴 때 함께 팖. 비용 왕복 0.23%.
    대조군 = 수익 중인 아무 보유일에 더 삼. 계좌 = 처음 물량의 30%씩 더 삼(종목당 위험 2% · 동시 위험 6% · 무작위 31번 가운데값)."""
    import statistics as stt
    import sector_etf
    t0 = time.time()
    R = B.rules()
    cand = json.loads((CACHE / f"long_cand_port{_sfx(years)}.json").read_text())["cand"]
    sig = sorted([t for t in cand if t["kind"] == "돌파"], key=lambda t: t["date"])
    formal = {(t["code"], t["date"]) for t in sig}
    have = {x["code"] for x in load_universe()["stocks"]}
    kr = sector_etf.daily("KOSPI", "코스피", 250 * 12)["rows"]
    kc = [r["close"] for r in kr]
    k120 = {kr[k]["date"]: kc[k] > sum(kc[k - 119:k + 1]) / 120 for k in range(119, len(kr))}
    NAMES = ["① 정식 신호 다시 뜸", "① 새 쉬는 구간 돌파(거래량·업종 조건 없음)", "② 52주 신고가(종가)", "② 60일 신고가(종가)", "③ 최대 매물대 돌파", "③ 최대 매물대 돌파 + 거래량 1.5배",
             "④ 20일선 지지 뒤 양봉", "⑤ 양봉 + 거래량 1.5배", "⑤ 양봉 + 거래량 3배", "⑥ ATR 0.5배씩 오름", "⑦ ATR 1배씩 오름", "⑧ 1R씩 오름(1R·2R·3R)", "대조군: 수익 중 아무 날"]
    lots = {n: [] for n in NAMES}      # 계기별 더 산 물량
    alld = {n: 0 for n in NAMES}       # 간격 제한 없이 계기가 뜬 날 수(알림 빈도)
    ev, hold_days = [], 0
    for t in sig:
        rows = fetch(t["code"], years)
        i = next((k for k, r in enumerate(rows) if r["date"] == t["date"]), None)
        if i is None or i < 260:
            continue
        base = B.simulate(rows, i, R)
        if t["code"] not in have and not base["exit"]:
            base["exit"] = rows[-1]["date"]
        end = next((k for k, r in enumerate(rows) if r["date"] == base["exit"]), None) if base["exit"] else None
        E = rows[i]["close"]; unit = E * R["one_r"]
        if end is not None:
            r = rows[end]
            end_px = min(r["open"], E if base["took"] else E - unit) if base["how"] in ("손절", "본전 청산") else r["close"]
        else:
            end_px = rows[-1]["close"]
        last = (end if end is not None else len(rows)) - 1          # 계기를 볼 마지막 날(파는 날은 뺌)
        c = [r["close"] for r in rows]; h = [r["high"] for r in rows]; lo = [r["low"] for r in rows]; v = [r["volume"] for r in rows]; o = [r["open"] for r in rows]
        atr = sum(max(h[k] - lo[k], abs(h[k] - c[k - 1]), abs(lo[k] - c[k - 1])) for k in range(i - 19, i + 1)) / 20
        step = {"⑥ ATR 0.5배씩 오름": 0.5 * atr, "⑦ ATR 1배씩 오름": atr, "⑧ 1R씩 오름(1R·2R·3R)": unit}
        nxt = {n: 1 for n in step}
        took_i = next((k for k, r in enumerate(rows) if r["date"] == base["be"]), None) if base["be"] else None
        mine = {n: [] for n in NAMES}
        for j in range(i + 1, last + 1):
            hold_days += 1
            if c[j] <= E:
                for n in step:      # 가격 계단은 닿은 날 종가가 본전 아래여도 '닿았다'로 치고 넘어감
                    while h[j] >= E + nxt[n] * step[n]:
                        nxt[n] += 1
                continue
            v50 = sum(v[j - 50:j]) / 50 or 1
            up = c[j] > o[j] and c[j] > c[j - 1]
            hit = {"대조군: 수익 중 아무 날": True}
            hit["① 정식 신호 다시 뜸"] = (t["code"], rows[j]["date"]) in formal
            if up and c[j] > max(h[j - 5:j]):
                b_ = S.analyze(rows[max(0, j - 400):j])
                bs = b_.get("base")
                hit["① 새 쉬는 구간 돌파(거래량·업종 조건 없음)"] = bool(bs and b_.get("setups") and bs["base_start"] > t["date"] and c[j - 1] <= bs["pivot"] < c[j])
            hit["② 52주 신고가(종가)"] = c[j] > max(h[j - 250:j])
            hit["② 60일 신고가(종가)"] = c[j] > max(h[j - 60:j])
            z = S.max_zone(rows[:j])
            zc = bool(z and c[j - 1] <= z["top"] < c[j])
            hit["③ 최대 매물대 돌파"] = zc
            hit["③ 최대 매물대 돌파 + 거래량 1.5배"] = zc and v[j] >= 1.5 * v50
            ma20 = sum(c[j - 19:j + 1]) / 20
            hit["④ 20일선 지지 뒤 양봉"] = up and min(lo[j - 2:j + 1]) <= ma20 * 1.02 and c[j] > ma20 and c[j] > h[j - 1]
            hit["⑤ 양봉 + 거래량 1.5배"] = up and v[j] >= 1.5 * v50
            hit["⑤ 양봉 + 거래량 3배"] = up and v[j] >= 3 * v50
            for n in step:
                hit[n] = h[j] >= E + nxt[n] * step[n]
                while h[j] >= E + nxt[n] * step[n]:
                    nxt[n] += 1
            for n in NAMES:
                if not hit.get(n):
                    continue
                alld[n] += 1
                if len(mine[n]) >= 3 or (mine[n] and j - mine[n][-1] < 5):
                    continue
                mine[n].append(j)
                ind = B.simulate(rows, j, R)
                tr, _ = _lot_tied(rows, j, end, end_px, R)
                lots[n].append({"code": t["code"], "date": rows[j]["date"], "base_date": t["date"], "r": ind["r"], "tied": tr, "nth": len(mine[n]), "day": j - i,
                                "after_take": bool(took_i is not None and j >= took_i), "k120": bool(k120.get(rows[j]["date"])), "lead": (t.get("sec_rank") or 99) <= 5,
                                "gain_pct": round((c[j] / E - 1) * 100, 1)})
        ev.append((t, rows, i, base, mine))
    split = ev[len(ev) // 2][0]["date"]
    months = hold_days / 21

    def summ(ls, key="r"):
        if not ls:
            return {"n": 0}
        st = B.stats([{"r": x[key], "exit": x["date"], "took": False, "days": 0} for x in ls])
        return {"n": len(ls), "avg_r": st.get("avg_r"), "win_rate": st.get("win_rate"), "profit_factor": st.get("profit_factor")}

    def row(n):
        ls = lots[n]
        o_ = {"name": n, **summ(ls), "tied": summ(ls, "tied"), "first_half": summ([x for x in ls if x["base_date"] < split]).get("avg_r"), "second_half": summ([x for x in ls if x["base_date"] >= split]).get("avg_r"),
              "first_only": summ([x for x in ls if x["nth"] == 1]), "trades_with_trigger_pct": round(len({(x["code"], x["base_date"]) for x in ls}) / len(ev) * 100, 1),
              "trigger_days_per_holding_month": round(alld[n] / months, 2), "lots_per_holding_month": round(len(ls) / months, 2),
              "median_day_after_entry": stt.median(x["day"] for x in ls) if ls else None, "median_gain_pct_at_add": stt.median(x["gain_pct"] for x in ls) if ls else None,
              "before_3r": summ([x for x in ls if not x["after_take"]]), "after_3r": summ([x for x in ls if x["after_take"]]),
              "kospi_above_120": summ([x for x in ls if x["k120"]]), "kospi_below_120": summ([x for x in ls if not x["k120"]]),
              "lead_sector": summ([x for x in ls if x["lead"]]), "other_sector": summ([x for x in ls if not x["lead"]]),
              "k120_and_lead": summ([x for x in ls if x["k120"] and x["lead"]])}
        return o_
    table = [row(n) for n in NAMES]

    # 계좌 전체: 처음 물량은 지금 규칙 그대로, 계기가 뜬 날 현금이 남아 있으면 처음 물량의 30%를 더 삼(그 물량 손절 −8%, 처음 물량이 다 팔릴 때 함께 팖).
    def acct_once(parents, seed, risk=0.02, cr_max=0.06, add=0.3):
        by_day, add_day = defaultdict(list), defaultdict(list)
        for p_ in parents:
            by_day[p_["date"]].append(p_)
            for l_ in p_["lots"]:
                add_day[l_["date"]].append((p_, l_))
        alld = sorted(set(by_day) | set(add_day) | {p_["exit"] for p_ in parents} | {l_["exit"] for p_ in parents for l_ in p_["lots"]})
        rnd = __import__("random").Random(seed)
        eq, peak, mdd, open_, taken, added, add_skip = 1.0, 1.0, 0.0, [], 0, 0, 0
        used = lambda d: sum(x["size"] * (0.5 if x.get("be") and x["be"] <= d else 1.0) for x in open_)  # noqa: E731
        for d in alld:
            for x in [x for x in open_ if x["exit"] <= d]:
                eq += x["r"] * x["amt"]; open_.remove(x)
            peak = max(peak, eq); mdd = min(mdd, eq / peak - 1)
            for p_, l_ in add_day.get(d, []):
                par = next((x for x in open_ if x.get("pid") == id(p_)), None)
                if par is None:
                    continue
                size = add * par["size"] * l_["px"]
                if used(d) + size > 1.0 + 1e-9:
                    add_skip += 1
                    continue
                open_.append({"r": l_["r"], "exit": l_["exit"], "amt": add * par["amt"] * l_["px"], "size": size, "lot": True}); added += 1
            for t in sorted(by_day.get(d, []), key=lambda t: rnd.random()):
                if any(x.get("code") == t["code"] for x in open_ if not x.get("lot")):
                    continue
                size = risk / R["one_r"]
                at_risk = sum(1 for x in open_ if not x.get("lot") and not (x["be"] and x["be"] <= d))
                if (at_risk + 1) * risk > cr_max + 1e-9 or used(d) + size > 1.0 + 1e-9:
                    continue
                open_.append({"r": t["r"], "exit": t["exit"], "be": t["be"], "code": t["code"], "amt": risk * eq, "size": size, "pid": id(t)}); taken += 1
        yrs = max(0.5, (datetime.strptime(alld[-1], "%Y%m%d") - datetime.strptime(alld[0], "%Y%m%d")).days / 365)
        return {"taken": taken, "added": added, "add_skipped_no_cash": add_skip, "cagr_pct": round((eq ** (1 / yrs) - 1) * 100, 1), "max_dd_pct": round(mdd * 100, 1)}

    def parents(n, only=None):
        ps = []
        for t, rows, i, base, mine in ev:
            if not base["exit"]:
                continue
            E = rows[i]["close"]
            end = next(k for k, r in enumerate(rows) if r["date"] == base["exit"])
            r_ = rows[end]
            end_px = min(r_["open"], E if base["took"] else E - E * R["one_r"]) if base["how"] in ("손절", "본전 청산") else r_["close"]
            ls = []
            for j in (mine[n] if n else []):
                if only and not only(t, rows[j]["date"]):
                    continue
                lr, k = _lot_tied(rows, j, end, end_px, R)
                ls.append({"date": rows[j]["date"], "r": lr, "exit": rows[k]["date"] if k is not None else rows[-1]["date"], "px": rows[j]["close"] / E, "j": j})
            ps.append({"code": t["code"], "date": t["date"], "r": base["r"], "exit": base["exit"], "be": base["be"], "lots": ls, "rows": rows, "i": i})
        return ps

    def acct(n, only=None):
        ps = parents(n, only)
        rr = sorted((acct_once(ps, k) for k in range(31)), key=lambda x: x["cagr_pct"])
        comb = [p_["r"] + sum(0.3 * l_["px"] * l_["r"] for l_ in p_["lots"]) for p_ in ps]       # 한 거래로 묶은 성적(처음 위험 단위)
        gain, loss = sum(x for x in comb if x > 0), -sum(x for x in comb if x < 0)
        return {"per_trade_avg_r": round(sum(comb) / len(comb), 2), "per_trade_pf": round(gain / loss, 2), "worst_r": round(min(comb), 2), "loss_over_1r_pct": round(sum(1 for x in comb if x < -1.1) / len(comb) * 100, 1),
                "cagr_min": rr[0]["cagr_pct"], "cagr_median": rr[15]["cagr_pct"], "cagr_max": rr[-1]["cagr_pct"], "max_dd_median": sorted(x["max_dd_pct"] for x in rr)[15],
                "added_median": sorted(x["added"] for x in rr)[15], "add_skipped_no_cash_median": sorted(x["add_skipped_no_cash"] for x in rr)[15], "taken_median": sorted(x["taken"] for x in rr)[15]}

    def raise_stop(n):      # 책의 방식: 더 살 때마다 전체 손실이 처음 위험(−1R)을 넘지 않게 손절가를 올림 — 거래당 성적만
        rs_ = []
        for p_ in parents(n):
            sim = _sim_ev(p_["rows"], p_["i"], R, at={l_["j"] for l_ in p_["lots"]}, max_adds=3, stop_mode="risk1", after_take=True)
            rs_.append(sim["r"])
        gain, loss = sum(x for x in rs_ if x > 0), -sum(x for x in rs_ if x < 0)
        return {"per_trade_avg_r": round(sum(rs_) / len(rs_), 2), "per_trade_pf": round(gain / loss, 2), "worst_r": min(rs_), "loss_over_1r_pct": round(sum(1 for x in rs_ if x < -1.1) / len(rs_) * 100, 1),
                "win_rate": round(sum(1 for x in rs_ if x > 0) / len(rs_) * 100, 1)}
    both = lambda t, d: bool(k120.get(d)) and (t.get("sec_rank") or 99) <= 5  # noqa: E731
    account = [{"name": "지금 규칙(더 사지 않음)", **acct(None)}]
    for n in NAMES:
        if lots[n]:
            account.append({"name": n, "own_stop_8pct": acct(n), "own_stop_kospi120_only": acct(n, lambda t, d: bool(k120.get(d))), "own_stop_k120_and_lead_only": acct(n, both), "raise_stop_risk1_per_trade": raise_stop(n)})
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "define": run_pyr_trig.__doc__.strip(), "base_trades": len(ev), "period": [ev[0][0]["date"], ev[-1][0]["date"]], "split": split,
           "holding_days": hold_days, "base_avg_r": B.stats([e[3] for e in ev]).get("avg_r"),
           "limits": ["일봉만 — 실제 알림은 장중에 오지만 여기서는 계기가 뜬 날 종가에 산 것으로 봄(가격 계단 ⑥⑦⑧도 닿은 날 종가)", "같은 종목·겹치는 기간의 물량이 많아 건수만큼 독립적인 표본이 아님",
                      "계기를 13개 견줘 우연히 좋아 보이는 것이 섞일 수 있음 — 앞·뒤 절반이 같은 방향인 것만 믿을 것", "계좌 계산: 더 산 물량은 그날 현금이 남을 때만 사고(새 종목보다 먼저), 그 위험은 동시 위험 6% 계산에 넣지 않음",
                      "책의 '확실하게 추세가 강한 종목만'은 숫자로 옮기지 못해 코스피 120일선·주도 업종(신호일 업종 1~5위)으로 대신함"],
           "triggers": table, "account": account}
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / f"long_pyr_trig{_sfx(years)}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"base_trades": len(ev), "base_avg_r": out["base_avg_r"], "triggers": [{k: x.get(k) for k in ("name", "n", "avg_r", "win_rate", "first_half", "second_half", "trades_with_trigger_pct")} for x in table]}


def run_supply(years=10, flow_years=5):
    """연속 수급 × RS 교집합 시험 (2026-12-10 사용자 요청, 비교 자료 — 매매 규칙을 바꾸지 않는다. 화면에 '외국인·기관 연속 순매수 + RS 상위' 목록을 만들기 전에 통하는지 확인).
    수급 = 네이버 투자자별 매매동향(외국인·기관 순매수 수량, 장 마감 확정치). 신호일 '전날'까지의 값만 쓴다(당일 수급은 장이 끝나야 나옴).
    ① 정식 돌파 신호를 신호 전 수급으로 나눠 지금 매도 규칙 성적(R) 비교: 외+기 연속 순매수 일수 · 최근 5일 중 순매수 일수 · 10일 누적 순매수 ÷ 시총 · 누가 샀나(외국인/기관) · RS 90↑ · 코스피 120일선.
    ② 목록 자체의 성적: 날마다 '연속 순매수 + RS 상위'에 든 종목의 그 뒤 5·20·60일 수익률을 같은 날 대상 평균과 비교(목록에 처음 든 날만 따로).
    대상 = 지금 시총 2천억↑ 종목(상장폐지·작아진 종목 없음 → 생존 편향). 비용은 ①에만 반영."""
    import statistics as stt
    import flow_osc as FO
    import sector_etf
    t0 = time.time()
    uni = [s_ for s_ in load_universe()["stocks"] if not B.is_etf(s_["name"]) and s_.get("market") in ("KOSPI", "KOSDAQ") and s_["market_cap_eok"] >= S.RULES["min_mcap_eok"]]
    days_need = int(250 * flow_years) + 120

    def one(s_):
        rows = fetch(s_["code"], years)
        if len(rows) < 300:
            return None
        path = CACHE / "flows_long" / f"{s_['code']}.json"
        fl = None
        if path.exists():
            d = json.loads(path.read_text())
            if d.get("days", 0) >= days_need:
                fl = d["rows"]
        if fl is None:
            fl = sorted(FO.fetch_trend(s_["code"], days_need), key=lambda r: r["d"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"day": datetime.now(KST).strftime("%Y%m%d"), "days": days_need, "rows": fl}))
        sh = s_["market_cap_eok"] * 1e8 / rows[-1]["close"]
        adj = {r["date"]: r["close"] for r in rows}
        F = {}                                             # 날짜 → (외국인 순매수 ÷ 시총, 기관 순매수 ÷ 시총)  [액면분할 보정: 그때 수량 × 그때 종가 ÷ (지금 주식 수 × 수정 종가)]
        for r in fl:
            a = adj.get(r["d"])
            if a and r["c"]:
                k = (r["c"] / a) / sh
                F[r["d"]] = (r["f"] * k, r["i"] * k)
        return s_, rows, F
    with ThreadPoolExecutor(6) as ex:
        data = [x for x in ex.map(one, uni) if x and len(x[2]) > 300]
    print(f"수급 있는 종목 {len(data)} · {round(time.time() - t0)}초", flush=True)
    kb = sector_etf.daily("KOSPI", "코스피", 250 * 12)["rows"]
    kd = [r["date"] for r in kb]; kc = [r["close"] for r in kb]
    k120 = {kd[i]: kc[i] > sum(kc[i - 119:i + 1]) / 120 for i in range(119, len(kd))}

    def feat(F, dates, j):
        """dates[j] = 신호일. 전날(j-1)까지의 수급 특징."""
        if j < 21 or any(dates[k] not in F for k in range(j - 20, j)):
            return None
        fi = [F[dates[k]] for k in range(j - 20, j)]            # 오래된 → 최근(전날)
        tot = [a + b for a, b in fi]
        run = lambda xs: next((n for n, x in enumerate(reversed(xs)) if x <= 0), len(xs))  # noqa: E731
        return {"run": run(tot), "run_f": run([a for a, _ in fi]), "run_i": run([b for _, b in fi]), "pos5": sum(1 for x in tot[-5:] if x > 0),
                "sum10": sum(tot[-10:]) * 100, "f10": sum(a for a, _ in fi[-10:]) * 100, "i10": sum(b for _, b in fi[-10:]) * 100, "sum20": sum(tot) * 100}
    # ① 돌파 신호
    cand = json.loads((CACHE / f"long_cand_port{_sfx(years)}.json").read_text())["cand"]
    by_code = {s_["code"]: (rows, F) for s_, rows, F in data}
    ev = []
    for t in cand:
        if t["kind"] != "돌파" or not t["exit"] or t["code"] not in by_code:
            continue
        rows, F = by_code[t["code"]]
        dates = [r["date"] for r in rows]
        j = next((k for k, d in enumerate(dates) if d == t["date"]), None)
        f = feat(F, dates, j) if j else None
        if f:
            ev.append({**t, **f, "took": bool(t["be"]), "days": 0, "k120": k120.get(t["date"])})
    ev.sort(key=lambda t: t["date"])
    split = ev[len(ev) // 2]["date"]
    st = lambda g: ({**{k: B.stats(g).get(k) for k in ("n", "win_rate", "avg_r", "profit_factor")}, "first_half": B.stats([t for t in g if t["date"] < split]).get("avg_r"),  # noqa: E731
                     "second_half": B.stats([t for t in g if t["date"] >= split]).get("avg_r")} if g else {"n": 0})
    q = sorted(t["sum10"] for t in ev)
    cut = [q[len(q) * k // 5] for k in range(1, 5)]
    qb = lambda x: sum(1 for c_ in cut if x >= c_)  # noqa: E731
    G = {"전체": lambda t: True}
    p1 = {"전체": st(ev),
          "외+기 연속 순매수 일수": {nm: st([t for t in ev if f(t)]) for nm, f in (("0일(전날 순매도)", lambda t: t["run"] == 0), ("1~2일", lambda t: 1 <= t["run"] <= 2), ("3~4일", lambda t: 3 <= t["run"] <= 4), ("5일 이상", lambda t: t["run"] >= 5))},
          "외국인 연속 순매수 일수": {nm: st([t for t in ev if f(t)]) for nm, f in (("0일", lambda t: t["run_f"] == 0), ("1~2일", lambda t: 1 <= t["run_f"] <= 2), ("3~4일", lambda t: 3 <= t["run_f"] <= 4), ("5일 이상", lambda t: t["run_f"] >= 5))},
          "기관 연속 순매수 일수": {nm: st([t for t in ev if f(t)]) for nm, f in (("0일", lambda t: t["run_i"] == 0), ("1~2일", lambda t: 1 <= t["run_i"] <= 2), ("3~4일", lambda t: 3 <= t["run_i"] <= 4), ("5일 이상", lambda t: t["run_i"] >= 5))},
          "최근 5일 중 외+기 순매수한 날": {nm: st([t for t in ev if f(t)]) for nm, f in (("0~1일", lambda t: t["pos5"] <= 1), ("2~3일", lambda t: 2 <= t["pos5"] <= 3), ("4~5일", lambda t: t["pos5"] >= 4))},
          "10일 누적 순매수 ÷ 시총 (5등분, 낮은 → 높은)": {f"{k + 1}분위": {**st([t for t in ev if qb(t["sum10"]) == k]), "range_pct": [round(min(t["sum10"] for t in ev if qb(t["sum10"]) == k), 2), round(max(t["sum10"] for t in ev if qb(t["sum10"]) == k), 2)]} for k in range(5)},
          "10일 누적으로 본 매수 주체": {nm: st([t for t in ev if f(t)]) for nm, f in (("외국인·기관 둘 다 순매수", lambda t: t["f10"] > 0 and t["i10"] > 0), ("외국인만", lambda t: t["f10"] > 0 and t["i10"] <= 0),
                                                                                      ("기관만", lambda t: t["f10"] <= 0 and t["i10"] > 0), ("둘 다 순매도", lambda t: t["f10"] <= 0 and t["i10"] <= 0))},
          "RS 90↑ × 수급(10일 누적 외+기)": {nm: st([t for t in ev if f(t)]) for nm, f in (("RS 90↑ + 순매수", lambda t: (t["rs"] or 0) >= 90 and t["sum10"] > 0), ("RS 90↑ + 순매도", lambda t: (t["rs"] or 0) >= 90 and t["sum10"] <= 0),
                                                                                           ("RS 90 미만 + 순매수", lambda t: (t["rs"] or 0) < 90 and t["sum10"] > 0), ("RS 90 미만 + 순매도", lambda t: (t["rs"] or 0) < 90 and t["sum10"] <= 0))},
          "RS 90↑ × 연속 3일 이상": {nm: st([t for t in ev if f(t)]) for nm, f in (("RS 90↑ + 연속 3일↑", lambda t: (t["rs"] or 0) >= 90 and t["run"] >= 3), ("RS 90↑ + 그 밖", lambda t: (t["rs"] or 0) >= 90 and t["run"] < 3),
                                                                                    ("RS 90 미만 + 연속 3일↑", lambda t: (t["rs"] or 0) < 90 and t["run"] >= 3), ("RS 90 미만 + 그 밖", lambda t: (t["rs"] or 0) < 90 and t["run"] < 3))},
          "코스피 120일선 × 수급(10일 누적)": {nm: st([t for t in ev if f(t)]) for nm, f in (("120일선 위 + 순매수", lambda t: t["k120"] and t["sum10"] > 0), ("120일선 위 + 순매도", lambda t: t["k120"] and t["sum10"] <= 0),
                                                                                              ("120일선 아래 + 순매수", lambda t: t["k120"] is False and t["sum10"] > 0), ("120일선 아래 + 순매도", lambda t: t["k120"] is False and t["sum10"] <= 0))}}
    # ② 목록 자체: 날마다 조건에 든 종목의 그 뒤 수익률
    H = (5, 20, 60)
    alld = sorted({d for _, rows, F in data for d in F})
    first_day = alld[260] if len(alld) > 300 else alld[0]
    rsraw = defaultdict(dict)
    pos = {}
    for s_, rows, F in data:
        c = [r["close"] for r in rows]; dates = [r["date"] for r in rows]
        pos[s_["code"]] = (dates, c)
        for i in range(250, len(rows)):
            if dates[i] >= first_day:
                rsraw[dates[i]][s_["code"]] = 0.2 * (c[i] / c[i - 249] - 1) + 0.3 * (c[i] / c[i - 125] - 1) + 0.5 * (c[i] / c[i - 62] - 1)
    rank = {}
    for d, m in rsraw.items():
        o = sorted(m.values())
        rank[d] = {k: bisect.bisect_right(o, x) / len(o) * 99 for k, x in m.items()}
    bsum = defaultdict(lambda: [0.0] * 3); bcnt = defaultdict(lambda: [0] * 3)
    recs = []
    for s_, rows, F in data:
        dates, c = pos[s_["code"]]
        prev_in = {}
        for i in range(250, len(rows)):
            d = dates[i]
            if d < first_day or d not in rank or s_["code"] not in rank[d]:
                continue
            fw = [(c[i + h] / c[i] - 1) * 100 if i + h < len(c) else None for h in H]
            for k, x in enumerate(fw):
                if x is not None:
                    bsum[d][k] += x; bcnt[d][k] += 1
            f = feat(F, dates, i + 1) if i + 1 < len(dates) else None          # 그날까지의 수급(저녁에 목록을 만든다고 보고 그날 포함)
            if not f:
                continue
            rs_ = rank[d][s_["code"]]
            tags = {"run5": f["run"] >= 5, "run3": f["run"] >= 3, "rs90": rs_ >= 90, "rs80": rs_ >= 80, "both10": f["f10"] > 0 and f["i10"] > 0}
            key = (tags["run5"] and tags["rs90"])
            recs.append((d, fw, tags, key and not prev_in.get("k"), k120.get(d)))
            prev_in["k"] = key
    basef = {d: [bsum[d][k] / bcnt[d][k] if bcnt[d][k] else None for k in range(3)] for d in bsum}
    split2 = sorted(r[0] for r in recs)[len(recs) // 2]

    def ev2(items):
        o = {"n": len(items)}
        for k, h in enumerate(H):
            ex = [it[1][k] - basef[it[0]][k] for it in items if it[1][k] is not None and basef[it[0]][k] is not None]
            if ex:
                e1 = [it[1][k] - basef[it[0]][k] for it in items if it[1][k] is not None and basef[it[0]][k] is not None and it[0] < split2]
                e2 = [it[1][k] - basef[it[0]][k] for it in items if it[1][k] is not None and basef[it[0]][k] is not None and it[0] >= split2]
                o[f"{h}일"] = {"excess_avg": round(stt.mean(ex), 2), "excess_median": round(stt.median(ex), 2), "beat_pct": round(sum(1 for x in ex if x > 0) / len(ex) * 100, 1),
                              "first_half": round(stt.mean(e1), 2) if e1 else None, "second_half": round(stt.mean(e2), 2) if e2 else None}
        return o
    T = lambda r: r[2]  # noqa: E731
    p2 = {"연속 5일↑ + RS 90↑ (목록에 든 모든 날)": ev2([r for r in recs if T(r)["run5"] and T(r)["rs90"]]), "연속 5일↑ + RS 90↑ (목록에 처음 든 날만)": ev2([r for r in recs if r[3]]),
          "연속 5일↑만 (RS 90 미만)": ev2([r for r in recs if T(r)["run5"] and not T(r)["rs90"]]), "RS 90↑만 (연속 5일 미만)": ev2([r for r in recs if T(r)["rs90"] and not T(r)["run5"]]),
          "둘 다 아님": ev2([r for r in recs if not T(r)["rs90"] and not T(r)["run5"]]),
          "연속 3일↑ + RS 80↑": ev2([r for r in recs if T(r)["run3"] and T(r)["rs80"]]), "외국인·기관 둘 다 10일 순매수 + RS 90↑": ev2([r for r in recs if T(r)["both10"] and T(r)["rs90"]]),
          "RS 90↑ + 외국인·기관 둘 다 10일 순매도 아님이 아닌 경우(= 둘 다 순매수 아님)": ev2([r for r in recs if T(r)["rs90"] and not T(r)["both10"]]),
          "연속 5일↑ + RS 90↑ · 코스피 120일선 위": ev2([r for r in recs if T(r)["run5"] and T(r)["rs90"] and r[4]]), "연속 5일↑ + RS 90↑ · 코스피 120일선 아래": ev2([r for r in recs if T(r)["run5"] and T(r)["rs90"] and r[4] is False]),
          "RS 90↑ 전부 · 코스피 120일선 위": ev2([r for r in recs if T(r)["rs90"] and r[4]]), "RS 90↑ 전부 · 코스피 120일선 아래": ev2([r for r in recs if T(r)["rs90"] and r[4] is False])}
    per_day = Counter(r[0] for r in recs if T(r)["run5"] and T(r)["rs90"])
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "define": run_supply.__doc__.strip(), "universe": len(data), "signals": len(ev), "period_signals": [ev[0]["date"], ev[-1]["date"]], "split": split,
           "part1_breakout_by_supply": p1, "part2_list_forward": p2, "list_size_per_day": {"median": stt.median(per_day.values()) if per_day else 0, "max": max(per_day.values()) if per_day else 0, "days": len(per_day)},
           "period_list": [first_day, alld[-1]],
           "limits": ["지금 시총 2천억↑ 상장 종목만(생존 편향) · 과거 수급은 액면분할만 보정(유상증자는 못 맞춤)", "①은 신호 전날까지의 수급 · ②는 그날 저녁 확정 수급까지 넣고 그날 종가 기준 수익률(실제로는 다음 날 아침에야 살 수 있어 조금 좋게 나옴)",
                      "②는 날마다 겹치는 사건이라 건수만큼 독립적이지 않음 · 초과 = 같은 날 대상 평균 대비", "RS는 이 775종목 안에서의 순위(화면 RS와 조금 다를 수 있음)", "기준 숫자(5일·3일·10일·RS 90)는 Claude가 정한 값"]}
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / "long_supply.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"universe": out["universe"], "signals": out["signals"], "seconds": out["seconds"]}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="긴 기간 백테스트 (상장폐지 종목 포함 · 그날 시총) — 비교 자료")
    ap.add_argument("--years", type=float, default=5)
    ap.add_argument("--limit", type=int)
    ap.add_argument("--no-delisted", action="store_true")
    ap.add_argument("--portfolio", action="store_true", help="계좌 하나를 실제처럼 굴리는 시뮬레이션 (동시 위험 6% · 고르는 순서 비교) → data/backtest/long_portfolio.json")
    ap.add_argument("--fund", action="store_true", help="발표된 실적으로 매긴 펀더 점수별 비교 → data/backtest/long_fund.json")
    ap.add_argument("--ia", action="store_true", help="업종 동반 상승을 세부 업종/넓은 업종으로 볼 때 비교 → data/backtest/long_ia.json")
    ap.add_argument("--fwd", action="store_true", help="다음 분기 실제 실적을 컨센서스 자리에 넣은 최대치 비교 → data/backtest/long_fwd.json")
    ap.add_argument("--cons", action="store_true", help="진짜 컨센서스(2025-03~)로 매긴 펀더 점수 비교 → data/backtest/long_cons.json")
    ap.add_argument("--run", action="store_true", help="쉬지 않고 오르는 종목 잡기 비교(신고가 돌파·20일선 눌림) → data/backtest/long_run.json")
    ap.add_argument("--clx", action="store_true", help="보유 중 끝물 급등이 나오면 파는 것과 지금 규칙 비교 → data/backtest/long_clx.json")
    ap.add_argument("--ext", action="store_true", help="끝물 급등 가려내기: 돌파 신호를 이미 올라온 폭으로 나눠 비교 → data/backtest/long_ext.json")
    ap.add_argument("--vol", action="store_true", help="돌파 거래량 문턱 비교(1.5/1.2/1.0/없음 · 대형주 완화 · 포켓피봇 추가)")
    ap.add_argument("--leader", action="store_true", help="업종 대장주 종가 매수(거래대금·상승률 상위 20 교집합) 비교 → data/backtest/long_leader.json")
    ap.add_argument("--leader-exit", action="store_true", help="대장주 종가 매수 → 다음 날 정리 규칙 비교(60분봉·10년 일봉·5분봉) → data/backtest/long_leader_exit.json")
    ap.add_argument("--flow", action="store_true", help="수급 오실레이터 빈집 진입·찬집 익절 검증 → data/backtest/long_flow.json")
    ap.add_argument("--gap", action="store_true", help="갭 종류·당일 모양별 그 뒤 흐름과 수익률 → data/backtest/long_gap.json")
    ap.add_argument("--atr", action="store_true", help="ATR 배수 손절 vs 지금 규칙(−8% 고정) → data/backtest/long_atr.json")
    ap.add_argument("--kq", action="store_true", help="쿨라매기식 손절(신호일 저가)·익절(3~5일 뒤 일부, 10일선)을 지금 돌파 신호에 응용 → data/backtest/long_kq.json")
    ap.add_argument("--adr", action="store_true", help="ADR(등락비율) 장세별 돌파·포켓피봇 성적 → data/backtest/long_adr.json")
    ap.add_argument("--stage", action="store_true", help="전황 강의의 ADR 시장 3단계별 정식 돌파 신호 성적 → data/backtest/long_stage.json")
    ap.add_argument("--sector", action="store_true", help="업종 단위 압축(돈이 몰린 업종의 정식 돌파 신호만) 시험 → data/backtest/long_sector.json")
    ap.add_argument("--lab", action="store_true", help="처음부터 다시 찾기: 전황식 종목 선정 x 추세추종 매수·매도 2,400가지 조립 → data/backtest/long_lab.json")
    ap.add_argument("--lab-deep", action="store_true", help="--lab에서 좋았던 무리(돈이 몰린 날의 신고가)를 흔들어 보기 → data/backtest/long_lab_deep.json")
    ap.add_argument("--earn", default="q", choices=["q", "ttm"], help="--align의 이익 정의: q = 최근 한 분기, ttm = 최근 4분기 합")
    ap.add_argument("--align", action="store_true", help="주봉 정배열(4·13·26·52주)이 된 모든 종목의 그 뒤 → data/backtest/long_align.json")
    ap.add_argument("--focus", action="store_true", help="전황식 종목 압축(관심 10종목 ∩ 거래대금 상위) 시험 + 베타 가르기 → data/backtest/long_focus.json")
    ap.add_argument("--anatomy", action="store_true", help="실패한 돌파 해부: 신호일 특징별 성적 → data/backtest/long_anatomy.json")
    ap.add_argument("--pyramid", action="store_true", help="불타기(1R·2R에 추가 매수) 비교 → data/backtest/long_pyramid.json")
    ap.add_argument("--edge", action="store_true", help="코스피보다 나은 전략 찾기(날마다 계좌 가치 · 현금 지수 · 신호등 노출) → data/backtest/long_edge.json")
    ap.add_argument("--alba", action="store_true", help="지수 120일선 필터 · 120일선 아래 RSI 매수 · 사건 불타기(블로그 방식 확인) → data/backtest/long_alba.json")
    ap.add_argument("--supply", action="store_true", help="연속 수급(외국인·기관) × RS 교집합 시험 → data/backtest/long_supply.json")
    ap.add_argument("--pyr-trig", action="store_true", help="불타기 계기 견주기(보유 중 추가 셋업·신고가·매물대·20일선·거래량·ATR·R에 더 산 물량의 성적) → data/backtest/long_pyr_trig.json")
    ap.add_argument("--zone", action="store_true", help="기준가 돌파와 매물대 돌파 비교 → data/backtest/long_zone.json")
    ap.add_argument("--review", action="store_true", help="1월 말 규칙 재검토: 바꿀 후보를 앞·뒤 절반으로 나눠 지금 규칙과 견줌 → data/backtest/review.json")
    a = ap.parse_args()
    res = run_align(a.years, a.earn) if a.align else run_lab_deep(a.years) if a.lab_deep else run_lab(a.years) if a.lab else run_sector(a.years) if a.sector else run_focus(a.years) if a.focus else run_stage(a.years) if a.stage else run_edge(a.years) if a.edge else run_review(a.years) if a.review else run_pyr_trig(a.years) if a.pyr_trig else run_supply(a.years) if a.supply else run_alba(a.years) if a.alba else run_anatomy(a.years) if a.anatomy else run_pyramid(a.years) if a.pyramid else run_adr(a.years) if a.adr else run_kq(a.years) if a.kq else run_atr(a.years) if a.atr else run_gap(a.years, not a.no_delisted) if a.gap else run_flow(a.years) if a.flow else run_leader_exit(a.years) if a.leader_exit else run_leader(a.years, not a.no_delisted, a.limit) if a.leader else run_clx(a.years, not a.no_delisted) if a.clx else run_ext(a.years, not a.no_delisted) if a.ext else run_run(a.years, not a.no_delisted) if a.run else run_cons(10) if a.cons else run_fwd(a.years, not a.no_delisted) if a.fwd else run_ia(a.years, not a.no_delisted) if a.ia else run_vol(a.years, not a.no_delisted) if a.vol else run_fund(a.years, not a.no_delisted) if a.fund else run_zone(a.years, not a.no_delisted) if a.zone else run_portfolio(a.years, not a.no_delisted) if a.portfolio else run(a.years, a.limit, not a.no_delisted)
    print(json.dumps(res, ensure_ascii=False, indent=1))
