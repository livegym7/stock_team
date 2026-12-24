"""보유 종목의 '지금 할 일' (2026-12-24 사용자 확정 — 표시·점검용, 매매 규칙은 그대로, 토큰 0).

왜: 화면·알림·체크포인트가 '지금 가격'만 봐서, 장중에 손절가나 3R에 닿았다가 돌아오면 "도달 없음"이 됐다
    (코스맥스는 12/14부터 6거래일 3R에 닿았는데 12/16 체크포인트는 "3R 도달 없음", SK하이닉스는 12/8부터 8거래일 손절가에 닿았음).
무엇: 산 다음 날부터의 일봉 고가·저가로 '닿은 적이 있는가'를 세고, 처리한 기록이 생길 때까지 남긴다.
  stop = 저가가 지금 손절가 이하였던 날이 있다 (손절가를 바꿨으면 그다음 날부터 다시 센다)
  r3   = 고가가 3R 가격 이상이었던 날이 있는데, 그 뒤 판 기록이 없거나 손절가를 본전으로 올린 기록이 없다
  earn = 종목 메모의 이익선(earn_line: 회계연도 영업이익 추정치)이 기준 이하로 내려갔다 — 컨센서스 월말 기록 기준이라 '잠정'
사라지는 때: 판다(trades.py sell) · 손절가를 올린다(trades.py stop) · 이유를 적고 둔다(아래 hold)

사용법:
    python3 tools/todo.py list
    python3 tools/todo.py hold --name SK하이닉스 --kind stop --why "1월 실적까지 들고 간다"   # 일부러 두는 것 (원문 그대로)
기록: data/trades/holds.jsonl
"""
import argparse
import json
from datetime import datetime

from common import DATA
from naver_quote import KST

HOLDS = DATA / "trades" / "holds.jsonl"
KINDS = {"stop": "손절가", "r3": "3R", "earn": "이익선"}


def _ymd(d):
    return str(d or "").replace("-", "")[:8]


def holds():
    if not HOLDS.exists():
        return []
    return [json.loads(x) for x in HOLDS.read_text(encoding="utf-8").splitlines() if x.strip()]


def history(code, log):
    """지금 보유분의 처음 산 날 · 마지막으로 손절가를 바꾼 날 · 판 날들. log = trades.read_log()."""
    qty, start, stop_day, sells = 0, None, None, []
    for e in log:
        if e.get("code") != code:
            continue
        if e["type"] == "buy":
            if qty <= 0:
                start, stop_day, sells = _ymd(e["date"]), None, []
            qty += e.get("qty") or 0
        elif e["type"] == "sell":
            qty -= e.get("qty") or 0
            sells.append(_ymd(e["date"]))
        elif e["type"] == "stop":
            stop_day = _ymd(e["date"])
    return {"start": start, "stop_day": stop_day, "sells": sells}


def touch(rows, since, hit):
    """since 다음 날부터 hit(봉)이 참인 날들 → {처음, 마지막, 며칠, 처음부터 몇 거래일째}. 산 날은 산 시각 앞뒤를 알 수 없어 뺀다."""
    R = [r for r in rows if r["date"] > (since or "0")]
    d = [r["date"] for r in R if hit(r)]
    return {"first": d[0], "last": d[-1], "n": len(d), "nth": sum(1 for r in R if r["date"] >= d[0])} if d else None


def earn_line(code):
    """종목 메모의 이익선 + 지금 추정치(컨센서스 월말 기록의 마지막 값). 숫자 기준이 없으면(실적 발표를 기다리는 조건) 글과 날짜만."""
    try:
        L = json.loads((DATA / "stock_memos" / f"{code}.json").read_text(encoding="utf-8")).get("earn_line")
    except Exception:
        return None
    if not L:
        return None
    o = {k: L.get(k) for k in ("text", "due", "year", "op")}
    if L.get("year") and L.get("op"):
        try:
            h = json.loads((DATA / "consensus" / "hist.json").read_text(encoding="utf-8"))[code][str(L["year"])]
            z = [(d, v) for d, v in zip(h["d"], h["op"]) if v is not None][-1]
            o.update(now=round(z[1]), at=z[0], hit=z[1] <= L["op"])
        except Exception:
            pass
    return o


