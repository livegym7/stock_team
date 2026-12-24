"""3시 10분 판정 (2026-12-24 사용자 확정 — 표시·알림, 매매 규칙과 '실제 신호 30건' 세는 기준은 그대로, 토큰 0).

왜: 10년 정식 신호 2,051건을 신호 날 종가에 사면 평균 +0.24R, 다음 날 시가면 +0.06R이었다(비용 포함, 비교 자료).
    그런데 정식 신호는 저녁 21:10 확정 목록에서야 알 수 있었다 → 장 마감 전에 '이대로 끝나면 정식 신호'인 종목을 한 번에 알린다.
어떻게: 감시 대상 전체(data/bus/lines.json — 마지막 확정 목록이 적어 둔 기준가)를 현재가로 훑고, 기준가를 넘은 종목만
    오늘 봉(지금 가격 · 예상 거래량 = 지금까지 ÷ 장 경과 비율)을 붙여 확정 목록과 같은 함수(screener.make_item)로 판정한다.
한계: 종가가 아니다(마지막 20분에 바뀔 수 있음) · 예상 거래량은 어림. 맞았는지는 score()가 확정 목록과 견줘 센다.

사용법:
    python3 tools/close_call.py            # 지금 판정해서 출력 (보내지 않음)
장중 알림(alerts.py)이 평일 15:10 회차(늦으면 15:20)에 하루 한 번 부른다.
"""
import json
import time
from datetime import datetime

from common import DATA, http_get, load_toml
from naver_quote import KST

LINES = DATA / "bus" / "lines.json"
WINDOW = ("15:08", "15:29")


def quotes(codes):
    from report_digest import live_prices
    return live_prices(codes)


def frac(now):
    """장 경과 비율 (9:00~15:30) — 장중 알림·화면과 같은 계산."""
    return min(1.0, max(0.05, ((now.hour - 9) * 60 + now.minute) / 390))


def earn(code):
    """최근 발표 분기 영업이익과 1년 전 (data/fin/quarters.json, 억 원). 이익은 정식 신호 조건이 아니라 참고."""
    global _Q
    if _Q is None:
        try:
            _Q = json.loads((DATA / "fin" / "quarters.json").read_text(encoding="utf-8")).get("items") or {}
        except Exception:
            _Q = {}
    q = {x[0]: x[2] for x in _Q.get(code) or [] if x[2] is not None}
    if not q:
        return None
    p = max(q); old = q.get(f"{int(p[:4]) - 1}{p[4:]}")
    if old is None:
        return None
    a = q[p]; n = f"{int(p[5:]) // 3}분기"
    if old <= 0 < a:
        t, ok = "1년 전 적자에서 흑자 전환", True
    elif a <= 0:
        t, ok = "적자", False
    else:
        r = a / old
        t, ok = f"1년 전의 {r:.1f}배" if r >= 2 else f"1년 전보다 {(r - 1) * 100:+.0f}%", r >= 1.2
    return {"ok": ok, "text": f"{n} 영업이익 {a:,.0f}억, {t}"}


_Q = None


def market():
    """코스피가 120일선보다 몇 % 위/아래인가 + 그 위·아래에서 뜬 정식 신호의 10년 평균 R (data/backtest/review_10y.json)."""
    out = {}
    try:
        import sector_etf
        from screener import settled
        rows = settled(sector_etf.daily("KOSPI", "코스피", 200)["rows"])
        c = [r["close"] for r in rows]
        out.update(x120=round((c[-1] / (sum(c[-120:]) / 120) - 1) * 100, 1), date=rows[-1]["date"])
    except Exception:
        pass
    try:
        rv = json.loads((DATA / "backtest" / "review_10y.json").read_text(encoding="utf-8"))
        r = next(x for x in rv["rows"] if x.get("kind") == "entry" and "120일선" in x["name"] and "업종" not in x["name"] and "시총" not in x["name"])
        out.update(r_above=r["avg_r"], r_below=r["dropped"]["avg_r"])
    except Exception:
        pass
    return out


