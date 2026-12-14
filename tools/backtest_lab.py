#!/usr/bin/env python3
"""전략 찾기 실험실 (2026-12-14 사용자 요청 — 지금 매매 규칙과 별개로, 모으고 있는 지표를 조합해 전략 후보를 넓게 견줌. 비교 자료 — 매매 규칙을 바꾸지 않는다).

  python3 tools/backtest_lab.py --stage 1                 # 최근 3년으로 후보 12개 × 파는 법 4가지 → data/backtest/lab_stage1.json
  python3 tools/backtest_lab.py --stage 2                 # 살아남은 후보(1·6·8번)에 디테일을 붙이고 옛 7년으로 확인 → data/backtest/lab_stage2.json
  python3 tools/backtest_lab.py --from 20161201 --to 20231213 --out lab_oos.json    # 다른 기간(검증용)

자료: 네이버 일봉 10년(상장폐지 종목 포함, backtest_long._load) · 그날 시총 2천억↑ · 20일 평균 거래대금 30억↑ · 비용 왕복 0.23%.
신호일 종가에 사고, 일봉만 쓴다. 계좌 = 한 종목에 계좌의 10%(최대 10종목) 또는 20%(최대 5종목), 같은 날 신호는 무작위 15번의 가운데값, 날마다 평가.
전략 정의는 STRATS(신호)와 EXITS(파는 법)에 있다. 결과는 JSON.
"""
import argparse, bisect, json, random, statistics, sys, time
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backtest as B  # noqa: E402
import backtest_long as L  # noqa: E402
import screener as S  # noqa: E402
from common import CACHE, DATA  # noqa: E402
from naver_quote import KST  # noqa: E402

COST = 0.0023
MIN_VAL = 30e8
SKIP = __import__("re").compile(r"우$|우B$|우\(|스팩|리츠$|ETN")


def _pmax(a, w):
    """a[i-w:i]의 최댓값(오늘 빼고 앞 w개). 모자라면 None."""
    out, q = [None] * len(a), deque()
    for i, x in enumerate(a):
        if i >= w:
            while q and q[0] < i - w:
                q.popleft()
            out[i] = a[q[0]]
        while q and a[q[-1]] <= x:
            q.pop()
        q.append(i)
    return out


def _pmin(a, w):
    return [None if x is None else -x for x in _pmax([-x for x in a], w)]


def _pre(a):
    p = [0.0]
    for x in a:
        p.append(p[-1] + x)
    return p


def _rsi(c, n=14):
    return L._rsi(c, n)


