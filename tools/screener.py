"""감시 목록 만들기 (저녁 실행): 시총 2,000억↑ 종목을 훑어 공통 관문 → 셋업 판정 → 돌파 기준가·알림가·1R 계산.

규칙은 docs/setups.md. 숫자는 아래 RULES에 모아 두었다 (사용자 확정값 표시).
데이터: 네이버 일봉(수정주가) 1년치를 종목마다 1번 받는다 (약 1,100번 호출, 몇 분 걸림).
같은 날 다시 실행하면 data/cache/daily/에 받아 둔 것을 쓴다.

사용법:
    python3 tools/screener.py                    # 전체 훑기 → data/bus/오늘/screener.json + 요약 출력
    python3 tools/screener.py --stock 005930     # 한 종목만 자세히 (판정 확인용)
    python3 tools/screener.py --send             # 끝나고 텔레그램으로 감시 목록 보내기

장중에 실행하면 오늘 봉이 아직 확정되지 않은 값이다. 저녁(장마감 후) 실행이 기준.
판정은 규칙 대입 결과일 뿐 매수·매도 추천이 아니다.
"""
import argparse
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from common import CACHE, DATA, ROOT, http_get
from universe import load as load_universe

KST = timezone(timedelta(hours=9))
SISE = "https://api.finance.naver.com/siseJson.naver"

RULES = {
    "min_mcap_eok": 2000,       # 사용자 확정
    "min_value_eok": 100,       # 20일 평균 하루 거래대금, 사용자 확정
    "max_off_high": -50,        # 52주 고점 대비 %, 사용자 확정
    "min_rs": 70,               # RS 백분위 [책]
    "min_stage1": 50,           # 1stage 상승률 % [책]
    "max_giveback": 60,         # 조정이 1stage 상승분의 몇 %까지 (책 50% → 60%, 사용자 확정 2026-11-03: 깡토 실제 매매 사례)
    "gate_allow_miss": 1,       # 돌파: 관문 7개 중 1개까지 미달 허용 (사용자 요청 2026-11-03, 백테스트로 선택)
    "gate_allow_miss_pp": 0,    # 포켓피봇: 미달 허용 안 함 (허용하면 성적 나빠짐)
    "gate_must": ("시총", "거래대금", "RS"),  # 미달 허용과 상관없이 꼭 통과해야 하는 관문
    "min_base_days": 5,         # 조정 최소 1주, 사용자 확정
    "breakout_vol": 1.5,        # 돌파 거래량 (50일 평균 대비) [기본값]
    "alert_gap": 0.02,          # 알림가 = 기준가 -2% [책]
    "one_r": 0.08,              # 1R = 손절 8%, 사용자 확정 (책 예시는 7%)
    "ma": (20, 60, 120),        # 정배열 이평선 [기본값]
}


# 인더스트리 액션 (사용자 확정 2026-11-03: 돌파 신호의 필수 조건, 포켓피봇은 제외)
# 같은 업종(config/sector_map.csv custom → 없으면 네이버 업종, 시총 2천억↑) 종목 중
# 40% 이상이 +2%↑ 이거나 업종 중앙값이 +1.5%↑ 이면 '동반 상승'. 비교할 종목이 3개 미만이면 '확인 불가'(=통과 못 함).
ZONE_DAYS = 240   # 최대 매물대의 봉 수 = 웹 차트 표시 기간 (2026-12-08 사용자 확정: 200 → 240, 화면 차트도 240일)
NH_DAYS = 60   # 신고가 선의 기간(표시용): 매매 보드 · 신고가 탭 모두 60일 (2026-11-25 통일)
IA_RULE = {"up": 0.02, "min_up_share": 40, "min_median": 1.5, "min_peers": 3}


def industry_action(changes):
    """같은 업종 다른 종목들의 등락률(소수, 0.02=+2%) → (판정, +2%↑ 비율 %, 중앙값 %)."""
    import statistics
    if len(changes) < IA_RULE["min_peers"]:
        return "확인 불가", None, None
    share = round(sum(1 for x in changes if x >= IA_RULE["up"]) / len(changes) * 100)
    med = round(statistics.median(changes) * 100, 1)
    ok = share >= IA_RULE["min_up_share"] or med >= IA_RULE["min_median"]
    return ("동반 상승" if ok else "나 홀로"), share, med


# ---------- 데이터 ----------
def fetch_daily(code, days=400, box="daily"):
    """일봉 1년여치. box = 캐시 폴더 — 시총 2천억 미만 신규 상장은 "daily_new"에 따로 둔다("daily" 폴더 전체가 RS 백분위의 모집단이라 섞이면 RS가 바뀜, 2026-12-28). 같은 날 받은 캐시가 있으면 그걸 쓴다. 거래정지일(가격 0)은 뺀다."""
    now = datetime.now(KST)
    today = now.strftime("%Y%m%d")
    path = CACHE / box / f"{code}.json"
    if path.exists():
        d = json.loads(path.read_text())
        got = datetime.fromisoformat(d["fetched_at"]) if "fetched_at" in d else None
        # 같은 날 받은 것만 재사용. 단 오늘 봉이 바뀌는 고비(15:40 정규장 마감 · 20:05 시간외·대체거래소 마감)를 사이에 두고 받은 것은 새로 받는다.
        # 네이버 일봉의 '오늘 종가'는 20시 마감 가격으로 굳는다(2026-11-24 확인: 삼현 15:30 63,000 → 20:00 60,300) → 감시 목록은 20:05 뒤에만 오늘 봉을 쓴다(main의 cut)
        marks = [now.replace(hour=15, minute=40, second=0, microsecond=0), now.replace(hour=20, minute=5, second=0, microsecond=0)]
        if got and got.strftime("%Y%m%d") == today and not any(got < m <= now for m in marks):
            return d["rows"]
    start = (datetime.now(KST) - timedelta(days=int(days * 1.5))).strftime("%Y%m%d")
    for attempt in range(3):
        try:
            raw = http_get(SISE, {"symbol": code, "requestType": 1, "timeframe": "day",
                                  "startTime": start, "endTime": today}).decode("utf-8", "replace")
            break
        except Exception:
            if attempt == 2:
                return []
            time.sleep(2)
    rows = []
    for line in re.findall(r"\[\"(\d{8})\",\s*([^\]]+)\]", raw):
        vals = [float(x) for x in line[1].split(",")[:5]]
        o, h, l, c, v = vals
        if o and h and l and c:
            rows.append({"date": line[0], "open": o, "high": h, "low": l, "close": c, "volume": v})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"fetched_at": now.isoformat(timespec="seconds"), "rows": rows}))
    return rows


# ---------- 계산 도우미 ----------
def sma(a, n, end=None):
    end = len(a) if end is None else end
    return sum(a[end - n:end]) / n if end >= n else None


def ret(c, n):
    return c[-1] / c[-1 - n] - 1 if len(c) > n else None


def weekly_closes(rows):
    out, key = [], None
    for r in rows:
        d = date(int(r["date"][:4]), int(r["date"][4:6]), int(r["date"][6:]))
        k = d.isocalendar()[:2]
        if k == key:
            out[-1] = r["close"]
        else:
            out.append(r["close"]); key = k
    return out


