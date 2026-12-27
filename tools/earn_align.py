#!/usr/bin/env python3
"""부록 · 이익 + 주봉 정배열 목록 (토큰 0, 2026-12-26 사용자 요청 — 표시만, 매매 규칙 아님).

  python3 tools/earn_align.py            # JSON 출력 (웹 배포가 D.earn_align으로 실음)

책 원고 「주도주 교체의 법칙」의 조건을 그때 알 수 있는 값으로 옮긴 것(검증실 backtest_long.py --align과 같은 정의):
  이익 ○   = (분기) 발표된 가장 최근 분기 영업이익이 1년 전 같은 분기보다 +20%↑ 이거나 흑자 전환  → 항목의 eq
             (연간) 발표된 최근 4개 분기 합이 그 1년 전 4개 분기 합보다 +20%↑ 이거나 흑자 전환      → 항목의 ey  (화면이 버튼으로 바꿔 봄, 둘 중 하나라도 ○면 목록에 실음)
             (data/fin/quarters.json = DART 보고서 정리 + data/cache/fund = 네이버 재무 최근 6분기, 추정 분기는 뺌 — web_build.quarter_hist)
  정배열 ○ = 주봉 종가의 4주 > 13주 > 26주 > 52주 평균 (일봉 400봉으로 주봉을 만듦 — 감시 목록과 같은 일봉 캐시, 굳은 봉만)
  대상     = screener.universe_pool과 같은 시총 2천억↑ 개별 종목(sector_radar.load_data)
참고 칸: 업종 13주 수익률 순위(시총 2천억↑ · 3종목↑ 업종의 가운데값, 10위 안이 비교 자료에서 나았음) · 코스피 120일선.
정배열이 이어진 주 수는 일봉 400봉(약 82주)에서 52주선을 뺀 약 30주까지만 셀 수 있다(그 이상은 '30주+').
결과: {made_at, as_of, kospi: {above120, close, ma120}, n_universe, n_earn, n_align, items: [...], sectors: [[업종, 순위, 13주 %], …]}
"""
import json
import statistics as st
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DATA  # noqa: E402
from screener import KST  # noqa: E402

GROW = 20          # 이익 ○ 문턱(%) — 검증실과 같음
TOP = 10           # 업종 순위 문턱
NEW_WEEKS = 4      # 이 주 수 안에 갖춘 것은 '새로'


def weekly(rows):
    out, cur = [], None
    for r in rows:
        k = datetime.strptime(r["date"], "%Y%m%d").isocalendar()[:2]
        if k != cur:
            out.append(r["close"]); cur = k
        else:
            out[-1] = r["close"]
    return out


def aligned(w, j):
    if j < 51:
        return None
    m = [sum(w[j - n + 1:j + 1]) / n for n in (4, 13, 26, 52)]
    return m[0] > m[1] > m[2] > m[3]


def earn(q):
    """분기 목록 [[분기, 매출, 영업이익, 추정?]] → 발표된 최근 분기의 1년 전 대비. {p, op, pop, g(% 또는 None), turn, ok}"""
    A = [x for x in q if not x[3] and x[2] is not None]
    if not A:
        return None
    cur = A[-1]
    base = next((x for x in A if x[0] == f"{int(cur[0][:4]) - 1}{cur[0][4:]}"), None)
    if not base:
        return None
    op, pop = cur[2], base[2]
    turn = pop <= 0 < op
    g = round((op / pop - 1) * 100) if pop > 0 else None
    return {"p": cur[0], "op": op, "pop": pop, "g": g, "turn": turn, "ok": bool(turn or (g is not None and op > 0 and g >= GROW))}


def earn_ttm(q):
    """발표된 최근 4개 분기 영업이익 합 ÷ 그 1년 전 4개 분기 합 (책은 연간 이익을 봄 — 검증실 --align --earn ttm과 같은 정의). 분기가 이어져 있어야 한다."""
    A = [x for x in q if not x[3] and x[2] is not None]
    D = {x[0]: x[2] for x in A}
    if len(A) < 8:
        return None
    L4 = [x[0] for x in A[-4:]]
    P4 = [f"{int(p[:4]) - 1}{p[4:]}" for p in L4]
    y, m = int(L4[-1][:4]), int(L4[-1][5:])
    want = [f"{y - (1 if m - 3 * i <= 0 else 0)}.{(m - 3 * i - 1) % 12 + 1:02d}" for i in range(3, -1, -1)]
    if L4 != want or any(p not in D for p in P4):
        return None
    op, pop = sum(D[p] for p in L4), sum(D[p] for p in P4)
    turn = pop <= 0 < op
    g = round((op / pop - 1) * 100) if pop > 0 else None
    return {"p": L4[-1], "op": op, "pop": pop, "g": g, "turn": turn, "ok": bool(turn or (g is not None and op > 0 and g >= GROW))}