def prepare(years=10):
    """자료를 읽고 종목별 지표를 미리 계산한다."""
    t0 = time.time()
    data, shares, names = L._load(years)
    MIN = S.RULES["min_mcap_eok"]
    import sector_etf
    import sector_radar
    from sector_map import custom_map
    bench = sector_etf.daily("KOSPI", "코스피", int(250 * (years + 1.5)))["rows"]
    bd = [r["date"] for r in bench]; bc = [r["close"] for r in bench]
    pb = _pre(bc)
    K = {"d": bd, "c": bc, "idx": {d: i for i, d in enumerate(bd)}}
    for n in (5, 20, 60, 120):
        K[f"a{n}"] = {bd[i]: bc[i] > (pb[i + 1] - pb[i + 1 - n]) / n for i in range(n - 1, len(bd))}
    rsi = _rsi(bc)
    K["rsi"] = {bd[i]: rsi[i] for i in range(len(bd)) if rsi[i] is not None}
    cmap = custom_map()
    ST = {}
    raw = defaultdict(dict)
    adv, dec = defaultdict(int), defaultdict(int)
    for s, rows in data:
        if SKIP.search(s["name"]):
            continue
        d = [r["date"] for r in rows]; o = [r["open"] for r in rows]; h = [r["high"] for r in rows]; lo = [r["low"] for r in rows]
        c = [r["close"] for r in rows]; v = [r["volume"] for r in rows]
        n = len(rows)
        pc, pv, pval = _pre(c), _pre(v), _pre([c[i] * v[i] for i in range(n)])
        tr = [h[0] - lo[0]] + [max(h[i] - lo[i], abs(h[i] - c[i - 1]), abs(lo[i] - c[i - 1])) for i in range(1, n)]
        ptr = _pre(tr)
        sma = lambda p, w: [None if i + 1 < w else (p[i + 1] - p[i + 1 - w]) / w for i in range(n)]  # noqa: E731
        prior = lambda p, w: [None if i < w else (p[i] - p[i - w]) / w for i in range(n)]           # 오늘 빼고 앞 w일 평균  # noqa: E731
        sh = shares.get(s["code"])
        st = {"s": s, "d": d, "o": o, "h": h, "l": lo, "c": c, "v": v, "n": n, "idx": {x: i for i, x in enumerate(d)}, "sh": sh,
              "ma5": sma(pc, 5), "ma10": sma(pc, 10), "ma20": sma(pc, 20), "ma60": sma(pc, 60), "v50": prior(pv, 50), "v10": prior(pv, 10), "val20": sma(pval, 20),
              "atr": sma(ptr, 20), "hh15": _pmax(h, 15), "hh20": _pmax(h, 20), "hh60": _pmax(h, 60), "hh250": _pmax(h, 250), "ll15": _pmin(lo, 15),
              "group": None if s.get("delisted") else (cmap.get(s["code"]) or "네이버:" + s["industry"]), "pval": pval}
        st["rs"] = [None] * n; st["rsraw"] = [None] * n; st["sec"] = [None] * n
        ST[s["code"]] = st
        for i in range(1, n):
            if c[i] > c[i - 1]:
                adv[d[i]] += 1
            elif c[i] < c[i - 1]:
                dec[d[i]] += 1
        for i in range(250, n):
            if sh and sh * c[i] / 1e8 < MIN:
                continue
            raw[d[i]][s["code"]] = 0.2 * (c[i] / c[i - 249] - 1) + 0.3 * (c[i] / c[i - 125] - 1) + 0.5 * (c[i] / c[i - 62] - 1)
    for dd, m in raw.items():
        order = sorted(m.values())
        for k, x in m.items():
            st = ST[k]; i = st["idx"][dd]
            st["rs"][i] = round(bisect.bisect_right(order, x) / len(order) * 99); st["rsraw"][i] = x
    K["adr"] = {}
    for i in range(20, len(bd)):
        a_ = sum(adv.get(x, 0) for x in bd[i - 19:i + 1]); d_ = sum(dec.get(x, 0) for x in bd[i - 19:i + 1])
        if d_:
            K["adr"][bd[i]] = a_ / d_ * 100
    # 업종: 그날 등락(동행 판정)과 5거래일마다의 업종 순위(sector_radar.score_on과 같은 식)
    groups = defaultdict(list)
    for code, st in ST.items():
        if st["group"]:
            groups[st["group"]].append(code)
    gday = defaultdict(lambda: defaultdict(list))
    for g, codes in groups.items():
        for code in codes:
            st = ST[code]
            for i in range(250, st["n"]):
                if st["rs"][i] is not None:
                    gday[st["d"][i]][g].append(st["c"][i] / st["c"][i - 1] - 1)
    IA = {}
    for dd, m in gday.items():
        IA[dd] = {}
        for g, xs in m.items():
            if len(xs) >= S.IA_RULE["min_peers"] + 1:
                share = sum(1 for x in xs if x >= S.IA_RULE["up"]) / len(xs) * 100; med = statistics.median(xs) * 100
                IA[dd][g] = (share >= S.IA_RULE["min_up_share"] or med >= S.IA_RULE["min_median"], med)
    snaps, snap_days = {}, []
    for dd in bd[::5]:
        per = {}
        for code, st in ST.items():
            i = st["idx"].get(dd)
            if i is None or i < 65 or not st["group"] or st["rs"][i] is None:
                continue
            c, pval = st["c"], st["pval"]
            per[code] = (c[i] / c[i - 21] - 1, c[i] / c[i - 5] - 1, c[i] > st["ma20"][i], any(st["hh60"][k] is not None and c[k] > st["hh60"][k] for k in range(i - 4, i + 1)),
                         (pval[i + 1] - pval[i - 4]) / 5, (pval[i - 4] - pval[i - 64]) / 60)
        if not per:
            continue
        m1, m5 = statistics.median(x[0] for x in per.values()), statistics.median(x[1] for x in per.values())
        gg = defaultdict(list)
        for code, x in per.items():
            gg[ST[code]["group"]].append(x)
        rw = {g: {"rel1m": statistics.median(x[0] for x in xs) - m1, "rel1w": statistics.median(x[1] for x in xs) - m5, "breadth": sum(x[2] for x in xs) / len(xs),
                  "newhigh": sum(x[3] for x in xs) / len(xs), "money": sum(x[4] for x in xs) / max(1, sum(x[5] for x in xs))} for g, xs in gg.items() if len(xs) >= 4}
        keys = ["rel1m", "rel1w", "breadth", "newhigh", "money"]
        rk = {k: sector_radar.pct_rank({g: v[k] for g, v in rw.items()}) for k in keys}
        sc = sorted(((round(sum(rk[k][g] for k in keys) / 5), g) for g in rw), key=lambda x: -x[0])
        snaps[dd] = {g: n + 1 for n, (_, g) in enumerate(sc)}
        snap_days.append(dd)
    for code, st in ST.items():
        if not st["group"]:
            continue
        k = -1
        for i, dd in enumerate(st["d"]):
            while k + 1 < len(snap_days) and snap_days[k + 1] <= dd:
                k += 1
            if k >= 0:
                st["sec"][i] = snaps[snap_days[k]].get(st["group"])
    print(f"준비 끝: 종목 {len(ST)} · {round(time.time() - t0)}초", flush=True)
    return {"ST": ST, "K": K, "IA": IA, "snaps": snaps, "snap_days": snap_days, "groups": groups, "last": bd[-1]}


# ---------- 파는 법 ----------
EXITS = {
    "지금 규칙(−8% · 3R 절반 · 20일선)": {"stop": 0.08, "take_r": 3, "trail": "ma20", "trail_after_take": True},
    "짧게(−5% · 10일선 이탈 · 최대 20일)": {"stop": 0.05, "trail": "ma10", "maxd": 20},
    "10일 보유(−8%)": {"stop": 0.08, "maxd": 10},
    "추세 끝까지(−8% · 20일선 이탈)": {"stop": 0.08, "trail": "ma20"},
}


def sim(st, i, stop=0.08, take_r=None, take_frac=0.5, trail=None, trail_after_take=False, maxd=None, stop_px=None, tgt=None, be_at=None, cost=COST):
    """i일 종가에 사서 판다. 돌려주는 값: 수익률(비용 뺀 뒤, 소수) · 파는 날 번호(끝까지 들고 있으면 None) · 처음 손절폭."""
    o, h, lo, c = st["o"], st["h"], st["l"], st["c"]
    E = c[i]; Sx = stop_px if stop_px else E * (1 - stop); unit = E - Sx
    left, real, took = 1.0, 0.0, False
    ma = st[trail] if trail else None
    for j in range(i + 1, st["n"]):
        if lo[j] <= Sx:
            return real + left * (min(o[j], Sx) / E - 1) - cost, j, unit / E
        if tgt and h[j] >= E * (1 + tgt):
            return real + left * (max(o[j], E * (1 + tgt)) / E - 1) - cost, j, unit / E
        if take_r and not took and h[j] >= E + take_r * unit:
            real += take_frac * (max(o[j], E + take_r * unit) / E - 1); left -= take_frac; took = True; Sx = max(Sx, E)
        if be_at and not took and h[j] >= E + be_at * unit:
            Sx = max(Sx, E)
        if ma and (took or not trail_after_take) and ma[j] is not None and c[j] < ma[j]:
            return real + left * (c[j] / E - 1) - cost, j, unit / E
        if maxd and j - i >= maxd:
            return real + left * (c[j] / E - 1) - cost, j, unit / E
    return real + left * (c[-1] / E - 1) - cost, None, unit / E