def volume_zones(rows, nb=40):
    """거래대금 매물대: 평균의 1.5배 넘는 가격 칸을 붙여서 구간으로 (옛 chart.py와 같은 방식)."""
    lo, hi = min(r["low"] for r in rows), max(r["high"] for r in rows)
    if hi <= lo:
        return []
    step = (hi - lo) / nb
    b = [0.0] * nb
    for r in rows:
        a, c = r["low"], r["high"]
        for i in range(max(0, int((a - lo) / step)), min(nb, int((c - lo) / step) + 1)):
            ov = min(c, lo + (i + 1) * step) - max(a, lo + i * step)
            if ov > 0 and c > a:
                b[i] += r["volume"] * (a + c) / 2 * ov / (c - a)
    avg = sum(b) / nb
    zones, cur = [], None
    for i in range(nb):
        if b[i] >= 1.5 * avg:
            if cur and i == cur[1] + 1:
                cur[1] = i
            else:
                cur = [i, i]; zones.append(cur)
    return [(round(lo + a * step), round(lo + (z + 1) * step)) for a, z in zones]


def max_zone(rows, nb=10, merge=0.7):
    """최대 매물대 = 웹 차트(app.html candleChart의 매물대, 키움 MTS 방식)와 같은 계산:
    최근 ZONE_DAYS(240)봉 · 저가~고가 10칸 · 거래량을 종가 칸에 · 가장 큰 칸(차트의 빨간 막대)의 상단 가격과 비중%.
    가장 큰 칸 바로 옆 칸이 그 70% 이상이면 한 덩어리로 본다(2026-11-24 사용자 확정: 두 칸이 비슷하면 봉 한두 개 차이로
    빨간 막대가 옆 칸으로 옮겨 가 신호 날짜가 틀어짐 — 삼현 11/23). top = 덩어리의 맨 위, pct = 덩어리 비중.
    (2026-11-18 사용자 요청: 차트 빨간 막대 상단 기준 · 표시만, 매매 규칙 아님)"""
    rows = rows[-ZONE_DAYS:]
    if len(rows) < 60:
        return None
    lo, hi = min(r["low"] for r in rows), max(r["high"] for r in rows)
    if hi <= lo:
        return None
    bs = (hi - lo) / nb
    b = [0.0] * nb
    for r in rows:
        b[min(nb - 1, max(0, int((r["close"] - lo) / bs)))] += r["volume"]
    k = b.index(max(b))
    hot = [j for j in (k - 1, k, k + 1) if 0 <= j < nb and b[j] >= b[k] * merge]
    return {"top": round(lo + (max(hot) + 1) * bs), "pct": round(sum(b[j] for j in hot) / (sum(b) or 1) * 100)}


def universe_pool(uni=None):
    """감시 대상 = 시총 2천억↑ 개별 종목(ETF·ETN·우선주·스팩·리츠·코넥스 제외). 감시 목록·업종 동행 비교 대상(화면·알림)이 모두 이 한 곳을 쓴다 (2026-11-25)."""
    from backtest import is_etf
    uni = uni if uni is not None else load_universe()["stocks"]
    return [s for s in uni if (s.get("market_cap_eok") or 0) >= RULES["min_mcap_eok"] and not is_etf(s["name"])
            and s.get("market") not in ("KONEX", "2") and not re.search(r"우$|우B$|우\(|스팩|리츠$|ETN", s["name"])]


def settled(rows, now=None):
    """굳은 봉만: 오늘 봉은 20:05(시간외·대체거래소 마감) 전까지 움직이므로 그 전에는 뺀다. 선·평균을 만드는 곳은 모두 이 함수를 거친다 (2026-11-25)."""
    now = now or datetime.now(KST)
    if rows and rows[-1]["date"] == now.strftime("%Y%m%d") and now.strftime("%H%M") < "2005":
        return rows[:-1]
    return rows


def swing_pullbacks(h, l, start, k=3):
    """start(피벗) 이후 고점→저점 되돌림 폭(%)들을 순서대로. 고점·저점은 앞뒤 k일 안 최고·최저."""
    n = len(h)
    highs = [i for i in range(start, n) if h[i] == max(h[max(start, i - k):min(n, i + k + 1)])]
    out = []
    for j, i in enumerate(highs):
        nxt = highs[j + 1] if j + 1 < len(highs) else n
        if nxt - i < 2:
            continue
        lo = min(l[i:nxt])
        out.append(round((1 - lo / h[i]) * 100, 1))
    return out


