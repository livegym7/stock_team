#!/usr/bin/env python3
"""테마 순위 · 내러티브 스트림 (2026-12-31 사용자 확정, 표시만 — 매매 규칙 아님, Claude 토큰 0).

이익 추정치가 없는 테마(보안·양자·의료AI…)는 전략 보고서의 이익 기준에 걸리지 않고, 업종 분류로는 여러 업종에 흩어지고,
시총 2천억 아래 종목이 많아 업종 순위에도 잘 안 잡힌다. 그래서 네이버 테마를 소형주까지 넣어 따로 줄 세운다.

  순위 = 아래 셋의 백분위 평균 (종목 8개↑ 테마, '신규상장'처럼 이야기가 아닌 묶음은 뺌)
    ① 20거래일 수익률 가운데값 − 시장 가운데값  ② 20거래일 +20% 넘은 종목 비율  ③ 거래대금 비중이 60일 평균의 몇 배인가(최근 5일)
  판정(config/narrative.toml 테마): 주도 = 2주 연속 15위 안 · 올라오는 중 = 이번에 15위 안 · 지켜보기 = 30위 안 · 밀리는 중 = 30위 밖 1주 · 내림 = 2주 연속 30위 밖
    '힘 빠지는 중' = 15위 안이지만 최근 5거래일 종목 가운데값이 마이너스이고 시장보다 약함

  python3 tools/theme_rank.py update   # 굳은 거래일이 새로 생겼을 때만 시세를 받아 순위를 다시 계산 (웹 배포 회차마다 부름, 없으면 바로 끝)
  python3 tools/theme_rank.py show     # 지금 결과 요약

시세 = 네이버(비공식). 날마다 전 종목 등락률·거래대금 한 줄씩 data/cache/theme_px.json 에 이어 붙인다(약 30번 호출). 캐시가 없으면 저장소의 씨앗
(data/themes/seed.json.gz)에서 시작하고, 이틀 이상 비면 일봉으로 메운다. 저장소에 남는 것: members(테마 구성, 7일마다) · history(순위) · latest(화면 재료).
"""
import argparse
import gzip
import json
import re
import statistics as st
import sys
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import CACHE, CONFIG, DATA, http_get  # noqa: E402

KST = timezone(timedelta(hours=9))
DIR, PX, PART = DATA / "themes", CACHE / "theme_px.json", CACHE / "theme_px_part.json"
API = "https://m.stock.naver.com/api/stocks"
SISE = "https://api.finance.naver.com/siseJson.naver"
KEEP, MIN_N, IN, OUT = 66, 8, 15, 30          # 남겨 두는 거래일 · 테마 최소 종목 수 · '안' 순위 · '밖' 순위
SKIP = re.compile(r"신규상장|정치|인맥|대선|총선|지방선거|품절주|밸류업|지주사")   # 이야기가 아니라 모음인 테마


def _j(p, d):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return d


def _num(s):
    try:
        return float(str(s).replace(",", ""))
    except ValueError:
        return None


def bars(code, days):
    """일봉 → [[날짜, 종가, 거래대금(억)]] (수정주가)."""
    now = datetime.now(KST)
    t = http_get(SISE, {"symbol": code, "requestType": 1, "startTime": (now - timedelta(days=days)).strftime("%Y%m%d"), "endTime": now.strftime("%Y%m%d"), "timeframe": "day"}, timeout=8, retries=1).decode("utf-8", "ignore")
    return [[d, float(c), float(c) * float(v) / 1e8] for d, c, v in
            re.findall(r'\["(\d{8})",\s*[\d.]+,\s*[\d.]+,\s*[\d.]+,\s*([\d.]+),\s*([\d.]+)', t)]


def settled_days():
    """굳은 거래일 목록 (삼성전자 일봉 기준, 오늘은 20:05 뒤에만)."""
    now, d = datetime.now(KST), [b[0] for b in bars("005930", 110)]
    return d[:-1] if d and d[-1] == now.strftime("%Y%m%d") and now.strftime("%H%M") < "2005" else d