# ---------- 신호 ----------
def _ok(st, i):
    return st["rs"][i] is not None and (st["val20"][i] or 0) >= MIN_VAL and st["v50"][i]


def signals(ctx, first, last):
    """종목·날짜를 한 번 훑어 신호형 전략의 진입을 모은다. {전략 이름: [(code, i)]}"""
    ST, K, IA = ctx["ST"], ctx["K"], ctx["IA"]
    out = defaultdict(list)
    for code, st in ST.items():
        d, o, h, lo, c, v = st["d"], st["o"], st["h"], st["l"], st["c"], st["v"]
        rs, sec, ma20, v50, v10, hh20, hh15, ll15, hh250, atr = st["rs"], st["sec"], st["ma20"], st["v50"], st["v10"], st["hh20"], st["hh15"], st["ll15"], st["hh250"], st["atr"]
        a = bisect.bisect_left(d, first); b = bisect.bisect_right(d, last)
        g = st["group"]
        for i in range(max(260, a), b):
            if not _ok(st, i) or c[i] <= c[i - 1]:
                continue
            day = d[i]; chg = c[i] / c[i - 1] - 1; vr = v[i] / v50[i]; rng = h[i] - lo[i]
            dcr = (c[i] - lo[i]) / rng if rng else 1.0
            k120 = K["a120"].get(day)
            ia = IA.get(day, {}).get(g) if g else None
            brk20 = c[i] > hh20[i]
            # 1 주도 업종 신고가 돌파
            if k120 and sec[i] and sec[i] <= 5 and rs[i] >= 80 and brk20 and c[i] >= 0.95 * hh250[i] and dcr >= 0.7 and vr >= 1.5:
                out["1 주도 업종 신고가 돌파"].append((code, i))
            # 2 조용한 돌파
            if rs[i] >= 70 and c[i] > hh15[i] and hh15[i] / ll15[i] - 1 <= 0.15 and v10[i] / v50[i] <= 0.7 and vr >= 1.5 and atr[i - 1] / c[i - 1] <= 0.05:
                out["2 조용한 돌파"].append((code, i))
            # 3 갭을 지킨 급등(실적 조건은 뒤에서 붙임)
            if o[i] > h[i - 1] and o[i] / c[i - 1] - 1 >= 0.04 and lo[i] > c[i - 1] and c[i] >= o[i] * 0.98 and vr >= 3 and rs[i] >= 50:
                out["3x 갭을 지킨 급등(실적 조건 없음)"].append((code, i))
            # 4 주도주 첫 눌림
            if rs[i] >= 80 and c[i] > ma20[i] and c[i] > o[i] and c[i] > h[i - 1] and min(lo[i - 2:i + 1]) <= ma20[i] * 1.02:
                hk = next((k for k in range(i - 3, i - 26, -1) if hh250[k] is not None and c[k] > hh250[k]), None)
                if hk is not None and not any(lo[k] <= ma20[k] * 1.02 for k in range(hk + 1, i - 2)):
                    out["4 주도주 첫 눌림"].append((code, i))
            # 5 돌파 뒤 되돌림
            if c[i] > o[i]:
                bk = next((k for k in range(i - 3, i - 11, -1) if hh20[k] is not None and c[k] > hh20[k] and c[k - 1] <= hh20[k] and v50[k] and v[k] >= 1.5 * v50[k] and (rs[k] or 0) >= 70), None)
                if bk is not None:
                    pv = hh20[bk]
                    if lo[i] <= pv * 1.03 and pv <= c[i] <= pv * 1.06 and min(c[bk:i]) >= pv * 0.97:
                        out["5 돌파 뒤 되돌림"].append((code, i))
            # 6 주도 업종 안의 늦게 가는 종목
            if sec[i] and sec[i] <= 3 and ia and ia[0] and rs[i] >= 70 and chg * 100 < ia[1] and not brk20 and c[i] >= 0.93 * hh20[i] and c[i] > ma20[i]:
                out["6 주도 업종 안 늦게 가는 종목"].append((code, i))
    return out


def sig_oversold(ctx, first, last, top=10):
    """10 지수 과매도 반등: 코스피 RSI(14일) 30 이하가 처음 나온 날(a) / 그 뒤 10일 안에 코스피가 5일선 위로 올라선 첫날(b)에 RS 상위 10종목."""
    ST, K = ctx["ST"], ctx["K"]
    bd, rsi = K["d"], K["rsi"]
    days_a, days_b, lastev, wait = [], [], -99, None
    for i, dd in enumerate(bd):
        r = rsi.get(dd)
        if r is not None and r <= 30 and i - lastev >= 10:
            days_a.append(dd); lastev = i; wait = i
        if wait is not None and i > wait and i - wait <= 10 and K["a5"].get(dd):
            days_b.append(dd); wait = None
    out = {}
    for nm, days in (("10a 지수 과매도 첫날 · RS 상위 10", days_a), ("10b 과매도 뒤 지수 5일선 회복 · RS 상위 10", days_b)):
        ev = []
        for dd in days:
            if not first <= dd <= last:
                continue
            xs = [(st["rsraw"][st["idx"][dd]], code, st["idx"][dd]) for code, st in ST.items() if dd in st["idx"] and st["idx"][dd] >= 260 and _ok(st, st["idx"][dd])]
            ev += [(code, i) for _, code, i in sorted(xs, reverse=True)[:top]]
        out[nm] = ev
    return out, {"oversold_days": [x for x in days_a if first <= x <= last], "recover_days": [x for x in days_b if first <= x <= last]}