# ---------- 판정 ----------
def analyze(rows):
    """마지막 봉 기준으로 베이스(조정 구간)와 셋업을 판정한다."""
    h = [r["high"] for r in rows]; l = [r["low"] for r in rows]
    c = [r["close"] for r in rows]; v = [r["volume"] for r in rows]
    n = len(rows)
    out = {}
    # 피벗 = 그 뒤로 종가가 한 번도 넘지 못한 가장 최근의 의미 있는 고점(앞 10일 최고)이면서 베이스가 1주 이상.
    # 2026-11-27 바로잡음(사용자 지적 — 셀트리온 11/26): 예전엔 '장중 고가'가 한 번만 넘어도 그 쉬는 구간을 버리고
    #   더 옛날 고점으로 거슬러 올라갔다. 책은 돌파를 종가로 보고 꼬리로 넘은 것은 실패한 돌파로 본다 → 쉬는 구간은 이어지고,
    #   기준가는 그 뒤 꼬리 끝(쉬는 구간의 가장 높은 장중 가격)으로 올라간다(오닐·미너비니의 기준가, 다바스 박스 윗변과 같음).
    piv = None
    for i in range(n - 1 - RULES["min_base_days"], max(0, n - 260), -1):
        if h[i] == max(h[max(0, i - 10):i + 1]) and h[i] >= max(c[i:]):     # 앞 10일 최고 + 그 뒤 종가가 못 넘음(뒤 꼬리는 허용)
            piv = i
            break
    hi52 = max(h[-250:])
    if piv is None:
        out["base"] = None  # 계속 신고가를 내는 중이라 쉬는 구간이 아직 없음 = 1stage 진행 중
        out["run_pct"] = round((c[-1] / min(l[-250:]) - 1) * 100)
        out["setups"] = []
        return out
    pivot = max(h[piv:])          # 쉬는 구간의 가장 높은 장중 가격 (꼬리로 넘었다가 내려온 날이 있으면 그 꼬리 끝)
    top = piv + h[piv:].index(pivot)
    lo1 = min(l[max(0, piv - 250):piv + 1])
    base_low = min(l[piv:])
    base_days = n - 1 - piv
    stage1 = (pivot / lo1 - 1) * 100
    depth = (1 - base_low / pivot) * 100
    giveback = (pivot - base_low) / (pivot - lo1) * 100 if pivot > lo1 else 100
    pulls = swing_pullbacks(h, l, piv)
    vol10, vol50 = sma(v, 10), sma(v, 50)
    out["base"] = {
        "pivot": round(pivot), "pivot_date": rows[top]["date"], "base_start": rows[piv]["date"], "days": base_days, "low": round(base_low),
        "depth_pct": round(depth, 1), "stage1_pct": round(stage1), "giveback_pct": round(giveback),
        "pullbacks": pulls, "vol_dryup": round(vol10 / vol50, 2) if vol50 else None,
        "is_52w_high": pivot >= hi52,
    }
    setups = []
    ok_base = base_days >= RULES["min_base_days"] and giveback <= RULES["max_giveback"]
    if ok_base:
        setups.append("A")  # 박스·깃발: 건전한 조정 (가장 넓은 정의)
    # B 컵 앤 핸들 (2026-11-03 수정): 피벗(가장 최근에 깨지지 않은 고점)은 보통 '손잡이 시작 = 컵 오른쪽 끝'이라
    #   예전처럼 피벗부터 지금까지를 컵으로 보면 컵이 생길 수 없었다(0건). 이제 피벗보다 35~325일 앞에서
    #   '컵 왼쪽 끝'(피벗 이상이면서 그 뒤로 깨지지 않은 고점)을 찾고, 그 사이를 컵, 피벗 이후를 손잡이로 본다.
    #   컵 7~65주, 깊이 12~33%, 바닥이 가운데쯤, 오른쪽 끝이 왼쪽의 85% 이상(피벗 정의상 거의 같음),
    #   손잡이 5~25일, 깊이 15% 이하이면서 컵 깊이의 절반 이하.
    left = None
    for i in range(piv - 35, max(10, piv - 325) - 1, -1):
        # 컵 왼쪽 끝: 앞뒤 10일 최고이고 컵 안쪽(왼쪽 끝~피벗 사이)보다 높으며, 오른쪽 끝(피벗)과 ±15% 안
        if h[i] == max(h[max(0, i - 10):i + 11]) and h[i] >= max(h[i + 1:piv]) and 0.85 <= h[piv] / h[i] <= 1.15:
            left = i
            break
    if left is not None:
        cup_days = piv - left
        cup_low = min(l[left:piv + 1])
        cup_depth = (1 - cup_low / h[left]) * 100
        low_i = left + l[left:piv + 1].index(cup_low)
        handle_days = n - 1 - piv
        handle_depth = (1 - min(l[piv:]) / h[piv]) * 100
        if 35 <= cup_days <= 325 and 12 <= cup_depth <= 33 and 0.2 <= (low_i - left) / cup_days <= 0.8 \
                and h[piv] >= h[left] * 0.85 and 5 <= handle_days <= 25 and handle_depth <= min(15, cup_depth / 2):
            setups.append("B")
            out["handle_high"] = round(pivot)
            out["cup"] = {"left_date": rows[left]["date"], "days": cup_days, "depth_pct": round(cup_depth, 1),
                          "handle_days": handle_days, "handle_depth_pct": round(handle_depth, 1)}
    # C VCP: 되돌림 2번 이상 연속 감소, 마지막 한 자릿수, 거래량 감소
    if len(pulls) >= 2 and all(pulls[i] < pulls[i - 1] for i in range(len(pulls) - 2, len(pulls))) \
            and pulls[-1] < 10 and vol10 and vol50 and vol10 < vol50:
        setups.append("C")
    # D HTF: 피벗 전 40일 안에 +100%, 조정 5~15일, 깊이 20% 이내
    lo40 = min(l[max(0, piv - 40):piv + 1])
    if pivot / lo40 >= 2 and 5 <= base_days <= 15 and depth <= 20:
        setups.append("D")
    # E 신고가 대기: 피벗이 52주 고점이고 5% 이내까지 올라옴
    if out["base"]["is_52w_high"] and c[-1] >= pivot * 0.95:
        setups.append("E")
    # F 로우 치트: 베이스 아래쪽 40% 안에서 최근 5일 폭 6% 이내로 쉬는 중
    pos = (c[-1] - base_low) / (pivot - base_low) if pivot > base_low else 1
    rng5 = max(h[-5:]) / min(l[-5:]) - 1
    if ok_base and pos <= 0.4 and rng5 <= 0.06:
        setups.append("F")
        out["low_cheat_trigger"] = round(max(h[-5:]))
    out["setups"] = setups
    return out


TRIG_NAMES = ["거래량", "업종 동행", "윗꼬리 없음", "장대양봉", "VCP", "52주 신고가", "시장"]
TRIG_DCR = 70        # 윗꼬리 없음 = 종가가 그날 범위의 위쪽 70% 이상에서 끝남(DCR)


def atr20(rows):
    """평균 하루 변동폭(ATR, 마지막 20봉 · 전일 종가 포함 범위)."""
    tr = [max(rows[k]["high"], rows[k - 1]["close"]) - min(rows[k]["low"], rows[k - 1]["close"]) for k in range(max(1, len(rows) - 20), len(rows))]
    return round(sum(tr) / len(tr)) if tr else None


def triggers(rows, prev, vol_ok=None, ia_ok=None, market_ok=None):
    """돌파 날의 트리거 7개 (2026-11-27 사용자 요청 — 깡토 5강 '진짜 돌파·베이지안': 여러 트리거가 같은 방향이면 확률이 오른다).
    표시·비교용이고 매매 규칙(정식 신호 조건)은 아니다. rows = 오늘 봉까지, prev = 어제까지로 판정한 analyze 결과.
    ① 거래량 1.5배↑ ② 업종 동행 ③ 윗꼬리 없음(DCR 70%↑) ④ 장대양봉(양봉 몸통 ≥ 평균 하루 변동폭 ATR20)
    ⑤ VCP(어제 판정 셋업 C) ⑥ 52주 신고가(종가 > 지난 250일 고가) ⑦ 시장(코스피 20일선 위). 모르는 값은 None."""
    t = rows[-1]
    rng = t["high"] - t["low"]
    dcr = round((t["close"] - t["low"]) / rng * 100) if rng > 0 else 100
    atr = atr20(rows[:-1])     # 어제까지 20봉
    body = t["close"] - t["open"]
    hi250 = max(r["high"] for r in rows[-251:-1]) if len(rows) > 1 else None
    vals = [vol_ok, ia_ok, dcr >= TRIG_DCR, bool(atr and body > 0 and body >= atr), "C" in (prev.get("setups") or []),
            bool(hi250 and t["close"] > hi250), market_ok]
    return {"dcr": dcr, "atr20": atr, "trig": vals, "trig_n": sum(1 for x in vals if x), "trig_known": sum(1 for x in vals if x is not None)}


def today_events(rows, prev):
    """오늘 봉에서 일어난 일: 돌파 / 포켓 피봇 / 이벤트. prev = 어제까지로 판정한 analyze 결과."""
    c = [r["close"] for r in rows]; v = [r["volume"] for r in rows]
    t = rows[-1]
    ev = []
    vol50 = sma(v, 50, len(v) - 1)
    vr = t["volume"] / vol50 if vol50 else None
    base = prev.get("base")
    if base and t["close"] > base["pivot"] and vr and vr >= RULES["breakout_vol"]:
        ev.append("돌파")
    # G 포켓 피봇: 상승일 거래량 > 직전 10일 하락일 최대 거래량, 10일선 근처
    downs = [v[i] for i in range(len(v) - 11, len(v) - 1) if c[i] < c[i - 1]]
    ma10 = sma(c, 10)
    if c[-1] > c[-2] and downs and t["volume"] > max(downs) and ma10 and 0.97 <= c[-1] / ma10 <= 1.05:
        ev.append("G")
    if c[-1] / c[-2] - 1 >= 0.05 and vr and vr >= 2:
        ev.append("H")
    return ev, (round(vr, 2) if vr else None)


