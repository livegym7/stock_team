#!/usr/bin/env python3
"""매일 값 점검 (2026-11-30 사용자 확정 — 계산 오류를 사용자보다 먼저 잡는다, 토큰 0).

그동안 신호 누락(11/18·19·24 · 11/27 이수스페셜티케미컬), 꼬리 처리 오류(셀트리온 11/26), 매매 보드 20개 잘림을
모두 사용자가 먼저 찾았다. 화면 모양만 보고 값이 맞는지는 자동으로 보지 않았기 때문이다. 이 도구가 두 가지를 본다.

  python3 tools/selfcheck.py daily [--send]   # 마지막 확정 목록을 '백테스트와 같은 계산'으로 다시 세어 감시 목록·보드와 비교
  python3 tools/selfcheck.py fixtures         # 고정 시험 문제(지난 오류 사례) — 코드를 고칠 때 돌린다
  python3 tools/selfcheck.py build [--send]   # 화면 자료 만들기가 조용히 실패한 칸이 있나 (web_build가 남긴 기록을 읽음)
  python3 tools/selfcheck.py sources [--send]  # 바깥 자료원 13곳을 하나씩 짧게 불러 걸린 시간·실패를 봄(2026-12-22 도구 점검)
  python3 tools/selfcheck.py add-fixture --code 068270 --asof 20261126 --name 셀트리온_꼬리   # 시험 문제 추가(일봉 저장)

daily (웹 배포 회차마다 부르지만 같은 목록은 한 번만 본다 — data/selfcheck/latest.json):
  ① 정식 신호: backtest.scan(그날 봉 하나만)으로 고른 '돌파' 종목  vs  감시 목록 signals  → 서로 빠진 종목
  ② 매매 보드: 감시 목록에서 기준가가 있는 종목이 web/core.json(보드 재료)에 다 들어갔나
  ③ 고정 시험 문제가 모두 통과하나
  하나라도 어긋나면 --send일 때 텔레그램 🛠 [점검 알림]. 모두 맞으면 조용히 기록만 남긴다.
규칙을 바꾸는 도구가 아니다. 두 계산이 달라진 '이유'는 사람이(Claude가) 들여다봐야 한다.
"""
import argparse
import json
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import screener as S  # noqa: E402
from common import DATA  # noqa: E402
from naver_quote import KST  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
OUT = DATA / "selfcheck"
FIX = ROOT / "tests" / "fixtures"


def latest_list():
    fs = sorted((DATA / "bus").glob("*/screener.json"))
    return json.loads(fs[-1].read_text(encoding="utf-8")) if fs else None


def recount(as_of, workers=4):
    """백테스트(tools/backtest.py scan)와 같은 계산으로 as_of 하루의 정식 신호(돌파)를 다시 센다."""
    import backtest as B
    uni = S.universe_pool()

    def one(s):
        rows = [r for r in S.fetch_daily(s["code"]) if r["date"] <= as_of]
        return s, rows
    with ThreadPoolExecutor(workers) as ex:
        data = [x for x in ex.map(one, uni) if len(x[1]) >= 262 and x[1][-1]["date"] == as_of]
    # RS 백분위 (backtest와 같은 식: 12M 20% / 6M 30% / 3M 50%) — 그날 하나만
    raw = {}
    for s, rows in data:
        c = [r["close"] for r in rows]
        raw[s["code"]] = 0.2 * (c[-1] / c[-250] - 1) + 0.3 * (c[-1] / c[-126] - 1) + 0.5 * (c[-1] / c[-63] - 1)
    order = sorted(raw.values())
    import bisect
    rank = {k: round(bisect.bisect_right(order, x) / len(order) * 99) for k, x in raw.items()}
    rs_at = lambda d, code: rank.get(code) if d == as_of else None  # noqa: E731
    try:
        import sector_etf
        k = [r for r in sector_etf.daily("KOSPI", "코스피", 60)["rows"] if r["date"] <= as_of]
        kc = [r["close"] for r in k]
        bench_ok = {as_of: kc[-1] > sum(kc[-20:]) / 20}
    except Exception:
        bench_ok = {}
    from sector_map import custom_map
    cmap = custom_map()
    ind = {s["code"]: (cmap.get(s["code"]) or "네이버:" + (s.get("industry") or "")) for s, _ in data}
    chg = {s["code"]: rows[-1]["close"] / rows[-2]["close"] - 1 for s, rows in data}
    members = defaultdict(list)
    for c, g in ind.items():
        members[g].append(c)

    def ia_at(code, day):
        xs = [chg[c] for c in members[ind[code]] if c != code]
        label, share, med = S.industry_action(xs)
        return {"ia": label, "ia_group": ind[code], "ia_peers": len(xs), "ia_up_share": share, "ia_median": med}
    R = B.rules()
    out = []
    for s, rows in data:
        for t in B.scan(s, rows, rs_at, bench_ok, R, ia_at, require_ia=True, all_signals=True, last_only=True):
            if t["date"] == as_of and t["kind"].endswith("돌파") and "매물대 돌파" != t["kind"]:
                out.append({"code": s["code"], "name": s["name"], "rs": t.get("rs"), "vol_ratio": t.get("vol_ratio"), "ia": t.get("ia"), "setups": t.get("setups")})
    return out, len(data)