def sig_flow(ctx, first, last):
    """12 수급 돌아섬: 외국인+기관이 앞 15일(6~20일 전) 순매도였다가 최근 5일(전날까지) 순매수로 돌아섬(5일 중 4일↑ 순매수) + RS 70↑ + 오늘 양봉으로 20일선 위. 수급은 지금 시총 2천억↑ 종목만 있음."""
    ST = ctx["ST"]; out = []
    for code, st in ST.items():
        p = CACHE / "flows_long" / f"{code}.json"
        if not p.exists():
            continue
        F = {r["d"]: r["f"] + r["i"] for r in json.loads(p.read_text())["rows"]}
        d, c, o = st["d"], st["c"], st["o"]
        a = bisect.bisect_left(d, first); b = bisect.bisect_right(d, last); prev = -99
        for i in range(max(260, a), b):
            if not _ok(st, i) or st["rs"][i] < 70 or c[i] <= c[i - 1] or c[i] <= o[i] or c[i] <= st["ma20"][i] or i - prev < 10:
                continue
            xs = [F.get(d[k]) for k in range(i - 20, i)]
            if any(x is None for x in xs):
                continue
            if sum(xs[:15]) < 0 and sum(xs[15:]) > 0 and sum(1 for x in xs[15:] if x > 0) >= 4:
                out.append((code, i)); prev = i
    return {"12 수급 돌아섬": out}


def sig_formal(ctx, first, last):
    """0 지금 정식 신호(기준가 돌파 + 거래량 1.5배 + 업종 동행) — 견줄 기준. 신호 목록은 backtest_long의 캐시(2026-11-30까지)."""
    p = CACHE / "long_cand_port_10y.json"
    if not p.exists():
        return {}
    out = []
    for t in json.loads(p.read_text())["cand"]:
        st = ctx["ST"].get(t["code"])
        if t["kind"] == "돌파" and st and first <= t["date"] <= last and t["date"] in st["idx"]:
            out.append((t["code"], st["idx"][t["date"]]))
    return {"0 지금 정식 신호(기준)": out}


def add_fund(ctx, sigs):
    """3 실적 돌파 = 갭을 지킨 급등 가운데, 그날 이미 발표돼 있던 분기 실적 점수(dart_fin_hist, 0~3)가 2점 이상인 것."""
    import os
    ev = sigs.get("3x 갭을 지킨 급등(실적 조건 없음)", [])
    if not ev or not os.environ.get("DART_API_KEY"):
        return
    import dart_fin_hist as F
    pairs = [(code, ctx["ST"][code]["d"][i]) for code, i in ev]
    F.fetch(F.needs(pairs), log=lambda m: None)
    good = []
    for (code, i), (_, day) in zip(ev, pairs):
        sc = F.score_at(code, day)
        if sc and sc["pts"] >= 2:
            good.append((code, i))
    sigs["3 실적 돌파(갭 + 발표 실적 2점↑)"] = good


# ---------- 채점 ----------
def trades_of(ctx, ev, **ex):
    ST = ctx["ST"]; ts, seen = [], {}
    for code, i in sorted(ev, key=lambda x: (ctx["ST"][x[0]]["d"][x[1]], x[0])):
        st = ST[code]
        if seen.get(code, -1) >= i:           # 같은 종목을 들고 있는 동안 또 뜬 신호는 건너뜀
            continue
        ret, j, risk = sim(st, i, **ex)
        seen[code] = j if j is not None else st["n"]
        ts.append({"code": code, "i": i, "j": j, "date": st["d"][i], "exit": st["d"][j] if j is not None else None, "ret": ret, "r": ret / risk, "days": (j if j is not None else st["n"] - 1) - i})
    return ts