def gate(rows, info, rs):
    c = [r["close"] for r in rows]
    a, b, d = RULES["ma"]
    m = [sma(c, a), sma(c, b), sma(c, d)]
    wc = weekly_closes(rows)
    w10, w30 = sma(wc, 10), sma(wc, 30)
    value20 = sum(r["close"] * r["volume"] for r in rows[-20:]) / 20 / 1e8
    off_high = (c[-1] / max(r["high"] for r in rows[-250:]) - 1) * 100
    checks = {
        "정배열(일봉)": bool(m[2] and c[-1] > m[0] > m[1] > m[2]),
        "정배열(주봉)": bool(w30 and wc[-1] > w10 > w30),
        "RS": rs is not None and rs >= RULES["min_rs"],
        "고점 위치": off_high >= RULES["max_off_high"],
        "시총": info["market_cap_eok"] >= RULES["min_mcap_eok"],
        "거래대금": value20 >= RULES["min_value_eok"],
    }
    return checks, {"value20_eok": round(value20), "off_high_pct": round(off_high, 1)}


def rs_raw(c):
    """12M 20% / 6M 30% / 3M 50% 가중 수익률 [책]. 1년이 안 된 종목은 None."""
    r12, r6, r3 = ret(c, 249), ret(c, 125), ret(c, 62)
    if r12 is None:
        return None
    return 0.2 * r12 + 0.3 * r6 + 0.5 * r3


def make_item(s, rows, rs, iat, cmap, companies, mkt_ok):
    """한 종목 판정: 마지막 봉을 '오늘'로 보고 관문·셋업·오늘 일어난 일을 센다. 확정 목록(run)과 3시 10분 판정(close_call.py)이 같은 함수를 쓴다 (2026-12-24).
    rs = 상대강도 백분위, iat = industry_action(같은 업종 다른 종목들의 오늘 등락)의 결과."""
    checks, extra = gate(rows, s, rs)
    a = analyze(rows)
    prev = analyze(rows[:-1])
    ev, vr = today_events(rows, prev)
    ia, ia_share, ia_med = iat
    if "돌파" in ev and ia != "동반 상승":
        ev = ["돌파(업종 무반응)" if e == "돌파" else e for e in ev]  # 인더스트리 액션 없으면 돌파 신호로 치지 않음
    # 참고 이벤트: 60일 신고가 돌파 — 규칙 신호는 아니고 후보 판단용 (2026-11-03 · 11-25 사용자 확정: 신고가 탭과 같은 60일로 통일, 전에는 55일)
    hi60 = max(r["high"] for r in rows[-(NH_DAYS + 1):-1]) if len(rows) > NH_DAYS + 1 else None
    if hi60 and rows[-1]["close"] > hi60 and vr and vr >= RULES["breakout_vol"]:
        ev.append("60일 신고가")
    # 참고 신호: 매물대 돌파 — 어제 종가 ≤ 최대 매물대(차트 빨간 막대, 어제까지 240봉) 상단 < 오늘 종가 + 거래량 1.5배 (2026-11-23 사용자 확정: 참고 신호, 정식 신호·30건에 넣지 않음)
    pz_prev = max_zone(rows[:-1]) if len(rows) > 61 else None
    if pz_prev and rows[-2]["close"] <= pz_prev["top"] < rows[-1]["close"] and vr and vr >= RULES["breakout_vol"]:
        ev.append("매물대 돌파")
    stage1 = a["base"]["stage1_pct"] if a.get("base") else a.get("run_pct", 0)
    stage1_ok = stage1 >= RULES["min_stage1"]
    checks["1stage 상승"] = stage1_ok
    card = companies.get(s["code"])
    item = {
        "stock": s["name"], "code": s["code"], "market": s["market"],
        "sector": f"{card['sector']} > {card['detail']}" if card else (cmap.get(s["code"]) or s["industry"]),
        "group": cmap.get(s["code"]) or s["industry"],  # 인더스트리 액션용 업종 (사용자 분류 우선)
        "ia": ia, "ia_up_share": ia_share, "ia_median": ia_med,
        "close": rows[-1]["close"], "prev_close": rows[-2]["close"] if len(rows) > 1 else None, "date": rows[-1]["date"], "rs": rs, **extra,
        "vol50": round(sum(r["volume"] for r in rows[-50:]) / min(50, len(rows))),   # 장중 돌파 알림의 거래량 비교용
        "checks": checks, "gate_score": sum(checks.values()),
        # 관문: 돌파용은 1개 미달 허용(단 시총·거래대금·RS는 필수), 포켓피봇은 7/7 (사용자 확정 2026-11-03)
        "gate_miss": [k for k, ok in checks.items() if not ok],
        "gate_strict": all(checks.values()),
        "gate_pass": (sum(not ok for ok in checks.values()) <= RULES["gate_allow_miss"]
                      and all(checks.get(k, True) for k in RULES["gate_must"])),
        "setups": a.get("setups", []), "run_pct": a.get("run_pct"), "base": a.get("base"), "today": ev, "vol_ratio": vr,
        "stage": "1stage 진행 중" if not a.get("base") else "2stage 조정 중",
        # 트리거 (2026-11-27, 표시·비교용): trig = 목록 기준일 봉의 트리거 7개, tg_next = 다음 거래일 장중에 화면·알림이 다시 셀 재료
        # 어제까지의 선 (2026-12-01): 거래량과 상관없이 '오늘 종가로 넘은 선'을 적어 두려고 — 아래 crossed
        "prev_lines": {"기준가": prev.get("handle_high", (prev.get("base") or {}).get("pivot")) if prev.get("base") and prev.get("setups") else None, "60일 신고가": hi60},
        "trig": triggers(rows, prev, bool(vr and vr >= RULES["breakout_vol"]), ia == "동반 상승", mkt_ok),
        "tg_next": {"atr20": atr20(rows), "hi250": max(r["high"] for r in rows[-250:]), "vcp": "C" in (a.get("setups") or []), "mkt": mkt_ok},
    }
    # 오늘 넘은 선 = 어제까지 정해진 기준가 (2026-11-25 사용자 확정): 오늘 봉을 넣어 다시 판정하면 넘는 순간 쉬는 구간과 셋업이 사라져
    #   정식 신호가 빠졌다(안랩 11/25 · 심텍홀딩스 11/24 · 원익홀딩스 11/18). 돌파한 날의 기준가·셋업은 어제까지의 판정(prev)으로 본다 — 백테스트와 같음
    pb = prev.get("base")
    if pb and any(e.startswith("돌파") for e in ev):
        item["broke"] = {"pivot": prev.get("handle_high", pb["pivot"]), "setups": prev.get("setups", []), "base": pb}
    b = a.get("base")
    if b:
        pivot = a.get("handle_high", b["pivot"])
        item["levels"] = {
            "breakout": pivot, "alert": round(pivot * (1 - RULES["alert_gap"])),
            "stop_1r": round(pivot * (1 - RULES["one_r"])),
            "distance_pct": round((pivot / rows[-1]["close"] - 1) * 100, 1),
        }
        if "low_cheat_trigger" in a:
            item["levels"]["low_cheat_trigger"] = a["low_cheat_trigger"]
        above = [z for z in volume_zones(rows[-250:]) if z[1] > rows[-1]["close"]]
        item["overhead_zone"] = above[0] if above else None
    pz = max_zone(rows)
    if pz:
        item["max_zone_prev"] = pz_prev   # 어제까지의 최대 매물대 — 목록 기준일에 넘었는지 본 선(그날은 화면이 이 선을 보여 줌, 2026-11-25)
        item["max_zone"] = pz   # 차트 빨간 막대(240봉·10칸 최대 매물대) 상단·비중 (2026-11-18 표시만, 규칙 아님)
    return item