def build(p, rows, log, hold=None):
    """보유 종목 하나(risk.evaluate의 줄)의 할 일 목록. rows = 일봉(마지막은 오늘 봉일 수 있음)."""
    H = history(p["code"], log)
    out = []
    since = max(x for x in (H["start"], H["stop_day"], "0") if x)
    t = touch(rows, since, lambda r: r["low"] <= p["stop"])
    if t:
        out.append({"kind": "stop", **t})
    r3 = p.get("breakeven_price_at_3r")
    if r3:
        t = touch(rows, H["start"], lambda r: r["high"] >= r3)
        if t:
            need = []
            if (p.get("take_qty_at_3r") or 0) > 0 and not any(d >= t["first"] for d in H["sells"]):
                need.append("take")
            if p["stop"] < p["avg_price"]:
                need.append("stop")
            if need:
                out.append({"kind": "r3", "need": need, **t})
    e = p.get("earn")
    if e and e.get("hit"):
        out.append({"kind": "earn", "first": e.get("at")})
    for o in out:   # 이유를 적고 두는 것: 이번 보유분에서, 닿은 뒤에 적은 마지막 이유
        w = [h for h in (hold if hold is not None else holds()) if h["code"] == p["code"] and h["kind"] == o["kind"] and _ymd(h["date"]) >= max(H["start"] or "0", _ymd(o.get("first")) if o["kind"] != "earn" else "0")]
        if w:
            o["why"], o["why_at"] = w[-1]["why"], w[-1]["date"]
    return out


def line(p, o):
    """사람이 읽는 한 줄 (체크포인트 재료·텔레그램 공통)."""
    d = lambda x: f"{int(x[4:6])}/{int(x[6:8])}"
    tail = f" · 이유 적고 두는 중({o['why']})" if o.get("why") else " · 처리 기록 없음"
    if o["kind"] == "stop":
        return f"{p['name']}: {d(o['first'])}에 손절가 {p['stop']:,}원에 처음 닿음(모두 {o['n']}일){tail}"
    if o["kind"] == "r3":
        need = " + ".join({"take": f"{p.get('take_qty_at_3r')}주 익절", "stop": f"손절가 본전 {p['avg_price']:,}원"}[k] for k in o["need"])
        return f"{p['name']}: {d(o['first'])}에 3R {p['breakeven_price_at_3r']:,}원에 처음 닿음(모두 {o['n']}일) · 규칙은 {need}{tail}"
    return f"{p['name']}: 이익선에 잠정으로 걸림 — {(p.get('earn') or {}).get('text')}{tail}"


def main():
    ap = argparse.ArgumentParser(description="보유 종목 할 일")
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("list")
    h = sp.add_parser("hold", help="일부러 두는 이유 적기 (할 일에서 내림)")
    h.add_argument("--name", required=True); h.add_argument("--kind", choices=list(KINDS), required=True); h.add_argument("--why", required=True)
    h.add_argument("--date", default=datetime.now(KST).strftime("%Y-%m-%d"))
    a = ap.parse_args()
    import risk
    ps = risk.evaluate()["positions"]
    if a.cmd == "list":
        print(json.dumps([{"text": line(p, o), **o} for p in ps for o in p.get("todo") or []], ensure_ascii=False, indent=1)); return
    p = next((x for x in ps if x["name"] == a.name), None)
    if not p:
        raise SystemExit(f"보유 종목이 아닙니다: {a.name}")
    if not any(o["kind"] == a.kind for o in p.get("todo") or []):
        raise SystemExit(f"{a.name}에는 '{KINDS[a.kind]}' 할 일이 없습니다")
    ev = {"date": a.date, "name": a.name, "code": p["code"], "kind": a.kind, "why": a.why.strip(), "price": p.get("price"), "at": datetime.now(KST).isoformat(timespec="seconds")}
    HOLDS.parent.mkdir(parents=True, exist_ok=True)
    with open(HOLDS, "a", encoding="utf-8") as f:
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    print(json.dumps(ev, ensure_ascii=False))


if __name__ == "__main__":
    main()