def members(max_age=7):
    """{테마: [코드…]} — 7일마다 새로 받음. 받다가 많이 빠지면 지난 것을 그대로 쓴다."""
    old = _j(DIR / "members.json", {})
    if old.get("at", "") > (datetime.now(KST) - timedelta(days=max_age)).strftime("%Y-%m-%d"):
        return old["themes"]
    try:
        G, p = [], 1
        while True:
            g = json.loads(http_get(f"{API}/theme", {"page": p, "pageSize": 100}))["groups"]
            G += g
            if len(g) < 100:
                break
            p += 1

        def one(g):
            out, p = [], 1
            while True:
                d = json.loads(http_get(f"{API}/theme/{g['no']}", {"page": p, "pageSize": 100}))
                out += [s["itemCode"] for s in d["stocks"]]
                if p * 100 >= d["totalCount"]:
                    return g["name"], out
                p += 1
        with ThreadPoolExecutor(4) as ex:
            T = dict(ex.map(one, G))
        if len(T) < 0.8 * len(old.get("themes") or {}):
            raise ValueError("테마가 너무 적음")
        DIR.mkdir(parents=True, exist_ok=True)
        (DIR / "members.json").write_text(json.dumps({"at": datetime.now(KST).strftime("%Y-%m-%d"), "source": "네이버 테마 (비공식)", "themes": T}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        return T
    except Exception as e:
        if old.get("themes"):
            print(f"테마 구성 받기 실패({e}) — 지난 것을 씀", file=sys.stderr)
            return old["themes"]
        raise


def snapshot(day):
    """그날 전 종목 {코드: (종가, 네이버 등락 %, 거래대금 억)} — 시세 날짜가 day인 종목만 (거래 정지 종목은 빠짐)."""
    get = lambda a: json.loads(http_get(f"{API}/marketValue/{a[0]}", {"page": a[1], "pageSize": 100}))  # noqa: E731
    out, first = {}, [get((m, 1)) for m in ("KOSPI", "KOSDAQ")]
    rest = [(m, p) for m, d in zip(("KOSPI", "KOSDAQ"), first) for p in range(2, -(-int(d["totalCount"]) // 100) + 1)]
    with ThreadPoolExecutor(4) as ex:
        pages = first + list(ex.map(get, rest))
    for s in (s for d in pages for s in d["stocks"]):
        px, c, v = _num(s.get("closePrice")), _num(s.get("fluctuationsRatio")), _num(s.get("accumulatedTradingValue"))
        if str(s.get("localTradedAt") or "")[:10].replace("-", "") == day and px and c is not None and v is not None:
            out[s["itemCode"]] = (px, c, v / 100)   # 백만 원 → 억
    return out


def store():
    d = _j(PX, None)
    if d:
        return d
    f = DIR / "seed.json.gz"
    return json.loads(gzip.decompress(f.read_bytes())) if f.exists() else {"days": [], "s": {}, "c": {}}


def fill(px, days, codes, budget=200):
    """빠진 거래일 채우기: 하루만 비고 그날이 마지막 거래일이면 전 종목 시세 한 줄, 아니면 일봉. s[코드] = [[등락 0.01%…], [거래대금 억…]] (days와 같은 길이, 없으면 null) · c[코드] = 마지막 종가."""
    miss = [d for d in days[-KEEP:] if d not in px["days"]]
    if not miss:
        return True
    if len(miss) == 1 and miss[0] == days[-1] and px["days"]:
        snap = snapshot(miss[0])
        if len(snap) < 1500:
            print(f"그날 시세가 {len(snap)}종목뿐 — 다음 회차에", file=sys.stderr)
            return False
        n = len(px["days"])
        for c in set(px["s"]) | set(snap):
            a, b = px["s"].setdefault(c, [[None] * n, [None] * n])
            x = snap.get(c)
            ch = None
            if x:   # 네이버 등락률은 정규장 종가 대비라 일봉(20시 마감)끼리 견준 값과 다르다 → 종가끼리 계산. 15%p 넘게 다르면 액면분할 같은 가격 조정이라 네이버 값을 씀
                old = px["c"].get(c)
                ch = (x[0] / old - 1) * 100 if old else x[1]
                ch = x[1] if abs(ch - x[1]) > 15 else ch
                px["c"][c] = x[0]
            a.append(None if ch is None else round(ch * 100))
            b.append(round(x[2], 1) if x else None)
        px["days"].append(miss[0])
    else:
        t0, want = time.time(), days[-KEEP:]
        part = _j(PART, {})   # 2,400종목을 한 회차에 다 못 받으므로(약 6분) 받은 만큼 적어 두고 다음 회차에 이어 받음
        new = part["s"] if part.get("day") == want[-1] else {}

        def one(c):
            if time.time() - t0 > budget:
                return c, None
            try:
                return c, bars(c, 110)
            except Exception:
                return c, None
        with ThreadPoolExecutor(5) as ex:
            for c, r in ex.map(one, [c for c in codes if c not in new]):
                if r:
                    ch = {r[i][0]: (round((r[i][1] / r[i - 1][1] - 1) * 10000), round(r[i][2], 1)) for i in range(1, len(r)) if r[i - 1][1] > 0}
                    new[c] = [[ch.get(d, (None, None))[0] for d in want], [ch.get(d, (None, None))[1] for d in want], r[-1][1]]
        if len(new) < 0.9 * len(codes):
            CACHE.mkdir(parents=True, exist_ok=True)
            PART.write_text(json.dumps({"day": want[-1], "s": new}, separators=(",", ":")), encoding="utf-8")
            print(f"일봉을 {len(new)}/{len(codes)}종목만 받음 — 다음 회차에", file=sys.stderr)
            return False
        px.update(days=want, s={c: v[:2] for c, v in new.items()}, c={c: v[2] for c, v in new.items()})
        PART.unlink(missing_ok=True)
    cut = max(0, len(px["days"]) - KEEP)
    if cut:
        px["days"] = px["days"][cut:]
        for v in px["s"].values():
            v[0], v[1] = v[0][cut:], v[1][cut:]
    CACHE.mkdir(parents=True, exist_ok=True)
    PX.write_text(json.dumps(px, separators=(",", ":")), encoding="utf-8")
    return True


def ret(px, c, i, n):
    """i번째 날까지 n거래일 수익률. 빈 날(거래 정지)은 0으로 보고, 절반 넘게 비면 뺀다."""
    s = px["s"].get(c)
    if not s or i - n + 1 < 0:
        return None
    w = s[0][i - n + 1:i + 1]
    if w[-1] is None or sum(x is None for x in w) * 2 > n:
        return None
    r = 1.0
    for x in w:
        r *= 1 + (x or 0) / 10000
    return r - 1


def rank(px, T, i):
    """i번째 날의 테마 순위 {테마: {rank, r20, up, mx, n}}."""
    def val(c, n):
        return sum(x or 0 for x in px["s"][c][1][max(0, i - n + 1):i + 1])
    r20 = {c: r for c in px["s"] if (r := ret(px, c, i, 20)) is not None}
    mk, v5, v60 = st.median(r20.values()), sum(val(c, 5) for c in px["s"]), sum(val(c, 60) for c in px["s"])
    o = {}
    for t, cs in T.items():
        cs = [c for c in cs if c in px["s"]]
        r = [r20[c] for c in cs if c in r20]
        if len(r) < MIN_N or SKIP.search(t):
            continue
        b = sum(val(c, 60) for c in cs) / v60
        o[t] = {"r20": round((st.median(r) - mk) * 100, 1), "up": round(sum(x > .2 for x in r) / len(r) * 100), "mx": round(sum(val(c, 5) for c in cs) / v5 / b, 2) if b else 0, "n": len(r)}
    pts = dict.fromkeys(o, 0)
    for k in ("r20", "up", "mx"):
        V = sorted(o[t][k] for t in o)
        for t in o:
            pts[t] += sum(v < o[t][k] for v in V) + sum(v == o[t][k] for v in V) / 2   # 같은 값은 같은 점수
    for j, t in enumerate(sorted(o, key=lambda t: (-pts[t], -o[t]["r20"]))):
        o[t]["rank"] = j + 1
    return o


def weekly(H, last):
    """순위 기록에서 주마다 마지막 날만 (이번 주는 지금까지의 마지막 날) → [(날짜, {테마: 순위})]."""
    W = {}
    for d in sorted(H):
        if d <= last:
            W[datetime.strptime(d, "%Y%m%d").isocalendar()[:2]] = d
    return [(d, H[d]) for d in sorted(W.values())]


def verdict(r, r5, m5):
    """r = 주별 순위(마지막이 지금, 없으면 999) · r5 = 종목 가운데값 5일 % · m5 = 시장 5일 %."""
    a, b = r[-1], r[-2] if len(r) > 1 else 999
    if a > OUT:
        return ("out", "내림") if b > OUT else ("dn", "밀리는 중")
    if a > IN:
        return "flat", "지켜보기"
    if r5 is not None and r5 < 0 and r5 < m5:
        return "dn", "주도, 힘 빠지는 중" if b <= IN else "올랐다가 쉬는 중"
    return "up", "주도" if b <= IN else "올라오는 중"


def talk(words, now):
    """최근 7일 · 그 앞 7일 채널 글 가운데 그 테마 낱말이 나온 글 비율(%)."""
    from tg_channel import recent_posts
    P, rx, mid = recent_posts(24 * 14), re.compile(words), (now - timedelta(days=7)).isoformat()
    out = []
    for part in ([p for p in P if p["time"] < mid], [p for p in P if p["time"] >= mid]):
        out.append(round(sum(bool(rx.search(p.get("text") or "")) for p in part) / len(part) * 100, 1) if part else None)
    return out


def build(px, T, H):
    now, i, day = datetime.now(KST), len(px["days"]) - 1, px["days"][-1]
    R, W = rank(px, T, i), weekly(H, day)
    C = tomllib.loads((CONFIG / "narrative.toml").read_text(encoding="utf-8")).get("themes") or []
    L = _j(DATA / "bus" / "lines.json", {}).get("as_of", "")
    S = _j(DATA / "bus" / f"{L[:4]}-{L[4:6]}-{L[6:]}" / "screener.json", {}) if L else {}
    watch = {x["code"]: x for k in ("running", "candidates", "watch") for x in S.get(k) or []}
    m5 = st.median(r for c in px["s"] if (r := ret(px, c, i, 5)) is not None) * 100
    seq = lambda t: [w[1].get(t, 999) for w in W]  # noqa: E731

    def weeks_in(t):
        n = 0
        for r in reversed(seq(t)):
            if r > IN:
                break
            n += 1
        return n
    rows = []
    for c in C:
        t = c["theme"]
        if t not in R:
            rows.append({"name": c["name"], "theme": t, "k": "flat", "v": "자료 없음"})
            continue
        r5 = [r for x in T[t] if (r := ret(px, x, i, 5)) is not None]
        r5 = round(st.median(r5) * 100, 1) if r5 else None
        k, v = verdict(seq(t), r5, m5)
        w = sorted((watch[x] for x in T[t] if x in watch), key=lambda x: -(x.get("rs") or 0))
        rows.append({"name": c["name"], "theme": t, "k": k, "v": v, "ranks": seq(t)[-6:], "weeks": weeks_in(t), **R[t], "r5": r5, "talk": talk(c["words"], now),
                     "stocks": [[x["code"], x["stock"]] for x in w[:3]], "n_watch": len(w)})
    mine = [set(T[c["theme"]]) for c in C if c["theme"] in T]
    new = [{"theme": t, "rank": o["rank"], "weeks": weeks_in(t), "r20": o["r20"]} for t, o in sorted(R.items(), key=lambda x: x[1]["rank"])
           if o["rank"] <= IN and weeks_in(t) >= 2 and all(c["theme"] != t for c in C) and all(len(m & set(T[t])) < len(T[t]) / 2 for m in mine)]
    return {"as_of": day, "made_at": now.strftime("%Y-%m-%d %H:%M"), "n_themes": len(R), "in": IN, "out": OUT, "m5": round(m5, 1), "rows": rows, "new": new[:5],
            "top": [{"theme": t, **o} for t, o in sorted(R.items(), key=lambda x: x[1]["rank"])[:30]], "source": "네이버 테마·등락·거래대금(비공식) · 채널 글 집계(2차 자료)"}


def update(budget=200):
    days, H = settled_days(), _j(DIR / "history.json", {"names": [], "days": {}})
    latest = _j(DIR / "latest.json", {})
    cfg = (CONFIG / "narrative.toml").read_text(encoding="utf-8")
    if latest.get("as_of") == days[-1] and all(c["theme"] in {r["theme"] for r in latest["rows"]} for c in tomllib.loads(cfg)["themes"]):
        return {"as_of": days[-1], "new": False}
    T, px = members(), store()
    if not fill(px, days, sorted({c for v in T.values() for c in v}), budget):
        return {"as_of": latest.get("as_of"), "new": False, "error": "시세를 다 받지 못함"}
    names = H["names"]
    full = {d: {names[j]: r for j, r in enumerate(v) if r} for d, v in H["days"].items()}
    for i, d in enumerate(px["days"]):   # 비어 있던 날까지 채움 (20일 수익률이 나오는 날부터)
        if i >= 59 and d not in full:
            full[d] = {t: o["rank"] for t, o in rank(px, T, i).items()}
    keep = {d for d, _ in weekly(full, days[-1])} | set(sorted(full)[-25:])   # 한 달 지난 날은 주말 값만
    full = {d: v for d, v in full.items() if d in keep}
    names = sorted({t for v in full.values() for t in v})
    out = build(px, T, full)
    DIR.mkdir(parents=True, exist_ok=True)
    (DIR / "history.json").write_text(json.dumps({"names": names, "days": {d: [full[d].get(t, 0) for t in names] for d in sorted(full)}}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    (DIR / "latest.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"as_of": out["as_of"], "new": True, "rows": [[r["name"], r["v"], r.get("rank")] for r in out["rows"]]}


def md():
    """전략 보고서 재료 (strategy_prep.md_summary가 부름)."""
    d = _j(DIR / "latest.json", {})
    if not d:
        return ""
    L = [f"## 내러티브 스트림 ({d['as_of']} · 네이버 테마 {d['n_themes']}개 중 순위 · 이익 스트림과 따로, 표시만)"]
    for r in d["rows"]:
        if "rank" in r:
            L.append(f"- {r['name']}: {r['v']} · 순위 {' → '.join(str(x) for x in r['ranks'])} · 15위 안 {r['weeks']}주 · 20일 +20%↑ {r['up']}% · 5일 {r['r5']}% · 채널 글 비중 {r['talk'][0]} → {r['talk'][1]}% · 감시 목록 {', '.join(x[1] for x in r['stocks'])}")
    L.append("새 후보(2주 연속 15위 안): " + (" · ".join(f"{x['theme']} {x['rank']}위({x['weeks']}주)" for x in d["new"]) or "없음"))
    return "\n".join(L)


def main():
    p = argparse.ArgumentParser(description="테마 순위 · 내러티브 스트림 (토큰 0)")
    s = p.add_subparsers(dest="cmd", required=True)
    u = s.add_parser("update")
    u.add_argument("--budget", type=int, default=200)
    s.add_parser("show")
    a = p.parse_args()
    print(json.dumps(update(a.budget), ensure_ascii=False) if a.cmd == "update" else md())


if __name__ == "__main__":
    main()
