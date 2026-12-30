#!/usr/bin/env python3
"""매매 복기 재료 (토큰 0, 주문 기능 없음, 2026-12-01 사용자 요청): 매수 한 건마다 '그날 알 수 있었던' 기술 데이터를 한 줄로 모은다.

  python3 tools/trade_features.py            # → data/trades/review_features.json (+ 요약 JSON 출력)
  python3 tools/trade_features.py --if-stale --out data/cache/review_features.json   # 웹 배포용: 새 매매 기록이 있거나 장 마감 뒤 첫 회차일 때만 다시 만듦

모으는 것(매수일 기준으로 다시 계산 — 선·평균은 어제까지의 봉, 산 날 값은 그날 봉):
  가격·이평선 / 기준가·최대 매물대·신고가 선 대비 위치 / 거래량 / 수급 오실레이터·직전 5일 수급 / 코스피·코스닥 위치·시장 폭 /
  업종 동행·주도 섹터 레이더 순위 / 컨센서스 변화 / 산 뒤의 움직임(가장 많이 오른·내린 폭, n일 뒤) / 기록(위험 금액·가설 여부)
계산은 감시 목록과 같은 함수(screener.analyze·max_zone·gate·today_events·industry_action, sector_radar.score_on, flow_osc.compute)를 쓴다.
한계: 일봉만(산 시각의 장중 흐름 없음) · 수급은 장 마감 확정치 · RS·업종은 지금 종목 목록·지금 업종 분류 기준 · 표본이 적어 패턴은 가설일 뿐.
숫자 정리일 뿐 매수·매도 판단이 아니다. 매매 규칙(2027-01-31까지 고정)에 쓰지 않는다. 출처: 네이버 증권(비공식).
"""
import bisect
import json
import statistics
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import flow_osc as FO  # noqa: E402
import naver_quote as NQ  # noqa: E402
import screener as S  # noqa: E402
from sector_map import custom_map  # noqa: E402
import sector_radar as SR  # noqa: E402
from common import DATA, load_toml, net_sell  # noqa: E402

OUT = DATA / "trades" / "review_features.json"
r1 = lambda x: None if x is None else round(x, 1)  # noqa: E731
pct = lambda a, b: None if not a or not b else round((a / b - 1) * 100, 1)  # noqa: E731


def ma(c, n, i):
    return sum(c[i - n + 1:i + 1]) / n if i >= n - 1 else None


def zone_band(rows, nb=10, merge=0.7):
    """screener.max_zone과 같은 계산 + 덩어리의 아래쪽 가격."""
    rows = rows[-S.ZONE_DAYS:]
    lo, hi = min(r["low"] for r in rows), max(r["high"] for r in rows)
    bs = (hi - lo) / nb
    b = [0.0] * nb
    for r in rows:
        b[min(nb - 1, max(0, int((r["close"] - lo) / bs)))] += r["volume"]
    k = b.index(max(b))
    hot = [j for j in (k - 1, k, k + 1) if 0 <= j < nb and b[j] >= b[k] * merge]
    return round(lo + min(hot) * bs), round(lo + (max(hot) + 1) * bs)


def index_feat(rows, day):
    ds = [r["date"] for r in rows]
    i = bisect.bisect_right(ds, day) - 1
    c = [r["close"] for r in rows]
    m20, m60, m120 = ma(c, 20, i), ma(c, 60, i), ma(c, 120, i)
    from common import regime_light_from_closes
    aft = lambda n: pct(c[i + n], c[i]) if i + n < len(c) else None  # noqa: E731
    return {"close": c[i], "x20": pct(c[i], m20), "x60": pct(c[i], m60), "x120": pct(c[i], m120), "light": regime_light_from_closes(c[:i + 1]),
            "day_chg": pct(c[i], c[i - 1]), "ret5": pct(c[i], c[i - 5]), "ret20": pct(c[i], c[i - 20]),
            "off_60d_high": pct(c[i], max(r["high"] for r in rows[i - 59:i + 1])), "after1": aft(1), "after3": aft(3), "after5": aft(5)}