def run(codes_info, workers=4, cut=None, ctx=None):
    """cut(YYYYMMDD)을 주면 그날까지의 봉만 쓴다 — 아직 굳지 않은 오늘 봉을 빼고 마지막 확정 거래일 기준으로 판정할 때."""
    def one(s):
        rows = fetch_daily(s["code"])
        if cut:
            rows = [r for r in rows if r["date"] <= cut]
        time.sleep(0.2)
        return s, rows
    with ThreadPoolExecutor(workers) as ex:
        data = [x for x in ex.map(one, codes_info) if len(x[1]) >= 130]
    raws = {s["code"]: rs_raw([r["close"] for r in rows]) for s, rows in data}
    vals = sorted(x for x in raws.values() if x is not None)
    pct = lambda x: None if x is None else round(sum(1 for y in vals if y <= x) / len(vals) * 99)
    companies = json.loads((DATA / "companies.json").read_text(encoding="utf-8"))
    from sector_map import custom_map
    cmap = custom_map()
    # 오늘 업종별 등락 (인더스트리 액션)
    day_chg = {s["code"]: rows[-1]["close"] / rows[-2]["close"] - 1 for s, rows in data if len(rows) > 1}
    grp = {s["code"]: cmap.get(s["code"]) or "네이버:" + s["industry"] for s, _ in data}
    members = {}
    for code, g in grp.items():
        members.setdefault(g, []).append(code)
    results = []
    mkt_ok = None   # 시장 트리거 = 코스피가 목록 기준일에 20일선 위 (2026-11-27 트리거 표시용)
    try:
        import sector_etf
        kr = [r for r in sector_etf.daily("KOSPI", "코스피", 60)["rows"] if not cut or r["date"] <= cut]
        kc = [r["close"] for r in kr]
        mkt_ok = kc[-1] > sum(kc[-20:]) / 20 if len(kc) >= 20 else None
    except Exception:
        pass
    for s, rows in data:
        iat = industry_action([day_chg[c] for c in members[grp[s["code"]]] if c != s["code"] and c in day_chg])
        results.append(make_item(s, rows, pct(raws[s["code"]]), iat, cmap, companies, mkt_ok))
    if ctx is not None:   # 3시 10분 판정 재료: 상대강도 순위표
        ctx["rs_vals"] = [round(x, 4) for x in vals]
    return results


def is_formal(x):
    """확정 목록의 signals 항목이 지금 규칙의 정식 신호(기준가 돌파)인가. 11/23 전 목록에는 그때 정식이던 포켓피봇(G)만으로 오른 종목 4건이 섞여 있다
    → '실제 신호 30건'과 복기의 '사지 않은 정식 신호'는 이것만 센다 (2026-12-24 사용자 확정)."""
    return "돌파" in (x.get("today") or [])


def watch_pool_codes():
    """관찰 풀(config/watch_pool.toml, 전략 보고서가 고른 종목) 코드 집합."""
    import tomllib
    f = ROOT / "config" / "watch_pool.toml"
    if not f.exists():
        return set()
    t = tomllib.loads(f.read_text(encoding="utf-8"))
    return {s["code"] for th in t.get("themes", []) for s in th.get("stocks", []) if s.get("code")}


def tiers(results):
    """✅ 신호(규칙 충족) / 👀 후보(1~2개 부족, 무엇이 부족한지 표시 — 사람이 판단) / 대기 / None."""
    for r in results:
        g = grade(r)
        miss = list(r.get("gate_miss", []))
        k = r.get("broke") or {}
        b = k.get("base") or r.get("base") or {}
        if b and not (k.get("setups") or r["setups"]) and b.get("giveback_pct", 0) > RULES["max_giveback"]:
            miss.append(f"조정이 깊음(상승분 {b['giveback_pct']}% 반납)")
        if "돌파(업종 무반응)" in r["today"]:
            miss.append(f"업종 무반응({r.get('group')} {r.get('ia_up_share') or 0}%만 +2%↑)")
        if not b:
            miss.append("조정 구간 없음(1stage 진행 중)")
        r["missing"] = miss
        hot = any(e in r["today"] for e in ("돌파", "돌파(업종 무반응)", "60일 신고가", "매물대 돌파", "G", "H"))
        near = (r.get("levels") or {}).get("distance_pct")
        if g == "✅":
            r["tier"] = "신호"
        elif g in ("👀", "대기"):
            r["tier"] = "대기"
        elif len(r.get("gate_miss", [])) <= 2 and (hot or (near is not None and near <= 10)):
            r["tier"] = "후보"
        else:
            r["tier"] = None


def grade(it):
    core = set(it["setups"]) & set("ABCDE")
    if it["gate_pass"] and "돌파" in it["today"] and set((it.get("broke") or {}).get("setups") or []) & set("ABCDE"):   # 돌파한 날의 셋업은 어제까지의 판정      # 2026-11-23 사용자 확정: 포켓피봇(G)은 정식 신호에서 빼고 참고 신호로 (5년·10년 비교 자료에서 수익 기여 없음)
        return "✅"  # '돌파'는 인더스트리 액션(업종 동반 상승)까지 확인된 것만 (무반응이면 '돌파(업종 무반응)')
    if it["gate_pass"] and (core or "F" in it["setups"]):
        d = (it.get("levels") or {}).get("distance_pct")
        return "👀" if d is not None and d <= RULES["alert_gap"] * 100 else "대기"
    return None


SETUP_NAMES = {"A": "박스", "B": "컵핸들", "C": "VCP", "D": "HTF", "E": "신고가", "F": "로우치트", "G": "포켓피봇", "H": "이벤트"}
CSS = """
*{box-sizing:border-box} body{margin:0;background:#fff;color:#1b1f24;font-family:'Noto Sans CJK KR','Noto Sans KR','WenQuanYi Zen Hei',sans-serif;font-size:15px;width:%dpx}
.wrap{padding:18px 20px} h1{font-size:21px;margin:0 0 4px} .sub{color:#6b7280;font-size:13px}
.funnel{display:flex;gap:6px;margin:10px 0 4px;font-size:13px} .funnel span{background:#f1f3f6;border-radius:999px;padding:3px 10px} .funnel b{color:#d62728}
h2{font-size:16px;margin:18px 0 6px} table{width:100%%;border-collapse:collapse}
th{font-size:12px;color:#6b7280;font-weight:normal;text-align:right;padding:5px 6px;border-bottom:2px solid #e5e7eb;white-space:nowrap}
th:first-child,th.l{text-align:left} td{padding:7px 6px;border-bottom:1px solid #eef0f3;text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
td.l{text-align:left} .nm{font-weight:700} .sec{display:block;font-size:11px;color:#6b7280;max-width:230px;overflow:hidden;text-overflow:ellipsis}
.pill{font-size:12px;padding:2px 8px;border-radius:999px;background:#f1f3f6} .sig{background:#fde8e8;color:#d62728;font-weight:700} .near{background:#fff3e0;color:#b45309;font-weight:700}
tr.hot td{background:#fff8f0} .bar{display:inline-block;width:60px;height:7px;background:#eef0f3;border-radius:4px;vertical-align:middle;margin-left:6px;overflow:hidden} .bar i{display:block;height:7px;background:#e8833a}
.st{display:inline-block;font-size:11px;border:1px solid #cbd5e1;border-radius:4px;padding:0 4px;margin-left:2px} .up{color:#d62728} .dn{color:#1f5fbf}
.legend{margin-top:14px;font-size:12px;color:#6b7280;line-height:1.7} .foot{margin-top:8px;font-size:11px;color:#9aa3ad}
"""