def fixtures():
    """고정 시험 문제: tests/fixtures/*.json — {"name","code","asof","rows":[…],"expect":{…}}"""
    res = []
    for f in sorted(FIX.glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        rows, ex, why = d["rows"], d.get("expect") or {}, []
        a = S.analyze(rows)
        prev = S.analyze(rows[:-1])
        ev, vr = S.today_events(rows, prev)
        b, pb = a.get("base") or {}, prev.get("base") or {}
        if "setups_has" in ex and not set(ex["setups_has"]) <= set(a.get("setups") or []):
            why.append(f"셋업 {a.get('setups')} (기대 {ex['setups_has']} 포함)")
        if "pivot" in ex and b.get("pivot") != ex["pivot"]:
            why.append(f"기준가 {b.get('pivot')} (기대 {ex['pivot']})")
        if "prev_pivot" in ex and pb.get("pivot") != ex["prev_pivot"]:
            why.append(f"어제까지 기준가 {pb.get('pivot')} (기대 {ex['prev_pivot']})")
        if "event" in ex and ex["event"] not in ev:
            why.append(f"오늘 일 {ev} (기대 '{ex['event']}' 포함)")
        if "no_event" in ex and ex["no_event"] in ev:
            why.append(f"오늘 일 {ev} ('{ex['no_event']}'가 없어야 함)")
        res.append({"name": d["name"], "ok": not why, "why": why, "note": d.get("note", "")})
    return res


def add_fixture(code, asof, name, expect, note):
    rows = [r for r in S.fetch_daily(code) if r["date"] <= asof]
    if not rows or rows[-1]["date"] != asof:
        raise SystemExit(f"{code} {asof} 봉이 없습니다")
    FIX.mkdir(parents=True, exist_ok=True)
    f = FIX / f"{name}.json"
    f.write_text(json.dumps({"name": name, "code": code, "asof": asof, "note": note, "expect": expect, "rows": rows[-400:]}, ensure_ascii=False), encoding="utf-8")
    return str(f.relative_to(ROOT))


def daily(send=False, force=False):
    L = latest_list()
    if not L:
        return {"skip": "감시 목록 없음"}
    as_of = L["as_of"]
    OUT.mkdir(parents=True, exist_ok=True)
    last = OUT / "latest.json"
    if not force and last.exists() and json.loads(last.read_text(encoding="utf-8")).get("as_of") == as_of \
            and json.loads(last.read_text(encoding="utf-8")).get("made_at_list") == L.get("made_at"):
        return {"skip": f"{as_of} 목록은 이미 점검함"}
    t0 = time.time()
    exp, n = recount(as_of)
    got = {x["code"]: x["stock"] for x in L.get("signals") or []}
    expc = {x["code"]: x for x in exp}
    only_bt = [f"{x['name']}(RS {x['rs']} · 거래량 {x['vol_ratio']}배 · {x['ia']})" for c, x in expc.items() if c not in got]
    only_list = [got[c] for c in got if c not in expc]
    board_miss = []
    try:
        core = {x["code"] for x in json.loads((ROOT / "web" / "core.json").read_text(encoding="utf-8"))["items"]}
        if json.loads((ROOT / "web" / "core.json").read_text(encoding="utf-8")).get("as_of") == as_of:
            board_miss = [x["stock"] for x in L.get("watch") or [] if (x.get("levels") or {}).get("breakout") and x["code"] not in core]
    except Exception:
        pass
    fx = fixtures()
    fx_bad = [f"{r['name']}: {'; '.join(r['why'])}" for r in fx if not r["ok"]]
    ok = not (only_bt or only_list or board_miss or fx_bad)
    rep = {"as_of": as_of, "made_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "made_at_list": L.get("made_at"), "seconds": round(time.time() - t0),
           "universe": n, "ok": ok, "signals_list": sorted(got.values()), "signals_recount": sorted(x["name"] for x in exp),
           "only_recount": only_bt, "only_list": only_list, "board_miss": board_miss, "fixtures": f"{sum(r['ok'] for r in fx)}/{len(fx)}", "fixtures_bad": fx_bad}
    last.write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    if send and not ok:
        d = f"{as_of[4:6]}/{as_of[6:]}"
        lines = [f"🛠 [점검 알림] 감시 목록 값 점검 {d} — 두 계산이 다릅니다"]
        if only_bt:
            lines.append("• 백테스트 계산에만 있는 신호(목록에서 빠짐?): " + ", ".join(only_bt))
        if only_list:
            lines.append("• 목록에만 있는 신호: " + ", ".join(only_list))
        if board_miss:
            lines.append("• 매매 보드에서 빠진 종목: " + ", ".join(board_miss))
        if fx_bad:
            lines.append("• 고정 시험 문제 실패: " + " / ".join(fx_bad))
        lines.append("Claude에게 '점검 알림 확인해줘'라고 하면 원인을 찾습니다 · 출처: 네이버 일봉(비공식)")
        try:
            from telegram_send import send as tg
            tg("\n".join(lines))
        except Exception as e:
            rep["send_error"] = type(e).__name__
    return rep


def calendar_stale(now):
    """일정이 조용히 멈췄는지 (2026-12-31 — 국내 IR 수집이 12/21부터 매일 실패하고 직접 넣은 일정도 바닥났는데 아무 알림이 없었음).
    국내 IR은 DART 키가 있는 아침 데스크만 받으므로 5일까지는 봐준다. 돌려주는 것: {고장 이름: 까닭}."""
    from datetime import timedelta
    f = DATA / "calendar" / "events.json"
    d = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    out, ok = {}, d.get("ok") or {}
    if ok.get("kr_ir", "") < (now - timedelta(days=5)).strftime("%Y-%m-%d"):
        out["일정(국내 IR)"] = f"마지막 성공 {ok.get('kr_ir') or '없음'}"
    a, b = now.strftime("%Y-%m-%d"), (now + timedelta(days=45)).strftime("%Y-%m-%d")
    if not any(e["id"].startswith("m:") and a <= e["date"] <= b for e in d.get("events", [])):
        out["일정(직접 확인분)"] = "앞으로 45일 치가 비었음"
    return out


def build(send=False):
    """화면 데이터 만들기(web_build)가 조용히 실패한 칸이 있는지 본다 (2026-12-01, 토큰 0).
    web_build가 남긴 data/cache/build_health.json을 읽어, ① 핵심 칸(국내 지수·보유 종목·감시 목록·채널 글)이 비었거나
    ② 같은 칸이 2회 연속 실패하면 텔레그램 🛠 [점검 알림]. 같은 내용은 다시 보내지 않고, 핵심 칸이 아니면 6시간에 한 번만 보낸다."""
    f = DATA / "cache" / "build_health.json"
    if not f.exists():
        return {"skip": "build_health.json 없음"}
    h = json.loads(f.read_text(encoding="utf-8"))
    core = h.get("core") or []
    twice = sorted(k for k, n in (h.get("streak") or {}).items() if n >= 2 and k not in core)
    now = datetime.now(KST)
    cal = calendar_stale(now)
    bad = sorted(core) + twice + sorted(cal)
    nt = h.get("notified") or {}
    recent = nt.get("at") and (now - datetime.fromisoformat(nt["at"])).total_seconds() < 6 * 3600
    need = bool(bad) and bad != nt.get("bad") and (bool(set(core) - set(nt.get("bad") or [])) or not recent)
    rep = {"at": h.get("at"), "core": h.get("core_names") or [], "twice": twice, "calendar": cal, "errors": len(h.get("errors") or []), "slow": h.get("slow"), "notify": need}
    if not bad and nt.get("bad"):
        h["notified"] = None   # 다 나았으면 기록을 지워, 다시 고장 나면 또 알린다
        f.write_text(json.dumps(h, ensure_ascii=False, indent=1), encoding="utf-8")
    if need and send:
        why = {e["what"]: e["err"] for e in h.get("errors") or []}
        lines = [f"🛠 [점검 알림] 화면 자료 만들기 일부 실패 — {h.get('at')}"]
        if core:
            lines.append("• 핵심 자료가 비었습니다: " + ", ".join(h.get("core_names") or core))
        if twice:
            lines.append("• 2회 연속 실패: " + ", ".join(f"{k}({why.get(k, '빈 값')[:40]})" for k in twice[:8]))
        if cal:
            lines.append("• 일정이 새로 들어오지 않습니다: " + ", ".join(f"{k} {v}" for k, v in cal.items()))
        lines.append("화면은 그대로 올라갔고, 실패한 칸은 지난 값이거나 비어 있습니다. Claude에게 '점검 알림 확인해줘'라고 하면 원인을 찾습니다.")
        try:
            from telegram_send import send as tg
            tg("\n".join(lines))
            h["notified"] = {"at": now.isoformat(timespec="seconds"), "bad": bad}
            f.write_text(json.dumps(h, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as e:
            rep["send_error"] = type(e).__name__
    return rep


def sources(send=False, limit=40):
    """바깥 자료원 점검 (2026-12-22 도구 점검 — DART 코드표·나스닥 실적 일정처럼 한 출처가 느려지면 배포·점검표가 통째로 멈췄음).
    출처마다 도구의 실제 함수를 한 번 부르고, limit초 안에 안 끝나면 '멈춤'으로 적고 넘어간다(뒤에 남은 요청은 버림).
    결과: data/cache/sources.json · 15초 넘으면 '느림' · 429는 '제한'. --send면 같은 출처가 연속 3회 실패했을 때만(출처마다 하루 한 번) 🛠 텔레그램."""
    import threading
    from datetime import timedelta
    import naver_quote as NQ

    def _dart():
        import os
        if not os.environ.get("DART_API_KEY"):
            return "건너뜀(DART_API_KEY 없음)"
        import dart
        d = datetime.now(KST).strftime("%Y%m%d")
        return dart.api_json("list.json", bgn_de=d, end_de=d, page_count=1)

    def _cons():
        import consensus_hist as CH
        n = datetime.now(KST)
        return CH._one("005930", n.year, 12, n.strftime("%Y%m%d"))

    def _fut():   # 쉬는 날·장 전의 '오늘 값 없음'은 고장이 아님 (2026-12-26: 성탄절·주말에 15회 연속 실패로 잘못 알림)
        import intraday_flow as IF
        from report_digest import traded_today
        n = datetime.now(KST)
        d = IF.fut_raw()
        if not d.get("bizdate") or IF._num(d.get("foreignValue")) is None:
            return None
        if d["bizdate"] == n.strftime("%Y%m%d"):
            return d
        if n.strftime("%H:%M") >= "09:10" and traded_today(n):
            raise RuntimeError(f"장이 열렸는데 오늘 값이 없음(마지막 {d['bizdate']})")
        return f"장 밖(마지막 {d['bizdate']})"

    probes = [
        ("네이버 현재가", lambda: NQ.price_all([("005930", "삼성전자")])),
        ("네이버 일봉", lambda: NQ.daily("005930", "삼성전자", 5)["rows"]),
        ("네이버 지수", NQ.index_all),
        ("네이버 재무", lambda: __import__("fundamentals").fetch("005930")),
        ("컨센서스 추이(와이즈리포트)", _cons),
        ("DART 공시", _dart),
        ("장중 수급(다음 금융)", lambda: __import__("intraday_flow").market("KOSPI")["t"] or "장 밖(빈 값)"),
        ("선물 수급(네이버)", _fut),
        ("해외 일봉(야후)", lambda: __import__("us_quote").daily("^GSPC", 5)),
        ("거래대금 상위", lambda: __import__("value_top").fetch(10)),
        ("검색 상위(네이버)", lambda: __import__("hot_now").hot()),
        ("뉴스 검색(구글 RSS)", lambda: __import__("news").search_news("코스피", datetime.now(KST) - timedelta(hours=24), 3)),
        ("텔레그램 채널 페이지", lambda: __import__("tg_channel").fetch_page("maddingStock")),
        ("유동성(금융투자협회)", lambda: __import__("macro_extra").liquidity()),
    ]
    rows = []
    for name, fn in probes:
        box = {}

        def run(fn=fn, box=box):
            try:
                box["v"] = fn()
            except BaseException as e:      # SystemExit(DART 오류)도 잡음
                box["e"] = f"{type(e).__name__}: {str(e)[:120]}"
        t0 = time.time()
        th = threading.Thread(target=run, daemon=True)
        th.start(); th.join(limit)
        sec = round(time.time() - t0, 1)
        if th.is_alive():
            st, note = "멈춤", f"{limit}초 안에 안 끝남"
        elif "e" in box:
            st, note = ("제한" if "429" in box["e"] else "실패"), box["e"]   # 429 = 요청이 많다는 일시 제한(깃허브 공용 주소에서 흔함)
        elif not box.get("v"):
            st, note = "빈 값", ""
        elif isinstance(box["v"], str) and box["v"].startswith(("건너뜀", "장 밖")):
            st, note = "참고", box["v"]
        else:
            st, note = ("느림" if sec > 15 else "정상"), ""
        rows.append({"source": name, "status": st, "sec": sec, "note": note})
        print(f"{st:3} {sec:5.1f}초  {name} {note}", file=sys.stderr, flush=True)
    # 알림은 '같은 출처가 연속 3회 실패'일 때만, 출처마다 하루 한 번 (2026-12-22 첫날 — 배포마다 돌며 한 번의 시간 초과·429에도 알림이 3번 옴).
    # 기록은 배포 캐시(data/cache)에 둔다 — 저장소에 회차마다 올리지 않음.
    from common import CACHE
    sf = CACHE / "sources_state.json"
    try:
        state = json.loads(sf.read_text(encoding="utf-8"))
    except Exception:
        state = {}
    today = datetime.now(KST).strftime("%Y-%m-%d")
    bad = []
    for r in rows:
        st = state.get(r["source"]) or {}
        streak = (st.get("streak", 0) + 1) if r["status"] in ("실패", "멈춤", "빈 값") else 0
        r["streak"] = streak
        if streak >= 3 and st.get("told") != today:
            bad.append(r); st["told"] = today
        state[r["source"]] = {**st, "streak": streak}
    res = {"at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "ok": not any(r["streak"] for r in rows), "alert": [r["source"] for r in bad], "rows": rows}
    CACHE.mkdir(parents=True, exist_ok=True)
    sf.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    (CACHE / "sources.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    if send and bad:
        from telegram_send import send
        send("🛠 [점검 알림] 자료 출처 (연속 3회 이상 실패)\n" + "\n".join(f"· {r['source']}: {r['status']} {r['streak']}회 연속 ({r['sec']}초) {r['note'][:80]}" for r in bad))
    return res


def main():
    p = argparse.ArgumentParser(description="매일 값 점검 (토큰 0)")
    p.add_argument("cmd", choices=["daily", "fixtures", "add-fixture", "build", "sources"])
    p.add_argument("--send", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--code"); p.add_argument("--asof"); p.add_argument("--name"); p.add_argument("--note", default="")
    p.add_argument("--expect", default="{}", help='예: {"setups_has":["A"],"pivot":220000}')
    a = p.parse_args()
    if a.cmd == "daily":
        r = daily(a.send, a.force)
    elif a.cmd == "build":
        r = build(a.send)
    elif a.cmd == "sources":
        r = sources(a.send)
    elif a.cmd == "fixtures":
        r = fixtures()
        print(json.dumps(r, ensure_ascii=False, indent=1))
        sys.exit(0 if all(x["ok"] for x in r) else 1)
    else:
        r = {"saved": add_fixture(a.code, a.asof, a.name, json.loads(a.expect), a.note)}
    print(json.dumps(r, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