def flows(code, day, buy_i_date):
    """수급: 오실레이터 위치(산 날 장 마감 기준과 전날 기준) · 산 날 전 5일 외국인·기관·개인 순매수(상장주식 대비 %)."""
    rows = sorted(FO.fetch_trend(code, 130), key=lambda r: r["d"])
    sh = FO.fetch_shares(code)
    if not rows or not sh:
        return {}
    upto = [r for r in rows if r["d"] <= day]
    prev = upto[:-1] if upto and upto[-1]["d"] == day else upto
    o, op = FO.compute({"rows": upto, "shares": sh}), FO.compute({"rows": prev, "shares": sh})
    p5 = prev[-5:]
    s = lambda k, rs: round(sum((r[k] or 0) for r in rs) / sh * 100, 3)  # noqa: E731
    streak = 0
    for r in reversed(prev):
        if r["f"] + r["i"] > 0:
            streak += 1
        else:
            break
    t = upto[-1] if upto and upto[-1]["d"] == day else None
    return {"osc_p_prev": op and op["p"], "osc_p_day": o and o["p"], "osc_rising": bool(op and len([x for x in op["osc"] if x is not None]) > 3 and op["osc"][-1] > op["osc"][-4]),
            "f5_pct": s("f", p5), "i5_pct": s("i", p5), "p5_pct": s("p", p5), "fi5_pct": round(s("f", p5) + s("i", p5), 3),
            "fi_buy_days5": sum(1 for r in p5 if r["f"] + r["i"] > 0), "fi_streak": streak,
            "day_f_pct": t and round(t["f"] / sh * 100, 3), "day_i_pct": t and round(t["i"] / sh * 100, 3)}


def stale(out):
    """다시 만들어야 하나: 결과 파일이 없거나, 그 뒤에 매매 기록이 생겼거나, 오늘 장 마감(16:10) 뒤로 아직 안 만들었으면."""
    try:
        made = json.loads(Path(out).read_text(encoding="utf-8"))["made_at"]
    except Exception:
        return True
    last = max((json.loads(x).get("at") or "")[:16].replace("T", " ") for x in (DATA / "trades" / "trades.jsonl").read_text(encoding="utf-8").splitlines() if x.strip())
    now = datetime.now(NQ.KST)
    return last > made or (now.strftime("%H:%M") >= "16:10" and made < now.strftime("%Y-%m-%d 16:10")) or made[:10] < (now.strftime("%Y-%m-%d") if now.strftime("%H:%M") >= "16:10" else "0")