def _pill(r):
    g = grade(r)
    if g == "✅":
        return '<span class="pill sig">✅ 신호</span>'
    lv = r.get("levels") or {}
    if lv and r["close"] >= lv["alert"]:
        return '<span class="pill near">👀 임박</span>'
    return '<span class="pill">대기</span>'


def render_html(results, as_of, width=900):
    watch = sorted((r for r in results if r["gate_pass"] and (r["setups"] or r["today"]) and r.get("levels")),
                   key=lambda r: r["levels"]["distance_pct"])
    running = sorted((r for r in results if r["gate_pass"] and r["stage"] == "1stage 진행 중"), key=lambda r: -(r["rs"] or 0))
    near = sorted((r for r in results if r["gate_score"] == 6 and not r["gate_pass"]), key=lambda r: -(r["rs"] or 0))
    d = f"{as_of[:4]}-{as_of[4:6]}-{as_of[6:]}"
    h = [f"<!doctype html><meta charset='utf-8'><style>{CSS % width}</style><div class='wrap'>",
         f"<h1>📋 감시 목록</h1><div class='sub'>{d} 종가 기준 · 출처: 네이버 증권 일봉(수정주가) · 시총 2,000억↑</div>",
         f"<div class='funnel'><span>훑은 종목 {len(results):,}</span><span>→ 관문 통과 <b>{sum(r['gate_pass'] for r in results)}</b></span>"
         f"<span>→ 셋업 <b>{len(watch)}</b></span><span>1stage 진행 중 <b>{len(running)}</b></span></div>"]
    rows_n = 0
    if watch:
        h.append("<h2>📍 내일 알림 걸 가격 <span class='sub'>(기준가 가까운 순)</span></h2><table><tr><th>상태</th><th class='l'>종목 · 섹터</th>"
                 "<th>현재가</th><th>알림가</th><th>기준가</th><th>남은 거리</th><th>1R 손절</th><th class='l'>셋업</th><th>RS</th></tr>")
        for r in watch[:20]:
            lv = r["levels"]
            dist = lv["distance_pct"]
            fill = max(0, min(100, 100 - dist * 4))  # 0%면 꽉 참, 25% 이상이면 빈 막대
            setups = "".join(f"<span class='st'>{x} {SETUP_NAMES[x]}</span>" for x in r["setups"])
            setups += "".join(f"<span class='st up'>오늘 {SETUP_NAMES.get(x, x)}</span>" for x in r["today"])
            hot = " class='hot'" if grade(r) == "✅" or r["close"] >= lv["alert"] else ""
            h.append(f"<tr{hot}><td class='l'>{_pill(r)}</td><td class='l'><span class='nm'>{r['stock']}</span><span class='sec'>{r['sector']}</span></td>"
                     f"<td>{r['close']:,.0f}</td><td>{lv['alert']:,}</td><td><b>{lv['breakout']:,}</b></td>"
                     f"<td>{'+' if dist >= 0 else ''}{dist}%<span class='bar'><i style='width:{fill:.0f}%'></i></span></td>"
                     f"<td class='dn'>{lv['stop_1r']:,}</td><td class='l'>{setups or '-'}</td><td>{r['rs']}</td></tr>")
            rows_n += 1
        h.append("</table>")
    else:
        h.append("<h2>📍 내일 알림 걸 가격</h2><div class='sub'>관문을 모두 통과한 셋업 종목이 없습니다.</div>")
    if running:
        h.append("<h2>🚀 1stage 진행 중 <span class='sub'>(신고가 행진 · 조정에 들어가면 감시 대상)</span></h2><table>"
                 "<tr><th class='l'>종목 · 섹터</th><th>현재가</th><th>1년 저점 대비</th><th>고점 대비</th><th>거래대금(20일)</th><th>RS</th></tr>")
        for r in running[:10]:
            h.append(f"<tr><td class='l'><span class='nm'>{r['stock']}</span><span class='sec'>{r['sector']}</span></td><td>{r['close']:,.0f}</td>"
                     f"<td class='up'>+{r.get('run_pct') or 0}%</td><td>{r['off_high_pct']}%</td><td>{r['value20_eok']:,}억</td><td>{r['rs']}</td></tr>")
            rows_n += 1
        h.append("</table>")
    if near:
        h.append("<h2>🔸 관문 1개 부족 <span class='sub'>(RS 순, 상위 8)</span></h2><table><tr><th class='l'>종목 · 섹터</th><th>현재가</th><th class='l'>부족한 조건</th><th>RS</th></tr>")
        for r in near[:8]:
            miss = ", ".join(k for k, ok in r["checks"].items() if not ok)
            h.append(f"<tr><td class='l'><span class='nm'>{r['stock']}</span><span class='sec'>{r['sector']}</span></td><td>{r['close']:,.0f}</td>"
                     f"<td class='l'>{miss}</td><td>{r['rs']}</td></tr>")
            rows_n += 1
        h.append("</table>")
    h.append("<div class='legend'>셋업: A 박스·깃발 · B 컵앤핸들 · C VCP · D HTF · E 신고가 대기 · F 로우치트 · G 포켓피봇 · H 거래량 터진 장대양봉<br>"
             "알림가 = 기준가 -2% · 1R 손절 = 기준가 -8% · RS = 시총 2,000억↑ 종목 중 시장 대비 강도 순위(99가 최고)</div>"
             "<div class='foot'>규칙 대입 결과이며 매수·매도 추천이 아닙니다. 차트를 직접 확인하고 판단은 본인이 합니다.</div></div>")
    sections = sum(1 for x in (watch, running, near) if x)
    height = 150 + sections * 75 + rows_n * 47 + 110
    return "\n".join(h), height


def caption(results, as_of):
    watch = sorted((r for r in results if r["gate_pass"] and (r["setups"] or r["today"]) and r.get("levels")),
                   key=lambda r: r["levels"]["distance_pct"])
    sig = [r for r in watch if grade(r) == "✅"]
    lines = [f"📋 감시 목록 ({as_of[4:6]}/{as_of[6:]} 종가) · 셋업 {len(watch)}개"]
    if sig:
        lines.append("✅ 오늘 신호: " + ", ".join(r["stock"] for r in sig))
    if watch:
        lines.append("기준가 가까운 순: " + ", ".join(f"{r['stock']}(+{r['levels']['distance_pct']}%)" for r in watch[:3]))
    lines.append("※ 추천 아님, 판단은 본인")
    return "\n".join(lines)


