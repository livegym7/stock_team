#!/usr/bin/env python3
"""분기 매출·영업이익 5년 정리 파일 (토큰 0, 2026-12-23 사용자 요청 — 주봉 아래 실적 칸 · 종목 페이지 실적).

  python3 tools/fin_quarters.py build                 # data/cache/dart_fin(받아 둔 DART 보고서) → data/fin/quarters.json
  python3 tools/fin_quarters.py update --years 2026 2027   # 그 해 보고서를 전 종목(시총 2천억↑ + 기업 카드) 받은 뒤 build

왜 따로 두나: 깃허브 배포에는 DART 키가 없다. 그래서 지난 분기(DART 분기·반기·사업보고서)는 이 파일로 저장소에 두고,
최근 6분기(추정치 포함)는 배포가 날마다 받는 네이버 재무(data/cache/fund)가 덮어쓴다(web_build.quarter_hist).
네이버 6분기가 1년 반을 덮으므로 이 파일은 1년에 한두 번(사업보고서가 나온 4월 · 반기보고서가 나온 8월쯤) update 하면 된다.
4분기 = 사업보고서 연간 − 3분기 보고서 누적. 연결 재무가 있으면 연결만(dart_fin_hist.fetch와 같음). 단위: 억 원.
결과: {"made_at": …, "items": {코드: [[분기 'YYYY.MM', 매출, 영업이익], …]}}
"""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import CACHE, DATA  # noqa: E402

OUT = DATA / "fin" / "quarters.json"
QM = {"11013": "03", "11012": "06", "11014": "09", "11011": "12"}


def build():
    rep = {}
    for f in (CACHE / "dart_fin").glob("*_*.json"):
        try:
            rep[f.stem] = json.loads(f.read_text())
        except Exception:
            pass
    items = {}
    for key in sorted(rep):
        y, rc = key.split("_")
        for code, r in (rep[key] or {}).items():
            if not r:
                continue
            if rc == "11011":
                q3 = (rep.get(f"{y}_11014") or {}).get(code) or {}
                if r.get("s") is None or q3.get("sa") is None:
                    continue
                s_ = r["s"] - q3["sa"]
                o_ = r["o"] - q3["oa"] if r.get("o") is not None and q3.get("oa") is not None else None
            else:
                s_, o_ = r.get("s"), r.get("o")
            if s_ is None:
                continue
            items.setdefault(code, {})[f"{y}.{QM[rc]}"] = [f"{y}.{QM[rc]}", round(s_ / 1e8), round(o_ / 1e8) if o_ is not None else None]
    out = {"made_at": datetime.now().isoformat(timespec="seconds"),
           "items": {c: [v[k] for k in sorted(v)][-24:] for c, v in sorted(items.items())}}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return {"stocks": len(out["items"]), "file": str(OUT.relative_to(DATA.parent)), "kb": round(OUT.stat().st_size / 1024)}


def update(years):
    import dart_fin_hist as F
    import new_highs
    codes = set(new_highs.universe_info(new=True))
    try:
        codes |= set(json.loads((DATA / "companies.json").read_text(encoding="utf-8")))
    except Exception:
        pass
    need = {(y, rc): codes for y in years for rc in QM}
    res = F.fetch(need, workers=4, log=lambda m: print(m, file=sys.stderr, flush=True))
    return {"fetched": {f"{k[0]}_{k[1]}": v for k, v in res.items()}, **build()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["build", "update"])
    ap.add_argument("--years", type=int, nargs="*", default=[datetime.now().year])
    a = ap.parse_args()
    print(json.dumps(build() if a.cmd == "build" else update(a.years), ensure_ascii=False))


if __name__ == "__main__":
    main()