def main():
    global OUT
    if "--out" in sys.argv:
        OUT = Path(sys.argv[sys.argv.index("--out") + 1])
    if "--if-stale" in sys.argv and not stale(OUT):
        print(json.dumps({"skip": "최신 — 다시 만들지 않음", "out": str(OUT)}, ensure_ascii=False))
        return
    rate = load_toml("account.toml").get("cost_rate", 0.0)
    L = [net_sell(json.loads(x), rate) for x in (DATA / "trades" / "trades.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]   # 매도 손익 = 비용 뺀 값 (2026-12-10)
    buys = [b for b in L if b["type"] == "buy" and b.get("book") != "addon"]
    sells = defaultdict(list)
    for s in L:
        if s["type"] == "sell" and s.get("book") != "addon":
            sells[s["code"]].append(s)
    data = SR.load_data("daily")                      # 시총 2천억↑ 전 종목 일봉 + 업종 묶음 (RS·업종 동행·레이더·시장 폭)
    days = sorted({r["date"] for d in data.values() for r in d["rows"][-80:]})
    kospi = NQ.daily("KOSPI", "코스피", 320)["rows"]
    kosdaq = NQ.daily("KOSDAQ", "코스닥", 320)["rows"]
    try:
        import consensus_hist as CH
        H = CH.load()
    except Exception:
        CH, H = None, {}
    members = defaultdict(list)
    for c, d in data.items():
        members[d["group"]].append(c)
    rs_cache, radar_cache = {}, {}

    def rs_on(day):
        if day not in rs_cache:
            raw = {}
            for c, d in data.items():
                i = d["idx"].get(day)
                if i is not None and i >= 250:
                    cl = [x["close"] for x in d["rows"][:i + 1]]
                    v = S.rs_raw(cl)
                    if v is not None:
                        raw[c] = v
            order = sorted(raw.values())
            rs_cache[day] = {k: round(bisect.bisect_right(order, x) / len(order) * 99) for k, x in raw.items()}
        return rs_cache[day]

    def radar(day):
        if day not in radar_cache:
            radar_cache[day] = {x["group"]: x for x in SR.score_on(data, day)}
        return radar_cache[day]

    def breadth(day):
        a = n = nh = 0
        for d in data.values():
            i = d["idx"].get(day)
            if i is None or i < 61:
                continue
            c = [x["close"] for x in d["rows"][i - 19:i + 1]]
            n += 1
            a += c[-1] > sum(c) / 20
            nh += d["rows"][i]["high"] > max(x["high"] for x in d["rows"][i - 60:i])
        return {"above20_pct": round(a / n * 100) if n else None, "new_high60_n": nh}

    out, used = [], defaultdict(int)
    for b in buys:
        code = b["code"]
        rows = data[code]["rows"] if code in data else S.fetch_daily(code)
        ds = [r["date"] for r in rows]
        want = b["date"].replace("-", "")
        i = bisect.bisect_right(ds, want) - 1
        day = ds[i]
        p = b["price"]
        t, c = rows[i], [r["close"] for r in rows]
        h, lo, v = [r["high"] for r in rows], [r["low"] for r in rows], [r["volume"] for r in rows]
        hist, prevrows = rows[:i + 1], rows[:i]
        prev = S.analyze(prevrows)
        base = prev.get("base") or {}
        ev, vr = S.today_events(hist, prev)
        rs = rs_on(day).get(code)
        info = {"market_cap_eok": 99999}
        checks, extra = S.gate(hist, info, rs)
        g = data[code]["group"] if code in data else custom_map().get(code)     # 일봉 80개 미만(신규 상장)은 업종 분류표에서
        xs = [data[x]["rows"][data[x]["idx"][day]]["close"] / data[x]["rows"][data[x]["idx"][day] - 1]["close"] - 1
              for x in members.get(g, []) if x != code and data[x]["idx"].get(day, 0) > 0]
        ia, share, med = S.industry_action(xs) if xs else ("확인 불가", None, None)
        zb = zone_band(prevrows) if len(prevrows) >= 60 else (None, None)
        at = lambda k: c[k] if k >= 0 else None  # noqa: E731  상장 초기 종목은 봉이 모자라면 빈칸 (2026-12-30, 인터엑스)
        hi60, hi240, hi250 = (max(h[i - 60:i]), max(h[max(0, i - 240):i]), max(h[max(0, i - 250):i])) if i >= 60 else (None, None, None)
        tr = [max(h[k], c[k - 1]) - min(lo[k], c[k - 1]) for k in range(i - 14, i)] if i >= 15 else []
        atr = sum(tr) / 14 / c[i - 1] * 100 if tr else None
        rng = t["high"] - t["low"]
        m = {n: ma(c, n, i - 1) for n in (5, 10, 20, 60, 120)}          # 이평선은 어제까지의 봉
        vol50 = sum(v[i - 50:i]) / 50 if i >= 50 else None
        brk = bool(base and t["close"] > base["pivot"] and vr and vr >= S.RULES["breakout_vol"])
        setups = [s for s in prev.get("setups", []) if s in "ABCDEF"]
        miss = [k for k, ok in {**checks, "1stage 상승": (base.get("stage1_pct") if base else prev.get("run_pct", 0)) >= S.RULES["min_stage1"]}.items() if not ok]
        gate_ok = not any(k in miss for k in S.RULES["gate_must"]) and len(miss) <= S.RULES["gate_allow_miss"]
        zone_brk = bool(zb[1] and c[i - 1] <= zb[1] < t["close"] and vr and vr >= S.RULES["breakout_vol"])
        kind = ("정식 돌파" if brk and setups and gate_ok and ia == "동반 상승" else "돌파(조건 미달)" if brk else
                "매물대 돌파" if zone_brk else "포켓피봇" if "G" in ev else "없음")
        # 산 뒤
        ss = sells.get(code, [])
        k0 = used[code]
        sold = None
        q = b["qty"]
        acc = []
        while k0 < len(ss) and q > 0 and ss[k0]["date"] >= b["date"]:
            acc.append(ss[k0]); q -= ss[k0]["qty"]; k0 += 1
        used[code] = k0
        if acc and q <= 0:
            sold = acc[-1]
        aft = rows[i + 1:]
        risk = p - b["stop"]
        xi = bisect.bisect_right(ds, sold["date"].replace("-", "")) - 1 if sold else None
        hold = rows[i + 1:(xi + 1 if sold else len(rows))]
        post = rows[xi + 1:xi + 11] if sold else []
        ki = [r["date"] for r in kospi]
        kc = [r["close"] for r in kospi]
        kk = bisect.bisect_right(ki, day) - 1
        fwd = lambda n: pct(c[i + n], p) if i + n < len(c) else None  # noqa: E731
        kf = lambda n: pct(kc[kk + n], kc[kk]) if kk + n < len(kc) else None  # noqa: E731
        ex5 = None if fwd(5) is None or kf(5) is None else round(fwd(5) - kf(5), 1)
        rr = sold["r"] if sold else round((c[-1] - p) / risk, 2)
        cons = CH.at(code, day, H) if CH else None
        rd = radar(day).get((g or "").replace("네이버:", ""))
        d5 = days[max(0, days.index(day) - 5)] if day in days else None
        rd5 = radar(d5).get((g or "").replace("네이버:", "")) if d5 else None
        # 청산 시점 (2026-12-02 사용자 요청 — 거래 카드: 진입뿐 아니라 팔 때의 자리·수급·그 뒤 움직임도)
        exitf = None
        if sold:
            xp = sold["price"]
            xa = S.analyze(rows[:xi]) if xi > 60 else {}
            xb = xa.get("base") or {}
            pe = lambda n: pct(c[xi + n], xp) if xi + n < len(c) else None  # noqa: E731
            post20 = rows[xi + 1:xi + 21]
            exitf = {"date": sold["date"], "price": xp, "reason": sold.get("reason") or sold.get("note"), "sells": [{"date": x["date"], "qty": x["qty"], "price": x["price"], "r": x.get("r"), "pnl_won": x.get("pnl_won"), "reason": x.get("reason") or x.get("note")} for x in acc],
                     "pnl_won": sum((x.get("pnl_won") or 0) for x in acc), "ret_pct": round(sum((x.get("pnl_won") or 0) for x in acc) / max(1, p * sum(x["qty"] for x in acc)) * 100, 2),   # 비용 뺀 수익률 (2026-12-10)
                     "day_chg": pct(c[xi], c[xi - 1]), "x20": pct(xp, ma(c, 20, xi - 1)), "x60": pct(xp, ma(c, 60, xi - 1)), "vs_buy_pivot": pct(xp, base.get("pivot")),
                     "pivot_then": xb.get("pivot"), "vs_hi60": pct(xp, max(h[xi - 60:xi])) if xi >= 60 else None, "vol_ratio": round(v[xi] / (sum(v[xi - 50:xi]) / 50), 2) if xi >= 50 and sum(v[xi - 50:xi]) else None,
                     "flow": flows(code, ds[xi], ds[xi]), "kospi": index_feat(kospi, ds[xi]),
                     "post": {"d5": pe(5), "d20": pe(20), "high20_vs_exit": pct(max(x["high"] for x in post20), xp) if post20 else None,
                              "low20_vs_exit": pct(min(x["low"] for x in post20), xp) if post20 else None,
                              "back_above_buy": any(x["close"] > p for x in post20) if post20 else None, "days_seen": len(post20)}}
        mfe_i = max(range(len(hold)), key=lambda k: hold[k]["high"]) if hold else None
        row = {
            "decision": b.get("decision") or {}, "exit": exitf, "mfe_day": (mfe_i + 1) if mfe_i is not None else None,
            "stops": [{"date": x["date"], "stop": x.get("stop"), "from": x.get("stop_then")} for x in L if x["type"] == "stop" and x.get("code") == code and x["date"] >= b["date"] and (not sold or x["date"] <= sold["date"])],
            "name": b["name"], "code": code, "buy_date": b["date"], "bar_date": day, "seed": bool(b.get("seed")),
            "note": ("일지 시작 보유분 — 실제 매수일 불확실" if b.get("seed") else "기록일이 휴장일 — 직전 거래일 봉으로 계산" if day != want else None),
            "result": {"status": "끝남" if sold else "보유 중", "r": rr, "win": rr > 0, "exit_date": sold and sold["date"], "hold_days": (xi - i) if sold else len(aft)},
            "price": {"buy": p, "close": t["close"], "day_chg": pct(t["close"], c[i - 1]), "gap": pct(t["open"], c[i - 1]),
                      "buy_pos_in_range": round((p - t["low"]) / rng * 100) if rng else None, "dcr": round((t["close"] - t["low"]) / rng * 100) if rng else None,
                      "x5": pct(p, m[5]), "x10": pct(p, m[10]), "x20": pct(p, m[20]), "x60": pct(p, m[60]), "x120": pct(p, m[120]),
                      "ma20_slope5": pct(m[20], ma(c, 20, i - 6)), "ma60_slope10": pct(m[60], ma(c, 60, i - 11)),
                      "aligned_day": checks["정배열(일봉)"], "aligned_week": checks["정배열(주봉)"],
                      "above_ma_n": sum(1 for n in (5, 10, 20, 60, 120) if m[n] and p > m[n]),
                      "pre5": pct(c[i - 1], at(i - 6)), "pre20": pct(c[i - 1], at(i - 21)), "pre60": pct(c[i - 1], at(i - 61)),
                      "off_52w_high": pct(p, hi250), "from_52w_low": pct(p, min(lo[max(0, i - 250):i])),
                      "atr14_pct": r1(atr), "stop_in_atr": round((risk / p * 100) / atr, 2) if atr else None},
            "levels": {"pivot": base.get("pivot"), "buy_vs_pivot": pct(p, base.get("pivot")), "close_vs_pivot": pct(t["close"], base.get("pivot")),
                       "base_days": base.get("days"), "base_depth": base.get("depth_pct"), "giveback": base.get("giveback_pct"), "stage1": base.get("stage1_pct", prev.get("run_pct")),
                       "no_base": not base, "setups": setups, "gate_miss": miss, "rs": rs,
                       "zone_low": zb[0], "zone_top": zb[1], "buy_vs_zone_top": pct(p, zb[1]),
                       "zone_pos": None if not zb[1] else "위" if p > zb[1] else "안" if p >= zb[0] else "아래",
                       "buy_vs_hi60": pct(p, hi60), "close_over_hi60": t["close"] > hi60 if hi60 else None, "buy_vs_hi240": pct(p, hi240), "close_over_hi250": t["close"] > hi250 if hi250 else None,
                       "signal": kind, "events": ev},
            "volume": {"ratio": vr, "value_eok": round(t["close"] * t["volume"] / 1e8), "value20_eok": extra["value20_eok"], "dryup": base.get("vol_dryup"),
                       "pre5_ratio": round(sum(v[i - 5:i]) / 5 / vol50, 2) if vol50 else None},
            "flow": flows(code, day, day),
            "market": {"kospi": index_feat(kospi, day), "kosdaq": index_feat(kosdaq, day), **breadth(day)},
            "sector": {"group": g, "ia": ia, "ia_up_share": share, "ia_median": med, "radar_rank": rd and rd["rank"], "radar_score": rd and rd["score"],
                       "radar_rank_5d_ago": rd5 and rd5["rank"], "radar_n": len(radar(day))},
            "fund": cons and {"op_m1": cons.get("op_m1"), "op_m3": cons.get("op_m3"), "eps_growth": pct(cons.get("eps"), cons.get("prev_eps")) if (cons.get("prev_eps") or 0) > 0 else None},
            "after": {"d1": fwd(1), "d3": fwd(3), "d5": fwd(5), "d10": fwd(10), "excess5_vs_kospi": ex5,
                      "mfe_hold_pct": pct(max([x["high"] for x in hold] + [p]), p), "mae_hold_pct": pct(min([x["low"] for x in hold] + [p]), p),
                      "mfe_hold_r": round((max([x["high"] for x in hold] + [p]) - p) / risk, 2),
                      "mfe_all_pct": pct(max([x["high"] for x in aft] + [p]), p), "mae_all_pct": pct(min([x["low"] for x in aft] + [p]), p),
                      "post_exit10_high_vs_buy": pct(max(x["high"] for x in post), p) if post else None,
                      "post_exit10_low_vs_exit": pct(min(x["low"] for x in post), sold["price"]) if post else None,
                      "now_vs_buy": pct(c[-1], p)},
            "record": {"qty": b["qty"], "stop": b["stop"], "risk_won": round(risk * b["qty"]), "risk_pct": b.get("risk_pct_of_account"),
                       "has_theme": bool((b.get("decision") or {}).get("theme")), "has_thesis": bool((b.get("decision") or {}).get("thesis")),
                       "has_invalid": bool((b.get("decision") or {}).get("invalid")), "same_day_buys": sum(1 for x in buys if x["date"] == b["date"]), "tags": b.get("tags") or []},
        }
        out.append(row)
    # 정식 신호 가운데 사지 않은 것과 그 뒤 결과 — 기간 정산의 '놓친 것' (비교 자료, 2026-12-02)
    sigs = []
    for f in sorted((DATA / "bus").glob("*/screener.json")):
        try:
            W = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        for x in filter(S.is_formal, W.get("signals") or []):   # 기준가 돌파만 (2026-12-24)
            d = data.get(x["code"])
            i = d and d["idx"].get(W.get("as_of"))
            if i is None:
                continue
            cc = [r["close"] for r in d["rows"]]
            nxt = d["rows"][i + 1]["date"] if i + 1 < len(cc) else None
            day_ = f"{W['as_of'][:4]}-{W['as_of'][4:6]}-{W['as_of'][6:]}"
            nx_ = nxt and f"{nxt[:4]}-{nxt[4:6]}-{nxt[6:]}"
            got = any(b["code"] == x["code"] and b["date"] in (day_, nx_) for b in buys)
            held = any(r["code"] == x["code"] and r["buy_date"] < day_ and (not r.get("exit") or r["exit"]["date"] >= day_) for r in out)   # 신호 전에 이미 들고 있던 종목 (2026-12-02: 코스맥스 11/25가 '안 삼'으로 잘못 보였음)
            aft_ = d["rows"][i + 1:]
            stop_ = cc[i] * (1 - S.RULES["one_r"])
            sigs.append({"date": day_, "name": x["stock"], "code": x["code"], "close": cc[i], "bought": got, "held": held,
                         "d5": pct(cc[i + 5], cc[i]) if i + 5 < len(cc) else None, "d20": pct(cc[i + 20], cc[i]) if i + 20 < len(cc) else None,
                         "now": pct(cc[-1], cc[i]), "mfe": pct(max([r["high"] for r in aft_] + [cc[i]]), cc[i]),
                         "stopped": any(r["low"] <= stop_ for r in aft_), "days": len(aft_)})
    res = {"signals": sigs, "made_at": datetime.now(NQ.KST).strftime("%Y-%m-%d %H:%M"), "source": "네이버 증권 일봉·투자자 동향(비공식) · 계산은 감시 목록과 같은 함수",
           "limits": ["일봉만 사용(산 시각의 장중 흐름 없음)", "RS·업종 묶음은 지금 종목 목록·지금 분류 기준", "수급은 장 마감 확정치", "표본이 적어 패턴은 가설일 뿐 — 매매 규칙 아님"],
           "n": len(out), "rows": out}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"saved": str(OUT), "n": len(out), "made_at": res["made_at"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