def message(results, as_of):
    watch = [r for r in results if r["gate_pass"] and (r["setups"] or r["today"])]
    watch.sort(key=lambda r: (r.get("levels") or {}).get("distance_pct", 99))
    today = [r for r in watch if grade(r) == "✅"]
    lines = [f"📋 감시 목록 ({as_of} 종가 기준, 출처: 네이버 일봉)",
             f"훑은 종목 {len(results)}개 → 관문 통과 {sum(r['gate_pass'] for r in results)}개 → 셋업 {len(watch)}개", ""]
    if today:
        lines.append("✅ 오늘 신호")
        for r in today:
            lines.append(f"- {r['stock']} {r['close']:,.0f} · {'/'.join(r['today'])} · 거래량 {r['vol_ratio']}배 · {r['sector']}")
        lines.append("")
    lines.append("📍 내일 알림 걸 가격 (기준가 가까운 순)")
    for r in watch[:20]:
        lv = r.get("levels") or {}
        if not lv:
            continue
        tag = "임박 " if r["close"] >= lv["alert"] else ""
        setup = ",".join(r["setups"]) or "없음(오늘 " + "/".join(r["today"]) + ")"
        lines.append(f"- {tag}{r['stock']} 현재 {r['close']:,.0f} → 알림 {lv['alert']:,} / 기준 {lv['breakout']:,} (+{lv['distance_pct']}%) "
                     f"· 셋업 {setup} · RS {r['rs']} · {r['sector']}" + (" · 🎯관찰 풀" if r.get("pool") else " · 발굴" if r.get("pool") is False else ""))
    if not watch:
        near = sorted((r for r in results if r["gate_score"] >= 6), key=lambda r: -(r["rs"] or 0))[:10]
        lines.append("- 없음 (관문을 모두 통과한 셋업 종목이 없음)")
        if near:
            lines += ["", "관문 1개 부족한 종목 (RS 순)"]
            for r in near:
                miss = [k for k, ok in r["checks"].items() if not ok]
                lines.append(f"- {r['stock']} RS {r['rs']} · 부족: {', '.join(miss)} · {r['sector']}")
    running = sorted((r for r in results if r["gate_pass"] and r["stage"] == "1stage 진행 중"), key=lambda r: -(r["rs"] or 0))
    if running:
        lines += ["", f"🚀 1stage 진행 중 (신고가 행진, 조정 들어가면 감시 대상) {len(running)}개"]
        lines += [f"- {r['stock']} RS {r['rs']} · 1년 저점 대비 +{r.get('run_pct', '?')}% · {r['sector']}" for r in running[:10]]
    cands = sorted((r for r in results if r.get("tier") == "후보"), key=lambda r: (len(r["missing"]), -(r["rs"] or 0)))
    if cands:
        lines += ["", f"👀 후보 {len(cands)}개 (규칙 1~2개 부족 — 직접 판단, 웹 감시 목록 > 후보)"]
        lines += [f"- {r['stock']} ({r.get('group')}) 부족: {' · '.join(r['missing'][:2])}" for r in cands[:6]]
    try:
        rd = json.loads((DATA / "radar" / "latest.json").read_text(encoding="utf-8"))
        lines += ["", "🧭 주도 섹터 레이더 상위 3 (점수 0~100): " + " · ".join(f"{x['group']} {x['score']}" for x in rd["groups"][:3])
                  + (f" | 확정: {', '.join(rd['confirmed'])}" if rd.get("confirmed") else " | 확정된 주도 섹터 없음 — 정하면 알려 주세요")]
    except Exception:
        pass
    lines += ["", "※ 규칙 대입 결과이며 추천이 아닙니다. 판단은 본인이 합니다."]
    return "\n".join(lines)