def build():
    import screener as S
    import sector_radar
    import web_build
    data = sector_radar.load_data()
    try:
        fq = json.loads((DATA / "fin" / "quarters.json").read_text(encoding="utf-8")).get("items") or {}
    except Exception:
        fq = {}
    try:
        from new_highs import universe_info
        info = universe_info()
    except Exception:
        info = {}
    try:
        from new_highs import rs_map
        rsm = rs_map({c: d["rows"] for c, d in data.items()})
    except Exception:
        rsm = {}
    W, sec = {}, {}
    for c, d in data.items():
        rows = S.settled(d["rows"])
        w = weekly(rows)
        if len(w) < 15:
            continue
        W[c] = (w, rows)
        sec.setdefault(d["group"], []).append(w[-1] / w[-14] - 1)
    med = {g: st.median(v) for g, v in sec.items() if len(v) >= 3}
    rank = {g: i + 1 for i, g in enumerate(sorted(med, key=lambda g: -med[g]))}
    items, n_earn, n_earn_y, n_align, as_of = [], 0, 0, 0, ""
    for c, (w, rows) in W.items():
        d = data[c]; as_of = max(as_of, rows[-1]["date"])
        qh = web_build.quarter_hist(c, fq)
        e, ey = earn(qh), earn_ttm(qh)
        j = len(w) - 1
        al = aligned(w, j)
        okq, oky = bool(e and e["ok"]), bool(ey and ey["ok"])
        n_earn += okq; n_earn_y += oky; n_align += bool(al)
        if not (al and (okq or oky)):
            continue
        pk = lambda v: {k: v[k] for k in ("p", "op", "pop", "g", "turn", "ok")} if v else None  # noqa: E731
        n = 0
        while aligned(w, j - n):
            n += 1
        capped = aligned(w, j - n) is None      # 52주선을 셀 수 없는 데까지 이어짐
        g = d["group"]; u = info.get(c) or {}
        prev = rows[-2]["close"] if len(rows) > 1 else None
        items.append({"code": c, "name": d["name"], "group": g.replace("네이버:", ""), "close": rows[-1]["close"],
                      "chg": round((rows[-1]["close"] / prev - 1) * 100, 2) if prev else None, "rs": u.get("rs") if u.get("rs") is not None else rsm.get(c), "cap": u.get("cap"),
                      "pool": bool(u.get("pool")), "held": bool(u.get("held")),
                      "eq": pk(e), "ey": pk(ey),
                      "weeks": n, "weeks_cap": capped, "new": n <= NEW_WEEKS,
                      "r13": round((w[-1] / w[-14] - 1) * 100, 1), "sec_rank": rank.get(g), "sec_r13": round(med[g] * 100, 1) if g in med else None,
                      "sec_ok": bool(rank.get(g) and rank[g] <= TOP)})
    items.sort(key=lambda x: (not x["sec_ok"], x["sec_rank"] or 999, x["weeks"]))
    kos = None
    try:
        import sector_etf
        k = [r["close"] for r in sector_etf.daily("KOSPI", "코스피", 200)["rows"]]
        ma = sum(k[-120:]) / 120
        kos = {"close": round(k[-1], 2), "ma120": round(ma, 2), "above120": k[-1] > ma, "gap": round((k[-1] / ma - 1) * 100, 1)}
    except Exception:
        pass
    return {"made_at": datetime.now(KST).isoformat(timespec="minutes"), "as_of": as_of, "kospi": kos, "n_universe": len(W), "n_earn": n_earn, "n_earn_y": n_earn_y, "n_align": n_align,
            "n_sectors": len(rank), "rule": {"grow": GROW, "top": TOP, "new_weeks": NEW_WEEKS}, "items": items,
            "sectors": [[g.replace("네이버:", ""), rank[g], round(med[g] * 100, 1)] for g in sorted(rank, key=rank.get)[:TOP]]}


if __name__ == "__main__":
    print(json.dumps(build(), ensure_ascii=False))