def plan(price, ev):
    """손절 −8% · 3R 가격 · 수량 두 가지(규칙 한도 1R, 내 최근 매수의 평균 위험). 총위험 한도(CR)를 넘으면 그만큼 줄인다."""
    a = load_toml("account.toml")
    unit = price * a["stop_pct"]
    cap, room = ev["capital"], ev["room_for_new_risk_won"]
    size = lambda won: int(min(won, room) // unit)  # noqa: E731
    row = lambda pct, name: (lambda q: {"name": name, "pct": pct, "qty": q, "won": round(q * price), "cr_after": round(ev["CR_pct"] + q * unit / cap * 100, 2)})(size(cap * pct / 100))  # noqa: E731
    out = [row(round(a["risk_per_trade"] * 100, 2), "규칙 한도")]
    try:
        import trades
        rs = [e["risk_pct_of_account"] for e in trades.read_log() if e["type"] == "buy" and e.get("risk_pct_of_account")][-8:]
        m = round(sum(rs) / len(rs), 1) if rs else None
        if m and m < out[0]["pct"]:
            out.append(row(m, f"내 최근 {len(rs)}번 평균"))
    except Exception:
        pass
    return {"stop": round(price - unit), "r3": round(price + 3 * unit), "size": out}


def judge(now=None, ev=None):
    """→ {date, at, formal: [정식 신호가 될 종목], crossed: [기준가만 넘은 종목 + 모자란 조건], market, n}. 오늘이 거래일이 아니면 None."""
    import screener as S
    from sector_map import custom_map
    now = now or datetime.now(KST)
    today = now.strftime("%Y%m%d")
    L = json.loads(LINES.read_text(encoding="utf-8"))
    if L["as_of"] >= today:
        raise RuntimeError(f"기준선 목록이 오늘 것입니다({L['as_of']}) — 장중에만 판정합니다")
    q = quotes(list(L["rows"]))
    q = {c: x for c, x in q.items() if str(x.get("at") or "")[:10].replace("-", "") == today}
    if len(q) < len(L["rows"]) * 0.5:   # 휴장일이거나 시세를 못 받음
        if not q:
            return None
        raise RuntimeError(f"시세를 {len(q)}/{len(L['rows'])}종목만 받음")
    pool = {s["code"]: s for s in S.universe_pool() if s["code"] in L["rows"]}
    cmap = custom_map()
    grp = {c: cmap.get(c) or "네이버:" + s["industry"] for c, s in pool.items()}
    members = {}
    for c, g in grp.items():
        members.setdefault(g, []).append(c)
    companies = json.loads((DATA / "companies.json").read_text(encoding="utf-8"))
    vals, f = L["rs_vals"], frac(now)
    try:
        rank = {g["group"]: g["rank"] for g in json.loads((DATA / "radar" / "latest.json").read_text(encoding="utf-8")).get("groups", [])}
    except Exception:
        rank = {}
    if ev is None:
        import risk
        ev = risk.evaluate()
    formal, crossed, failed = [], [], []
    for c, (pv, v50) in L["rows"].items():
        x = q.get(c)
        if not pv or not x or x["price"] <= pv or c not in pool:
            continue
        rows = [r for r in S.fetch_daily(c) if r["date"] < today]
        if len(rows) < 130 or not x.get("vol"):
            failed.append(pool[c]["name"]); continue
        rows.append({"date": today, "open": x.get("open") or x["price"], "high": x.get("high") or x["price"], "low": x.get("low") or x["price"],
                     "close": x["price"], "volume": x["vol"] / f})
        raw = S.rs_raw([r["close"] for r in rows])
        rs = None if raw is None else round(sum(1 for y in vals if y <= raw) / len(vals) * 99)
        iat = S.industry_action([q[m]["change_pct"] / 100 for m in members[grp[c]] if m != c and m in q])
        it = S.make_item(pool[c], rows, rs, iat, cmap, companies, None)
        S.tiers([it])
        vr = it.get("vol_ratio") or 0
        o = {"code": c, "name": it["stock"], "group": it["group"], "price": x["price"], "chg": x["change_pct"], "pivot": (it.get("broke") or {}).get("pivot") or pv,
             "vr": vr, "ia": it["ia"] == "동반 상승", "ia_share": it["ia_up_share"], "gate": bool(it["gate_pass"]), "gate_miss": it["gate_miss"], "rs": rs,
             "rank": rank.get(it["group"]), "earn": earn(c)}
        if it["tier"] == "신호":
            formal.append({**o, **plan(x["price"], ev)})
        else:
            miss = ([] if vr >= S.RULES["breakout_vol"] else ["거래량"]) + ([] if o["ia"] else ["동행"]) + ([] if o["gate"] else ["관문"])
            crossed.append({**o, "miss": miss or ["셋업"]})
        time.sleep(0.1)
    formal.sort(key=lambda o: (not (o["earn"] or {}).get("ok"), -(o["rs"] or 0)))
    crossed.sort(key=lambda o: (len(o["miss"]), -(o["rs"] or 0)))
    return {"date": now.strftime("%Y-%m-%d"), "at": now.strftime("%H:%M"), "formal": formal, "crossed": crossed[:12], "crossed_n": len(crossed), "failed": failed,
            "market": market(), "n": len(q), "as_of": L["as_of"]}


def message(v, ev):
    """텔레그램 한 통: 정식 신호(있으면 종목마다 계획) + 남은 할 일."""
    import todo
    won = lambda x: f"{x:,.0f}"  # noqa: E731
    F, m = v["formal"], v.get("market") or {}
    L = [f"🎯 [3시 10분 판정] {v['date'][5:7]}/{v['date'][8:]} {v['at']} · 정식 신호 {len(F)}"]
    if not F:
        L.append("이대로 끝나면 오늘은 정식 신호가 없습니다. 사지 않는 날입니다.")
        near = [o for o in v["crossed"] if len(o["miss"]) == 1][:3]
        if near:
            L.append("하나 모자란 종목: " + " · ".join(f"{o['name']}({o['miss'][0]} ✗)" for o in near))
    for o in F:
        L += ["", f"{o['name']} {won(o['price'])}원 ({o['chg']:+.1f}%)",
              f"기준가 {won(o['pivot'])} 넘음 · 거래량 {o['vr']:.1f}배 · 업종 동행 · RS {o['rs']}",
              ("🔴 " if (o["earn"] or {}).get("ok") else "🔵 " if o["earn"] else "⚪ ") + (o["earn"]["text"] if o["earn"] else "이익 자료 없음"),
              f"손절 {won(o['stop'])} · 3R {won(o['r3'])}",
              *[f"{s['name']} {s['pct']:g}%: {s['qty']:,}주({s['won'] / 1e4:,.0f}만 원), 총위험 {s['cr_after']:.1f}%" for s in o["size"]]]
    if F:
        L += ["", f"총위험 한도 {ev['CR_limit_pct']:g}% · 두 종목 이상이면 수량은 따로 산 경우입니다" if len(F) > 1 else f"총위험 한도 {ev['CR_limit_pct']:g}%"]
        if (m.get("x120") or 0) < 0 and m.get("r_below") is not None:
            L.append(f"🔵 코스피가 120일선보다 {abs(m['x120']):.1f}% 아래입니다. 이 구간의 정식 신호는 10년 평균 {m['r_below']:+.2f}R이었습니다.")
        L.append("종가로 확정됩니다. 마지막 20분에 바뀔 수 있습니다.")
    B = [f"{p['name']} {won(p['price'])}원: {p['alerts']['ma']}" for p in ev["positions"] if (p.get("alerts") or {}).get("ma")]
    if B:   # 3R 뒤 20일선 (2026-12-24)
        L += ["", f"📉 20일선 아래 {len(B)}"] + B
    T = [todo.line(p, o) for p in ev["positions"] for o in p.get("todo") or [] if not o.get("why")]
    if T:
        L += ["", f"📋 남은 할 일 {len(T)}"] + T
    L += ["", "출처: 네이버 현재가·일봉(비공식) · 판단은 본인이 합니다"]
    return "\n".join(L)


def due(now, sent):
    return now.weekday() < 5 and WINDOW[0] <= now.strftime("%H:%M") <= WINDOW[1] and "verdict" not in sent


def score(history):
    """지난 판정이 그날 확정 목록과 맞았나. history = 알림 기록의 verdicts [{date, formal: [코드]}] → {days, called, formal, both}."""
    days = called = real = both = 0
    for h in history or []:
        f = DATA / "bus" / h["date"] / "screener.json"
        if not f.exists():
            continue
        S = {x["code"] for x in json.loads(f.read_text(encoding="utf-8")).get("signals") or []}
        C = set(h["formal"])
        days += 1; called += len(C); real += len(S); both += len(S & C)
    return {"days": days, "called": called, "formal": real, "both": both}


if __name__ == "__main__":
    import risk
    t0 = time.time()
    e = risk.evaluate()
    v = judge(ev=e)
    print(json.dumps(v, ensure_ascii=False, indent=1))
    if v:
        print(message(v, e))
    print(f"[{time.time() - t0:.0f}초]")
