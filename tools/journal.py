#!/usr/bin/env python3
"""생각 일지 (토큰 0, 주문 기능 없음, 2026-12-10 사용자 요청): 사용자가 매수·매도·보유 중·시황에 대해 편하게 쓴 글을 한곳에 쌓는다.

  python3 tools/journal.py add --text "원문 그대로" --kind buy|sell|hold|stock|market [--code 064400 --name LG씨엔에스]
        [--basis "매물대 위,테마 확산"]   # 딱지는 쉼표로 나눔 — 딱지 안에 쉼표(113,000원 같은 숫자)를 쓰지 않는다 [--strategy "-1R·3R 원칙"] [--emotion "망설임,기대"] [--tags "소액 매수"]
        [--trade "buy 5주 @95,300"] [--at "2026-12-10T15:20"] [--ctx '{"price":319500,"r":1.49}']   # --at이 3시간 넘게 지난 글은 그때 상황을 --ctx로 직접
  python3 tools/journal.py list [--code 064400] [--kind buy] [--days 30]
  python3 tools/journal.py fix --id j20261210-01 [--emotion "…" --basis "…" --strategy "…" --tags "…" --kind hold]   # 딱지만 고침(원문은 그대로)

원칙: 원문(text)은 고치지 않는다. 딱지(종류·기준·전략·감정)는 Claude가 글에 드러난 것만 붙이고, 틀리면 fix로 고친다.
자동으로 붙는 '그때 상황'(ctx): 그 종목 가격 · 보유 중이면 손익(R) · 코스피 20일선 대비 · 국면 신호등 (네이버 증권, 비공식).
저장: data/journal/journal.jsonl (한 줄에 한 건). 화면은 web_build가 D.journal로 싣는다(내 매매 › 일지 · 종목 페이지 · 거래 카드).
기록·점검용이고 매매 규칙이 아니다. 저장소가 공개라 여기 쌓인 글도 공개된다.
"""
import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DATA, positions, regime_light_from_closes  # noqa: E402
from naver_quote import KST  # noqa: E402

FILE = DATA / "journal" / "journal.jsonl"
KINDS = {"buy": "매수 생각", "sell": "매도 생각", "hold": "보유 중 생각", "stock": "종목 생각", "market": "시황 생각"}


def load():
    if not FILE.exists():
        return []
    return [json.loads(x) for x in FILE.read_text(encoding="utf-8").splitlines() if x.strip()]


def _save(rows):
    FILE.parent.mkdir(parents=True, exist_ok=True)
    FILE.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _split(s):
    return [x.strip() for x in (s or "").split(",") if x.strip()]


def context(code, name, live=True):
    """그때 상황: 종목 가격 · 보유 손익(R) · 코스피 20일선 대비 · 신호등. 못 받은 값은 뺀다."""
    out = {}
    if not live:
        return out
    try:
        import naver_quote as NQ
        k = [r["close"] for r in NQ.daily("KOSPI", "코스피", 140)["rows"]]
        out["kospi"] = k[-1]
        out["kospi_x20"] = round((k[-1] / (sum(k[-20:]) / 20) - 1) * 100, 1)
        out["light"] = regime_light_from_closes(k)
        if code:
            q = NQ.price_all([(code, name or code)])[0]
            out["price"], out["chg"] = q.get("price"), q.get("change_pct")
            p = next((x for x in positions() if x["code"] == code), None)
            if p and q.get("price"):
                risk = p["avg_price"] - p["initial_stop"]
                out["held"] = True
                out["r"] = round((q["price"] - p["avg_price"]) / risk, 2) if risk > 0 else None
    except Exception as e:
        out["ctx_error"] = str(e)[:80]
    return out


def add(a):
    rows = load()
    now = datetime.now(KST)
    at = a.at or now.isoformat(timespec="minutes")
    day = at[:10]
    n = sum(1 for r in rows if r["id"].startswith("j" + day.replace("-", ""))) + 1
    live = a.at is None or abs(now - datetime.fromisoformat(at[:16]).replace(tzinfo=KST)) < timedelta(hours=3)
    row = {"id": f"j{day.replace('-', '')}-{n:02d}", "at": at, "date": day, "kind": a.kind, "code": a.code, "name": a.name, "text": a.text.strip(),
           "basis": _split(a.basis), "strategy": _split(a.strategy), "emotion": _split(a.emotion), "tags": _split(a.tags), "trade": a.trade,
           "ctx": json.loads(a.ctx) if a.ctx else context(a.code, a.name, live)}
    rows.append(row)
    rows.sort(key=lambda r: r["at"])
    _save(rows)
    return row


def fix(a):
    rows = load()
    r = next((x for x in rows if x["id"] == a.id), None)
    if not r:
        raise SystemExit(f"{a.id} 없음")
    for k in ("basis", "strategy", "emotion", "tags"):
        if getattr(a, k) is not None:
            r[k] = _split(getattr(a, k))
    if a.kind:
        r["kind"] = a.kind
    _save(rows)
    return r


def main():
    ap = argparse.ArgumentParser(description="생각 일지")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("add")
    p.add_argument("--text", required=True); p.add_argument("--kind", required=True, choices=list(KINDS))
    for k in ("code", "name", "basis", "strategy", "emotion", "tags", "trade", "at", "ctx"):
        p.add_argument("--" + k)
    f = sub.add_parser("fix"); f.add_argument("--id", required=True); f.add_argument("--kind", choices=list(KINDS))
    for k in ("basis", "strategy", "emotion", "tags"):
        f.add_argument("--" + k)
    ls = sub.add_parser("list"); ls.add_argument("--code"); ls.add_argument("--kind"); ls.add_argument("--days", type=int)
    a = ap.parse_args()
    if a.cmd == "add":
        out = add(a)
    elif a.cmd == "fix":
        out = fix(a)
    else:
        rows = load()
        if a.code:
            rows = [r for r in rows if r.get("code") == a.code]
        if a.kind:
            rows = [r for r in rows if r["kind"] == a.kind]
        if a.days:
            cut = (datetime.now(KST) - timedelta(days=a.days)).strftime("%Y-%m-%d")
            rows = [r for r in rows if r["date"] >= cut]
        out = {"n": len(rows), "rows": rows}
    print(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