def tstats(ts):
    if not ts:
        return {"n": 0}
    rets = [t["ret"] for t in ts]
    gain, loss = sum(x for x in rets if x > 0), -sum(x for x in rets if x < 0)
    half = sorted(t["date"] for t in ts)[len(ts) // 2]
    f = lambda xs: round(statistics.mean(xs) * 100, 2) if xs else None  # noqa: E731
    return {"n": len(ts), "avg_pct": f(rets), "median_pct": round(statistics.median(rets) * 100, 2), "win_rate": round(sum(1 for x in rets if x > 0) / len(rets) * 100, 1),
            "profit_factor": round(gain / loss, 2) if loss else None, "avg_r": round(statistics.mean(t["r"] for t in ts), 2), "avg_days": round(statistics.mean(t["days"] for t in ts), 1),
            "first_half_avg_pct": f([t["ret"] for t in ts if t["date"] < half]), "second_half_avg_pct": f([t["ret"] for t in ts if t["date"] >= half]),
            "by_year": {y: f([t["ret"] for t in ts if t["date"][:4] == y]) for y in sorted({t["date"][:4] for t in ts})}}


def _curve_stats(days, eq):
    peak, mdd = eq[0], 0.0
    for x in eq:
        peak = max(peak, x); mdd = min(mdd, x / peak - 1)
    yrs = max(0.3, (datetime.strptime(days[-1], "%Y%m%d") - datetime.strptime(days[0], "%Y%m%d")).days / 365)
    cagr = (eq[-1] / eq[0]) ** (1 / yrs) - 1
    return {"total_pct": round((eq[-1] / eq[0] - 1) * 100, 1), "cagr_pct": round(cagr * 100, 1), "mdd_pct": round(mdd * 100, 1), "cagr_over_mdd": round(cagr / -mdd, 2) if mdd else None}


def account(ctx, ts, days, slots=10, seed=0, curve=False):
    """계좌: 한 종목에 계좌의 1/slots, 최대 slots 종목. 날마다 평가(보유분은 그날 종가로)."""
    ST = ctx["ST"]; rnd = random.Random(seed)
    by_day = defaultdict(list)
    for t in ts:
        by_day[t["date"]].append(t)
    cash, open_, eq_curve, taken = 1.0, [], [], 0
    for dd in days:
        for p in [p for p in open_ if p["exit"] and p["exit"] <= dd]:
            cash += p["alloc"] * (1 + p["ret"]); open_.remove(p)
        val = 0.0
        for p in open_:
            st = ST[p["code"]]; k = st["idx"].get(dd)
            p["mark"] = p["alloc"] * st["c"][k] / st["c"][p["i"]] if k is not None else p.get("mark", p["alloc"])
            val += p["mark"]
        eq = cash + val
        new = by_day.get(dd, [])
        if new:
            rnd.shuffle(new)
            for t in new:
                if len(open_) >= slots or any(p["code"] == t["code"] for p in open_):
                    continue
                alloc = min(eq / slots, cash)
                if alloc <= 0:
                    break
                cash -= alloc; open_.append({**t, "alloc": alloc, "mark": alloc}); taken += 1
        eq_curve.append(eq)
    o = {**_curve_stats(days, eq_curve), "taken": taken}
    if curve:
        o["curve"] = eq_curve
    return o


def account_med(ctx, ts, days, slots, n=15):
    rr = sorted((account(ctx, ts, days, slots, seed=k) for k in range(n)), key=lambda x: x["cagr_pct"])
    m = rr[n // 2]
    return {"cagr_pct": m["cagr_pct"], "cagr_min": rr[0]["cagr_pct"], "cagr_max": rr[-1]["cagr_pct"], "mdd_pct": sorted(x["mdd_pct"] for x in rr)[n // 2],
            "cagr_over_mdd": round(m["cagr_pct"] / -sorted(x["mdd_pct"] for x in rr)[n // 2], 2) if sorted(x["mdd_pct"] for x in rr)[n // 2] else None, "taken": m["taken"]}


# ---------- 돌려 담기 ----------
def rotate(ctx, days, pick, every="week", n=10, regime=None, keep=None):
    """정해진 날마다 pick(날짜) 목록(순위 순)의 위 n종목을 같은 비중으로. keep = 이미 든 종목은 순위 keep 안이면 그대로 둠(갈아타기 줄임).
    regime(날짜)가 거짓이면 모두 팔고 현금. 사고팔 때마다 한쪽 0.115%(왕복 0.23%)."""
    ST = ctx["ST"]; cash, hold, eq_curve, turns = 1.0, {}, [], 0
    key = (lambda d: datetime.strptime(d, "%Y%m%d").isocalendar()[:2]) if every == "week" else (lambda d: d[:6])
    px = lambda code, dd: (lambda st: st["c"][st["idx"][dd]] if dd in st["idx"] else None)(ST[code])  # noqa: E731
    for k, dd in enumerate(days):
        for code in list(hold):
            p = px(code, dd)
            if p is not None:
                hold[code]["last"] = p
            elif ST[code]["d"][-1] < dd:                       # 상장폐지 — 마지막 종가로 정리
                cash += hold[code]["sh"] * hold[code]["last"] * (1 - COST / 2); del hold[code]
        eq = cash + sum(x["sh"] * x["last"] for x in hold.values())
        if k + 1 < len(days) and key(days[k + 1]) != key(dd):      # 주(달)의 마지막 거래일 종가에 갈아탐
            ranked = pick(dd) if (regime is None or regime(dd)) else []
            want = [c_ for c_ in ranked[:keep or n] if c_ in hold][:n]
            want += [c_ for c_ in ranked if c_ not in want][:n - len(want)]
            for code in [c_ for c_ in hold if c_ not in want]:
                cash += hold[code]["sh"] * hold[code]["last"] * (1 - COST / 2); del hold[code]; turns += 1
            for code in [c_ for c_ in want if c_ not in hold]:
                p = px(code, dd)
                amt = min(eq / n, cash)
                if p and amt > 0:
                    cash -= amt; hold[code] = {"sh": amt * (1 - COST / 2) / p, "last": p}
        eq_curve.append(eq)
    return {**_curve_stats(days, eq_curve), "trades": turns, "curve": eq_curve}


def rotations(ctx, days):
    ST, K, snaps, snap_days = ctx["ST"], ctx["K"], ctx["snaps"], ctx["snap_days"]

    def ranked(dd, min_rs=0, group_ok=None):
        xs = []
        for code, st in ST.items():
            i = st["idx"].get(dd)
            if i is None or i < 260 or not _ok(st, i) or st["rs"][i] < min_rs or (group_ok and not group_ok(st, i)):
                continue
            xs.append((st["rsraw"][i], code))
        return [c_ for _, c_ in sorted(xs, reverse=True)]

    def lead(dd, top=3, per=2):
        by = defaultdict(list)
        for code in ranked(dd, group_ok=lambda st, i: st["sec"][i] and st["sec"][i] <= top):
            st = ST[code]; g = st["group"]
            if len(by[g]) < per:
                by[g].append(code)
        return [c_ for g in by for c_ in by[g]]
    cons = json.loads((DATA / "consensus" / "hist.json").read_text()) if (DATA / "consensus" / "hist.json").exists() else {}

    def revised(dd, thr=0.02):
        """올해(11월부터는 내년) 영업이익 추정치가 한 달 전 기록보다 thr 넘게 오른 종목을 RS 순으로."""
        fy = str(int(dd[:4]) + (1 if dd[4:6] >= "11" else 0)); ok = set()
        for code, v in cons.items():
            x = v.get(fy)
            if not x:
                continue
            ks = [k for k, d_ in enumerate(x["d"]) if d_ <= dd]
            if len(ks) >= 2 and x["op"][ks[-1]] and x["op"][ks[-2]] and x["op"][ks[-2]] > 0 and x["op"][ks[-1]] / x["op"][ks[-2]] - 1 >= thr and (datetime.strptime(dd, "%Y%m%d") - datetime.strptime(x["d"][ks[-1]], "%Y%m%d")).days <= 45:
                ok.add(code)
        return [c_ for c_ in ranked(dd, min_rs=70) if c_ in ok]
    k120 = lambda dd: bool(K["a120"].get(dd))  # noqa: E731
    k60 = lambda dd: bool(K["a60"].get(dd))  # noqa: E731
    V = [("7 RS 상위 10 · 매주", dict(pick=ranked, n=10)), ("7 RS 상위 10 · 매주 · 30위 안이면 유지", dict(pick=ranked, n=10, keep=30)),
         ("7 RS 상위 10 · 매주 · 코스피 120일선 위만", dict(pick=ranked, n=10, keep=30, regime=k120)), ("7 RS 상위 10 · 매주 · 코스피 60일선 위만", dict(pick=ranked, n=10, keep=30, regime=k60)),
         ("7 RS 상위 20 · 매달", dict(pick=ranked, n=20, every="month")), ("7 RS 상위 20 · 매달 · 코스피 120일선 위만", dict(pick=ranked, n=20, every="month", regime=k120)),
         ("8 주도 업종 1~3위 대표주 2개씩 · 매주", dict(pick=lead, n=6)), ("8 주도 업종 1~3위 대표주 2개씩 · 매주 · 코스피 120일선 위만", dict(pick=lead, n=6, regime=k120)),
         ("8 주도 업종 1~5위 대표주 2개씩 · 매달", dict(pick=lambda dd: lead(dd, 5), n=10, every="month")),
         ("9 영업이익 추정치 상향 + RS 70↑ 상위 10 · 매달(2025-03~)", dict(pick=revised, n=10, every="month"))]
    out = []
    for nm, kw in V:
        ds = [x for x in days if x >= "20250301"] if nm.startswith("9") else days
        if len(ds) < 60:
            continue
        r = rotate(ctx, ds, **kw); r.pop("curve")
        kc = [K["c"][K["idx"][x]] for x in ds if x in K["idx"]]
        out.append({"name": nm, "period": [ds[0], ds[-1]], **r, "kospi": _curve_stats(ds, kc)})
    return out


def run(first, last, out_name, years=10):
    t0 = time.time()
    ctx = prepare(years)
    K = ctx["K"]
    last = min(last, ctx["last"])
    days = [x for x in K["d"] if first <= x <= last]
    sigs = dict(sig_formal(ctx, first, last))
    sigs.update(signals(ctx, first, last))
    add_fund(ctx, sigs)
    ov, ovinfo = sig_oversold(ctx, first, last)
    sigs.update(ov); sigs.update(sig_flow(ctx, first, last))
    # 11 장세 바꿔 타기 = 코스피 120일선 위에서는 1번, 아래에서는 10b
    sigs["11 장세 바꿔 타기(120일선 위 1번 · 아래 10b)"] = sigs.get("1 주도 업종 신고가 돌파", []) + [(c_, i) for c_, i in sigs.get("10b 과매도 뒤 지수 5일선 회복 · RS 상위 10", []) if not K["a120"].get(ctx["ST"][c_]["d"][i])]
    print({k: len(v) for k, v in sigs.items()}, round(time.time() - t0), flush=True)
    kc = [K["c"][K["idx"][x]] for x in days]
    table = []
    for nm in sorted(sigs, key=lambda s: (int("".join(ch for ch in s.split()[0] if ch.isdigit()) or 0), s)):
        for xn, ex in EXITS.items():
            ts = trades_of(ctx, sigs[nm], **ex)
            row = {"strategy": nm, "exit": xn, **tstats(ts)}
            if ts:
                row["account_10slots"] = account_med(ctx, ts, days, 10); row["account_5slots"] = account_med(ctx, ts, days, 5)
            table.append(row)
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "define": __doc__.strip(), "period": [days[0], days[-1]], "kospi": _curve_stats(days, kc), "oversold": ovinfo,
           "limits": ["일봉만 · 신호일 종가에 산 것으로 봄 · 하루 안 순서는 모름", "업종 분류는 지금 기준이고 상장폐지 종목은 업종이 없어 업종 조건이 있는 전략(1·6·8)에서 빠짐", "수급(12)은 지금 시총 2천억↑ 종목만(생존 편향) · 컨센서스(9)는 2025-03부터",
                      "과거 시총은 지금 주식 수로 어림", "조합을 많이 견줄수록 우연히 좋은 것이 섞임 — 손대지 않은 기간에서 다시 확인한 것만 믿을 것", "계좌는 종목당 같은 금액 · 같은 날 신호 무작위 15번 가운데값 · 보유분은 날마다 종가로 평가"],
           "signals": table, "rotations": rotations(ctx, days)}
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / out_name).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


# ---------- 2·3단계: 살아남은 후보에 디테일을 붙이고, 손대지 않은 옛 기간으로 확인 ----------
EXITS2 = {**EXITS, "−5% · 20일선 이탈": {"stop": 0.05, "trail": "ma20"}, "−8% · 10일선 이탈": {"stop": 0.08, "trail": "ma10"},
          "−8% · 3R 절반 · 10일선": {"stop": 0.08, "take_r": 3, "trail": "ma10", "trail_after_take": True}}


def cands(ctx, first, last):
    """돌파 계열(B: 20일 고가를 종가로 넘은 날)과 늦게 가는 종목 계열(L)의 후보를 특징과 함께 모은다. 조건은 나중에 걸러 본다."""
    ST, K, IA = ctx["ST"], ctx["K"], ctx["IA"]
    out = []
    for code, st in ST.items():
        d, h, lo, c, v = st["d"], st["h"], st["l"], st["c"], st["v"]
        g = st["group"]
        a = bisect.bisect_left(d, first); b = bisect.bisect_right(d, last)
        for i in range(max(260, a), b):
            if not _ok(st, i) or c[i] <= c[i - 1] or st["rs"][i] < 60:
                continue
            day = d[i]; rng = h[i] - lo[i]
            ia = IA.get(day, {}).get(g) if g else None
            f = {"code": code, "i": i, "date": day, "rs": st["rs"][i], "sec": st["sec"][i] or 99, "k120": bool(K["a120"].get(day)), "k60": bool(K["a60"].get(day)), "k20": bool(K["a20"].get(day)),
                 "dcr": (c[i] - lo[i]) / rng if rng else 1.0, "vr": v[i] / st["v50"][i], "near": c[i] / st["hh250"][i], "ia": bool(ia and ia[0]), "ext": c[i] / st["ma20"][i] - 1,
                 "atrp": st["atr"][i - 1] / c[i - 1], "cap": (st["sh"] or 0) * c[i] / 1e8, "chg": c[i] / c[i - 1] - 1}
            if c[i] > st["hh20"][i]:
                out.append({**f, "kind": "B"})
            elif ia and ia[0] and c[i] >= 0.90 * st["hh20"][i] and c[i] > st["ma20"][i]:
                out.append({**f, "kind": "L", "lag": f["chg"] * 100 < ia[1], "gap": c[i] / st["hh20"][i]})
    return out


B_BASE = {"sec": 5, "rs": 80, "reg": "k120", "near": 0.95, "dcr": 0.7, "vr": 1.5}
B_VARS = [("기본(1번)", {}), ("업종 1~3위만", {"sec": 3}), ("업종 1~10위", {"sec": 10}), ("업종 조건 없음", {"sec": 99}), ("RS 70↑", {"rs": 70}), ("RS 90↑", {"rs": 90}),
          ("장세 조건 없음", {"reg": None}), ("코스피 60일선 위", {"reg": "k60"}), ("코스피 20일선 위", {"reg": "k20"}), ("52주 고가 조건 없음", {"near": 0}), ("52주 신고가일 때만", {"near": 1.0}),
          ("종가 위치 조건 없음", {"dcr": 0}), ("종가가 고가에 더 붙음(85%↑)", {"dcr": 0.85}), ("거래량 조건 없음", {"vr": 0}), ("거래량 3배↑", {"vr": 3}),
          ("업종 동행 필수", {"ia": True}), ("20일선에서 25% 넘게 뜬 것 제외", {"ext": 0.25}), ("변동폭 큰 종목(ATR 6%↑) 제외", {"atrp": 0.06}), ("시총 1조↑", {"cap": 10000})]
L_BASE = {"sec": 3, "rs": 70, "lag": True, "gap": 0.93}
L_VARS = [("기본(6번)", {}), ("업종 1~5위", {"sec": 5}), ("업종 1~10위", {"sec": 10}), ("RS 80↑", {"rs": 80}), ("코스피 120일선 위만", {"reg": "k120"}), ("덜 오른 종목 조건 없음", {"lag": False}), ("20일 고가에 더 가까이(97%↑)", {"gap": 0.97})]


def _pass(x, P):
    if x["sec"] > P["sec"] or x["rs"] < P["rs"] or (P.get("reg") and not x[P["reg"]]) or (P.get("ia") and not x["ia"]) or (P.get("ext") and x["ext"] > P["ext"]) \
            or (P.get("atrp") and x["atrp"] > P["atrp"]) or (P.get("cap") and x["cap"] < P["cap"]):
        return False
    if x["kind"] == "B":
        return x["near"] >= P["near"] and x["dcr"] >= P["dcr"] and x["vr"] >= P["vr"]
    return (x["lag"] or not P["lag"]) and x["gap"] >= P["gap"]


def run2(split="20231214", start="20161215", years=10):
    """최근 3년(split~)에서 디테일을 하나씩 바꿔 보고, 도움이 된 것만 모은 '다듬은 전략'을 손대지 않은 옛 기간(start~split 전날)에 그대로 돌린다."""
    t0 = time.time()
    ctx = prepare(years); K = ctx["K"]
    allc = cands(ctx, start, ctx["last"])
    print(f"후보 {len(allc)}건 · {round(time.time() - t0)}초", flush=True)
    W = {"recent": [x for x in K["d"] if split <= x <= ctx["last"]], "old": [x for x in K["d"] if start <= x < split]}
    kospi = {w: _curve_stats(ds, [K["c"][K["idx"][x]] for x in ds]) for w, ds in W.items()}

    def ev(kind, P, w, ex, acct=True):
        ds = W[w]
        sel = [(x["code"], x["i"]) for x in allc if x["kind"] == kind and ds[0] <= x["date"] <= ds[-1] and _pass(x, P)]
        ts = trades_of(ctx, sel, **ex)
        o = tstats(ts)
        if acct and ts:
            o["account_10slots"] = account_med(ctx, ts, ds, 10, n=9)
        return o
    X0 = "지금 규칙(−8% · 3R 절반 · 20일선)"
    out = {"made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "define": run2.__doc__.strip(), "windows": {w: [ds[0], ds[-1]] for w, ds in W.items()}, "kospi": kospi, "families": {}}
    for kind, base, variants, label in (("B", B_BASE, B_VARS, "돌파(1번 계열)"), ("L", L_BASE, L_VARS, "주도 업종 안 늦게 가는 종목(6번 계열)")):
        fam = {"base": base, "one_at_a_time": [], "exits": []}
        b0 = ev(kind, base, "recent", EXITS2[X0], acct=False)
        adopt = {}
        for nm, ch in variants:
            r = ev(kind, {**base, **ch}, "recent", EXITS2[X0])
            better = bool(ch) and r.get("n", 0) >= 0.3 * b0["n"] and all((r.get(k) or -9) > (b0.get(k) or 9) for k in ("first_half_avg_pct", "second_half_avg_pct"))
            fam["one_at_a_time"].append({"name": nm, "change": ch, "better_in_both_halves": better, **r})
            if better:
                key = next(iter(ch))
                if key not in adopt or r["avg_pct"] > adopt[key][1]:
                    adopt[key] = (ch[key], r["avg_pct"], nm)
        tuned = {**base, **{k: v[0] for k, v in adopt.items()}}
        fam["adopted"] = [v[2] for v in adopt.values()]; fam["tuned"] = tuned
        for xn, ex in EXITS2.items():
            fam["exits"].append({"exit": xn, "base_recent": ev(kind, base, "recent", ex), "tuned_recent": ev(kind, tuned, "recent", ex)})
        # 최근 3년에서 계좌 '수익률 ÷ 낙폭'이 가장 좋은 파는 법을 고름(다듬은 조건 기준) → 옛 기간에 그대로
        best = max(fam["exits"], key=lambda r: (r["tuned_recent"].get("account_10slots") or {}).get("cagr_over_mdd") or -9)["exit"]
        fam["best_exit_recent"] = best
        fam["old_period"] = {"기본 조건 · 지금 규칙으로 팖": ev(kind, base, "old", EXITS2[X0]), "다듬은 조건 · 지금 규칙으로 팖": ev(kind, tuned, "old", EXITS2[X0]),
                             f"기본 조건 · {best}": ev(kind, base, "old", EXITS2[best]), f"다듬은 조건 · {best}": ev(kind, tuned, "old", EXITS2[best])}
        fam["old_period_all_exits_tuned"] = {xn: ev(kind, tuned, "old", ex) for xn, ex in EXITS2.items()}
        out["families"][label] = fam
        print(label, "채택:", fam["adopted"], "파는 법:", best, round(time.time() - t0), flush=True)
    # 기준: 지금 정식 신호를 같은 틀로 두 기간에
    out["formal"] = {}
    for w, ds in W.items():
        sel = sig_formal(ctx, ds[0], ds[-1]).get("0 지금 정식 신호(기준)", [])
        out["formal"][w] = {}
        for xn, ex in EXITS2.items():
            ts = trades_of(ctx, sel, **ex)
            out["formal"][w][xn] = {**tstats(ts), "account_10slots": account_med(ctx, ts, ds, 10, n=9) if ts else None}
    # 8번(주도 업종 대표주 돌려 담기): 조합을 모두 두 기간에
    ST = ctx["ST"]

    def lead(dd, top, per, min_rs=0):
        by, xs = defaultdict(list), []
        for code, st in ST.items():
            i = st["idx"].get(dd)
            if i is not None and i >= 260 and _ok(st, i) and st["sec"][i] and st["sec"][i] <= top and st["rs"][i] >= min_rs:
                xs.append((st["rsraw"][i], code, st["group"]))
        for _, code, g in sorted(xs, reverse=True):
            if len(by[g]) < per:
                by[g].append(code)
        return [c_ for g in by for c_ in by[g]]
    rot = []
    for top in (3, 5, 8):
        for per in (1, 2, 3):
            for every in ("week", "month"):
                for rn, rg in (("없음", None), ("코스피 120일선 위만", "a120"), ("코스피 60일선 위만", "a60")):
                    row = {"name": f"업종 1~{top}위 · 업종마다 {per}종목 · {'매주' if every == 'week' else '매달'} · 장세 조건 {rn}", "top": top, "per": per, "every": every, "regime": rn}
                    for w, ds in W.items():
                        r = rotate(ctx, ds, pick=lambda dd, top=top, per=per: lead(dd, top, per), every=every, n=top * per, regime=(lambda dd, rg=rg: bool(K[rg].get(dd))) if rg else None)
                        r.pop("curve"); row[w] = r
                    rot.append(row)
    out["rotation_8"] = sorted(rot, key=lambda r: -(r["recent"]["cagr_over_mdd"] or -9))
    out["limits"] = ["'다듬은 조건'과 '가장 좋은 파는 법'은 최근 3년만 보고 골랐고, 옛 기간(약 7년)은 고른 뒤에 처음 돌린 것", "일봉 · 신호일 종가 진입 · 비용 왕복 0.23% · 업종 분류는 지금 기준(상장폐지 종목은 업종 조건에서 빠짐)",
                     "계좌 = 종목당 계좌의 10%(최대 10종목) · 같은 날 신호 무작위 9번 가운데값 · 날마다 평가", "디테일은 하나씩만 바꿔 봄(서로 겹쳐 생기는 효과는 '다듬은 조건'에서만 확인)"]
    out["seconds"] = round(time.time() - t0)
    (DATA / "backtest" / "lab_stage2.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stage", type=int, default=1, help="1 = 최근 3년 넓게")
    ap.add_argument("--from", dest="first")
    ap.add_argument("--to", dest="last")
    ap.add_argument("--out")
    a = ap.parse_args()
    today = datetime.now(KST)
    first = a.first or today.replace(year=today.year - 3).strftime("%Y%m%d")
    if a.stage == 2:
        r2 = run2()
        print(json.dumps({k: r2[k] for k in ("windows", "kospi", "seconds")}, ensure_ascii=False))
        sys.exit(0)
    res = run(first, a.last or today.strftime("%Y%m%d"), a.out or f"lab_stage{a.stage}.json")
    brief = [{"strategy": r["strategy"], "exit": r["exit"], "n": r["n"], "avg_pct": r.get("avg_pct"), "win": r.get("win_rate"), "pf": r.get("profit_factor"),
              "cagr10": (r.get("account_10slots") or {}).get("cagr_pct"), "mdd10": (r.get("account_10slots") or {}).get("mdd_pct")} for r in res["signals"]]
    print(json.dumps({"period": res["period"], "kospi": res["kospi"], "signals": brief, "rotations": [{k: v for k, v in r.items() if k != "kospi"} for r in res["rotations"]]}, ensure_ascii=False, indent=1))
