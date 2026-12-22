"""여러 도구가 함께 쓰는 공통 기능: 설정 파일 읽기, 환경 변수 확인, HTTP 요청."""
import json
import os
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config"
DATA = ROOT / "data"
CACHE = DATA / "cache"

USER_AGENT = "Mozilla/5.0 (stock_team personal research bot)"


def load_toml(name):
    with open(CONFIG / name, "rb") as f:
        return tomllib.load(f)


def cost_won(avg, qty, rate=None):
    """거래 비용(세금+수수료, 왕복 0.23%) = 매수 금액 × cost_rate (2026-12-10 사용자 확정: MTS처럼 산 순간부터 평가손익에서 뺌,
    판 뒤 실현손익은 판 순간의 평가손익과 같은 숫자). 전에는 매도 금액 × 0.23%를 팔 때 뺐음."""
    if rate is None:
        rate = load_toml("account.toml").get("cost_rate", 0.0)
    return round((avg or 0) * (qty or 0) * rate)


def net_sell(e, rate):
    """매도 기록 한 줄을 비용 뺀 값으로 맞춘다(지난 기록도 같은 계산으로 다시 셈): gross_won = (매도가 − 평균가) × 수량,
    fee_won = 매수 금액 × 0.23%, pnl_won = gross − fee. 저장된 pnl_won·fee_won(옛 방식)은 쓰지 않는다."""
    if e.get("type") != "sell" or not e.get("avg_price"):
        return e
    g = round((e["price"] - e["avg_price"]) * e["qty"])
    f = cost_won(e["avg_price"], e["qty"], rate)
    return {**e, "gross_won": g, "fee_won": f, "pnl_won": g - f}


def account_state():
    """계좌 금액 (2026-11-18 사용자 확정 · 12-10 비용 방식 바꿈): 시작 금액(account.toml capital) + capital_start_at 이후 매도의 실현 손익(비용 뺀 값, `net_sell`).
    평가 손익(아직 안 판 것)은 넣지 않음 → risk.py가 총자산에 따로 더함(그쪽도 매수 금액 × 0.23%를 뺀 값)."""
    a = load_toml("account.toml")
    start, since, rate = a["capital"], a.get("capital_start_at") or "", a.get("cost_rate", 0.0)
    log = ROOT / "data" / "trades" / "trades.jsonl"
    realized = fees = 0.0
    n = 0
    if log.exists():
        for line in log.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            e = json.loads(line)
            if e.get("type") not in ("buy", "sell") or (e.get("at") or "") < since or e.get("book") == "addon":   # 부록 거래는 부록 계좌로 (2026-11-18)
                continue
            n += 1
            if e["type"] == "sell":
                e = net_sell(e, rate)
                fees += e.get("fee_won") or 0
                realized += e.get("pnl_won") or 0   # 이미 비용을 뺀 값
    return {"start_capital": start, "since": since, "cost_rate": rate, "realized_won": round(realized), "fees_won": round(fees),
            "trades_counted": n, "capital": round(start + realized)}


def positions():
    """보유 종목 (config/positions.toml). 파일이 없으면 빈 목록."""
    try:
        return load_toml("positions.toml").get("positions", [])
    except FileNotFoundError:
        return []


def watchlist(market=None):
    """지켜볼 종목 = 보유 종목(국내로 간주) + 관심종목(config/watchlist.toml). 같은 종목은 한 번만."""
    stocks = [{"name": p["name"], "code": p["code"], "market": p.get("market", "KR"), "held": True} for p in positions()]
    seen = {s["code"] for s in stocks}
    stocks += [s for s in load_toml("watchlist.toml").get("stocks", []) if s["code"] not in seen]
    if market:
        stocks = [s for s in stocks if s.get("market") == market]
    return stocks


def channels():
    return load_toml("channels.toml").get("channels", [])


def require_env(*names):
    """필요한 환경 변수가 없으면 무엇을 등록해야 하는지 알려주고 종료한다. 값은 출력하지 않는다."""
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        sys.exit(
            "환경 변수가 등록되지 않았습니다: " + ", ".join(missing)
            + "\n클라우드 환경 편집 > 환경 변수에 등록한 뒤 새 세션을 열어 주세요."
        )
    return [os.environ[n] for n in names]


def http_get(url, params=None, timeout=20, headers=None, retries=2, total=None):
    """연결이 잠깐 끊기면(서버 오류·네트워크 끊김) 2초, 4초 쉬고 다시 시도한다. 4xx 오류는 바로 넘긴다.
    timeout = 응답이 멈춘 채 기다리는 한도(한 번 읽을 때마다), total = 한 번 시도의 전체 한도(기본 timeout × 3).
    2026-12-22 도구 점검: urlopen의 timeout은 '조금씩이라도 오면' 걸리지 않아, DART 코드표(3.6MB)를 받던
    점검표 계산이 25분 넘게 멈췄음 → 조각으로 읽으며 전체 시간을 재고, 넘으면 TimeoutError로 다시 시도·포기한다."""
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    limit = total or timeout * 3
    for attempt in range(retries + 1):
        try:
            t0 = time.monotonic()
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                parts = []
                while True:
                    chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)   # read1 = 받은 만큼 바로 돌아옴(아주 느린 전송도 시간을 잼)
                    if not chunk:
                        return b"".join(parts)
                    parts.append(chunk)
                    if time.monotonic() - t0 > limit:
                        raise TimeoutError(f"전체 {limit}초 넘음: {url[:80]}")
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == retries:
                raise
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            if attempt == retries:
                raise
        time.sleep(2 * (attempt + 1))


def http_post_json(url, payload, timeout=20, headers=None):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT, **(headers or {})},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def regime_light(above20, aligned, slope20):
    """국면 신호등 — 정의는 여기 한 곳 (2026-11-20 통일: 웹 '오늘'·전략 보고서·재료가 모두 이 함수를 씀).
    초록 = 코스피가 20일선 위 + 정배열(20 > 60 > 120일선) / 노랑 = 20일선 위이거나 20일선 기울기가 위 / 빨강 = 나머지."""
    return "green" if above20 and aligned else "yellow" if above20 or (slope20 or 0) > 0 else "red"


def regime_light_from_closes(closes):
    """종가 목록(120개 이상이면 정배열까지 판정)으로 신호등. 지나간 재료 파일도 같은 정의로 다시 계산할 때 씀."""
    c = [x for x in closes if x is not None]
    if len(c) < 25:
        return "red"
    ma = lambda n, k=0: sum(c[len(c) - n - k:len(c) - k]) / n if len(c) >= n + k else None   # noqa: E731
    m20, m60, m120 = ma(20), ma(60), ma(120)
    slope = (m20 / ma(20, 5) - 1) * 100 if ma(20, 5) else 0
    return regime_light(c[-1] > m20, bool(m60 and m120 and m20 > m60 > m120), slope)