def main():
    p = argparse.ArgumentParser(description="감시 목록 만들기 (추세추종 셋업 스크리너)")
    p.add_argument("--stock", help="한 종목만 (종목코드)")
    p.add_argument("--send", action="store_true", help="텔레그램으로 감시 목록 보내기")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--ensure", action="store_true", help="마지막 확정 거래일의 목록이 이미 있으면 아무것도 하지 않는다 (웹 배포 회차가 매번 부름)")
    p.add_argument("--asof", help="그날(YYYYMMDD)까지의 봉으로 판정 (확인용)")
    p.add_argument("--pool", action="store_true", help="관찰 풀 한정: config/watch_pool.toml 종목은 모두 표시, 풀 밖은 RS 70↑ 신호만('발굴') (2026-11-10)")
    a = p.parse_args()

    pool = universe_pool()
    if a.stock:
        # RS 백분위를 매기려면 비교 대상이 필요하므로 전체를 쓰되 (캐시 활용) 한 종목만 출력
        res = [r for r in run(pool, a.workers) if r["code"] == a.stock]
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return
    t0 = time.time()
    # 감시 목록은 굳은 봉으로만 만든다 (2026-11-25 사용자 확정): 네이버 일봉의 오늘 봉은 20시(시간외·대체거래소 마감)까지 움직인다
    #   → 20:05 전에는 오늘 봉을 빼고 마지막 확정 거래일 기준으로 판정한다. 화면의 선(기준가·매물대)이 하루 동안 움직이지 않는다
    now = datetime.now(KST)
    cut = a.asof or (None if now.strftime("%H%M") >= "2005" else (now - timedelta(days=1)).strftime("%Y%m%d"))
    if a.ensure:
        last = [r["date"] for r in fetch_daily("005930") if not cut or r["date"] <= cut][-1:]
        f = last and ROOT / "data" / "bus" / f"{last[0][:4]}-{last[0][4:6]}-{last[0][6:]}" / "screener.json"
        if f and f.exists() and json.loads(f.read_text(encoding="utf-8")).get("as_of") == last[0]:
            print(f"[확정 목록 {last[0]} 이미 있음 — 건너뜀]", file=sys.stderr)
            return
    ctx = {}
    results = run(pool, a.workers, cut, ctx)
    as_of = max(r["date"] for r in results)
    out_dir = ROOT / "data" / "bus" / f"{as_of[:4]}-{as_of[4:6]}-{as_of[6:]}"     # 폴더 = 목록의 기준일
    out_dir.mkdir(parents=True, exist_ok=True)
    tiers(results)
    pool_codes = set()
    if a.pool:
        pool_codes = watch_pool_codes()
        for r in results:
            r["pool"] = r["code"] in pool_codes
            if not r["pool"]:
                if r["tier"] in ("후보", "대기") and (r.get("rs") or 0) < RULES["min_rs"]:
                    r["tier"] = None          # 풀 밖 + RS 미달은 감시하지 않음
                elif r["tier"] == "신호":
                    r["tier_note"] = "발굴"    # 풀 밖 신호는 등급을 낮춰 참고로
    # 재돌파 재료 (2026-11-27): 최근 10개 목록의 정식 신호 선(broke.pivot) — 지금 종가가 그 선 아래면 다시 넘을 선으로 들고 다닌다
    recent = {}
    for f in sorted((ROOT / "data" / "bus").glob("*/screener.json"))[-11:]:
        if f.parent.name.replace("-", "") >= as_of:
            continue
        try:
            for x in json.loads(f.read_text(encoding="utf-8")).get("signals") or []:
                p = (x.get("broke") or {}).get("pivot") or (x.get("levels") or {}).get("breakout")
                if p:
                    recent[x["code"]] = {"pivot": p, "date": f.parent.name.replace("-", "")}
        except Exception:
            pass
    for r in results:
        rb = recent.get(r["code"])
        if not rb or r.get("tier") == "신호":
            continue
        crossed = r.get("prev_close") is not None and r["prev_close"] <= rb["pivot"] < r["close"]
        if r["close"] < rb["pivot"] or crossed:
            r["rebreak"] = rb
            if crossed and (r.get("vol_ratio") or 0) >= RULES["breakout_vol"]:
                r["today"] = list(r["today"]) + ["재돌파"]
    # 넘은 종목 (2026-12-01 사용자 지적 — 루닛이 11/30에 60일 신고가를 넘었는데 그날 목록에서 빠지면서 다음 날 '어제 넘음'에 안 보임):
    #   매매 보드 대상(직전 목록의 감시·달리는 종목 + 관찰 풀 + 이번 목록)에서 어제 종가 ≤ 선 < 오늘 종가인 종목을 거래량과 상관없이 적는다.
    #   화면의 '어제 넘음' 묶음이 이 목록을 쓴다(표시만 — 정식 신호 조건은 그대로).
    board = set(pool_codes)
    prev_files = [f for f in sorted((ROOT / "data" / "bus").glob("*/screener.json")) if f.parent.name.replace("-", "") < as_of]
    if prev_files:
        try:
            pj = json.loads(prev_files[-1].read_text(encoding="utf-8"))
            board |= {x["code"] for k in ("watch", "running", "signals", "zone_signals") for x in pj.get(k) or []}
        except Exception:
            pass
    crossed = []
    for r in results:
        if r["code"] not in board and not (r["gate_pass"] and (r["setups"] or r["today"] or r["stage"] == "1stage 진행 중")):
            continue
        pc, c = r.get("prev_close"), r["close"]
        if pc is None:
            continue
        L = dict(r.get("prev_lines") or {})
        L["매물대"] = (r.get("max_zone_prev") or {}).get("top")
        hit = {k: v for k, v in L.items() if v and pc <= v < c}
        if hit:
            crossed.append({"code": r["code"], "stock": r["stock"], "group": r.get("group"), "rs": r.get("rs"), "close": c, "vol_ratio": r.get("vol_ratio"),
                            "lines": hit, "formal": r.get("tier") == "신호"})
    payload = {"source": "네이버 일봉 (비공식)", "as_of": as_of, "crossed": crossed, "made_at": datetime.now(KST).isoformat(timespec="seconds"),
               "final": True,   # 굳은 봉으로만 만든다(위 cut). 옛 16:07 잠정 목록(final=false)은 2026-11-25에 없앰
               "rules": RULES, "count": len(results), "scope": "pool" if a.pool else "all", "pool_size": len(pool_codes),
               "signals": [r for r in results if r["tier"] == "신호"],
               # 참고: 재돌파 — 최근 10개 목록에서 정식 신호가 났다가 종가가 그 선 아래로 밀린 종목이 다시 선을 종가로 넘음 + 거래량 1.5배 (2026-11-27, 깡토 5강 '손절 뒤 다시 돌파하면 재진입' — 표시만)
               "re_signals": [r for r in results if "재돌파" in r["today"]],
               # 참고 신호(매물대 돌파): 관문 통과(RS·시총·거래대금 필수) + 관찰 풀이거나 풀 밖이면 RS 조건 충족. 정식 신호와 겹치면 정식 쪽에만.
               "zone_signals": [r for r in results if "매물대 돌파" in r["today"] and r["gate_pass"] and r["tier"] != "신호"],
               # 참고 신호(포켓피봇): 관문 7개 모두 통과한 포켓피봇. 정식 신호와 겹치면 정식 쪽에만 (2026-11-23)
               "pp_signals": [r for r in results if "G" in r["today"] and r.get("gate_strict") and r["tier"] != "신호"],
               "candidates": sorted((r for r in results if r["tier"] == "후보"),
                                    key=lambda r: (len(r["missing"]), -(r["rs"] or 0)))[:40],
               "watch": [r for r in results if (r["gate_pass"] and (r["setups"] or r["today"])) or r.get("rebreak")],
               "running": sorted((r for r in results if r["gate_pass"] and r["stage"] == "1stage 진행 중"),
                                 key=lambda r: -(r["rs"] or 0)),
               "near_miss": sorted((r for r in results if r["gate_score"] == 6 and not r["gate_pass"]),
                                   key=lambda r: -(r["rs"] or 0))[:30]}
    (out_dir / "screener.json").write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    if not a.asof or a.asof == as_of:
        # 3시 10분 판정(close_call.py) 재료 (2026-12-24): 감시 대상 전체의 기준가·50일 평균 거래량 + 상대강도 순위표. 마지막 확정 목록 것 하나만 덮어쓴다
        #   (전날 감시 목록에 없던 종목에서도 정식 신호가 나와서 — 11/3~12/21 신호 22건 가운데 8건)
        L = {r["code"]: [(r.get("base") or {}).get("pivot") if set(r["setups"]) & set("ABCDE") else None, r["vol50"]] for r in results}
        (ROOT / "data" / "bus" / "lines.json").write_text(json.dumps({"as_of": as_of, "rs_vals": ctx.get("rs_vals"), "rows": L}, separators=(",", ":")), encoding="utf-8")
    try:  # 주도 섹터 레이더 (같은 일봉 캐시 재사용, 몇 초)
        import sector_radar
        radar = sector_radar.build(as_of)   # 감시 목록과 같은 기준일로 (2026-11-25: 전에는 가진 봉 중 가장 최근 날짜 — 굳지 않은 오늘 봉이 섞였음)
        print("[레이더 상위: " + ", ".join(f"{x['group']} {x['score']}" for x in radar["groups"][:3]) + "]", file=sys.stderr)
    except Exception as e:
        radar = None
        print(f"[레이더 실패: {e}]", file=sys.stderr)
    msg = message(results, as_of)
    print(msg)
    print(f"\n[{len(results)}종목, {time.time() - t0:.0f}초, 저장: {(out_dir / 'screener.json').relative_to(ROOT)}]", file=sys.stderr)
    rep_dir = ROOT / "reports" / datetime.now(KST).strftime("%Y-%m-%d")
    rep_dir.mkdir(parents=True, exist_ok=True)
    html, height = render_html(results, as_of)
    (rep_dir / "watchlist.html").write_text(html, encoding="utf-8")
    from render import html_to_png
    png = rep_dir / "watchlist.png"
    ok = html_to_png(rep_dir / "watchlist.html", png, 900, height)
    print(f"[표 그림: {png.relative_to(ROOT) if ok else '만들지 못함 (크롬 없음) → 글로 보냄'}]", file=sys.stderr)
    if a.send:
        from telegram_send import send, send_photo, allowed
        if not allowed("photo", str(png)):
            print("[텔레그램 보내지 않음: Balance Lab 2.0 — 감시 목록은 웹과 18:30 체크포인트로]", file=sys.stderr)
        elif ok:
            send_photo(png, caption(results, as_of))
        else:
            send(msg)


if __name__ == "__main__":
    main()
